# The installer's journal and going back (TD-slice-6 §5; TD-slice-5 §5). One journal per run,
# <n>.json in a directory that only root can write. An entry is on disk before the change it
# undoes. Sourced after lib.sh, not run. /bin/bash 3.2.
#
# Every function takes the installed Python first and returns 0 only if it did what it says. One
# that writes needs the journal's lock, which this shell takes with seriatim_journal_lock.
# A write returns 4 if the new journal is in place, and a reader sees it, but its directory
# could not be flushed, so a power loss may bring back the old one. It did not succeed: after
# a commit that returns 4, go back with seriatim_journal_undo while still holding the lock.
# That returns 4 too while the flush still fails: it has marked the journal unfinished and
# undone nothing, so call it again. The guard starts nothing meanwhile.
# shellcheck shell=bash

SERIATIM_JOURNAL_DIR="/Library/Application Support/seriatim/journal"
# The directory this shell holds the lock of.
SERIATIM_JOURNAL_LOCKED=""
SERIATIM_JOURNAL_CONTENDED=""
# What an undo returns to keep a change. Commands don't return it by themselves.
SERIATIM_JOURNAL_KEEP=86

# The one reader and writer of a journal file. A write is flushed to the disk, then replaces the
# file in one step, so an interruption leaves the old journal or the new one.
SERIATIM_JOURNAL_PY='
import datetime, errno, fcntl, json, os, re, sys, tempfile, time

STATES = ("pending", "undone", "kept")


def need(ok):
    if not ok:
        sys.exit(1)


def check_args(args):
    # The kind, then its arguments, each one a NUL-ended UTF-8 field can carry back.
    need(isinstance(args, list) and args and args[0])
    for a in args:
        need(isinstance(a, str) and "\0" not in a)
        a.encode("utf-8")


def load(path):
    with open(path, encoding="utf-8") as f:
        journal = json.load(f)
    need(journal["status"] in ("open", "complete", "rolledback"))
    need(isinstance(journal["entries"], list))
    if journal["status"] == "complete":
        datetime.datetime.strptime(journal["completed"], "%Y-%m-%dT%H:%M:%SZ")
    for entry in journal["entries"]:
        need(entry["state"] in STATES)
        check_args(entry["args"])
    # Only a rollback sets going_back, changes the state of an entry or ends rolledback, and it
    # never ends with an entry pending or goes on to commit. Anything else was not written here.
    states = {entry["state"] for entry in journal["entries"]}
    if "going_back" in journal:
        need(journal["going_back"] is True and journal["status"] != "complete")
        need(journal["status"] != "rolledback" or "pending" not in states)
    else:
        need(journal["status"] != "rolledback" and states <= {"pending"})
    return journal


def flush(fd):
    # On macOS fsync leaves the data in the drive cache.
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is None:
        os.fsync(fd)
    else:
        fcntl.fcntl(fd, full)


def save(path, journal):
    # A new file each time, mode 0600: one left behind keeps whatever mode it was given.
    fd, temporary = tempfile.mkstemp(suffix=".new", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(journal, f)
            f.flush()
            flush(f.fileno())
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise
    try:
        directory = os.open(os.path.dirname(path), os.O_RDONLY)
        try:
            flush(directory)
        finally:
            os.close(directory)
    except OSError:
        # Published, so not the same failure as one that left the old journal.
        sys.exit(4)


def numbered(directory):
    names = [n for n in os.listdir(directory) if re.fullmatch("[0-9]+[.]json", n)]
    return sorted(names, key=lambda n: int(n[:-5]))


def lock(seconds):
    # fd 9 is the shell that calls this, so the lock stays held after this process ends.
    end = time.monotonic() + float(seconds)
    while True:
        try:
            fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= end:
                sys.exit(3)
            time.sleep(0.2)


def held(path):
    # fd 9 must still be the lock file, and hold the lock: a subshell can have closed it.
    # Exit 3 only when fd 9 is known not to hold it. Any other failure says nothing either way.
    try:
        mine, there = os.fstat(9), os.stat(path)
        if (mine.st_dev, mine.st_ino) != (there.st_dev, there.st_ino):
            sys.exit(3)
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        # Closed, no lock file any more, or another holds it.
        if error.errno not in (errno.EBADF, errno.ENOENT, errno.EAGAIN):
            raise
        sys.exit(3)


def main(op, *argv):
    if op == "lock":
        lock(argv[0])
    elif op == "held":
        held(argv[0])
    elif op == "names":
        for name in numbered(argv[0]):
            print(name)
    elif op == "status":
        print(load(argv[0])["status"])
    elif op == "new":
        names = numbered(argv[0])
        number = int(names[-1][:-5]) + 1 if names else 1
        path = os.path.join(argv[0], "%d.json" % number)
        try:
            save(path, {"status": "open", "entries": []})
        except SystemExit:
            # Published: the caller needs the file to go back.
            print(path)
            raise
        print(path)
    else:
        path = argv[0]
        journal = load(path)
        entries = journal["entries"]
        # A journal that has begun to go back takes no entry and is never committed, even if
        # every entry is still pending.
        if op in ("add", "commit"):
            need(journal["status"] == "open" and not journal.get("going_back"))
        if op == "add":
            # What could not be read back is refused before it is written.
            check_args(list(argv[1:]))
            entries.append({"args": list(argv[1:]), "state": "pending"})
        elif op == "commit":
            journal["status"] = "complete"
            now = datetime.datetime.now(datetime.timezone.utc)
            journal["completed"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        elif op == "reopen":
            # Before the first undo: a journal that is going back is unfinished. With "kept",
            # the kept entries are pending again, so one that fails is not forgotten.
            journal["status"] = "open"
            journal["going_back"] = True
            for entry in entries:
                if argv[1] == "kept" and entry["state"] == "kept":
                    entry["state"] = "pending"
        elif op == "mark":
            entries[int(argv[1])]["state"] = argv[2]
        elif op == "finish":
            need(all(e["state"] != "pending" for e in entries))
            journal["status"] = "rolledback"
        elif op == "todo":
            # Newest first, as NUL-ended fields: index, argument count, arguments. Then "end".
            fields = []
            for index in range(len(entries) - 1, -1, -1):
                if entries[index]["state"] == "pending":
                    args = entries[index]["args"]
                    fields += [str(index), str(len(args))] + args
            sys.stdout.write("".join(f + "\0" for f in fields + ["end"]))
            return
        else:
            sys.exit(2)
        save(path, journal)


try:
    main(*sys.argv[1:])
except Exception:
    sys.exit(1)
'

# seriatim_journal_py PYTHON OPERATION ARGUMENT...
seriatim_journal_py() {
    # UTF-8 whatever the locale, for the arguments as read and as written.
    "$1" -I -S -X utf8 -c "$SERIATIM_JOURNAL_PY" "${@:2}"
}

# seriatim_journal_trusted PATH: refuse a journal or a directory that anyone but root could have
# written, because it steers a rollback that runs as root.
seriatim_journal_trusted() {
    # With a slash at the end, a link is followed and never seen.
    if [ "${1%/}" != "$1" ] || [ -L "$1" ] || ! root_only_chain "$1"; then
        printf 'the journal can be written by someone other than root: %s\n' "$1" >&2
        return 1
    fi
}

# seriatim_journal_lock PYTHON DIR [SECONDS]: take the one lock on the journals, waiting up to
# SECONDS (default 0). It is held until seriatim_journal_unlock or the shell ends. Start a
# process that outlives the shell with 9>&-, or it holds the lock too. A failure because another
# run holds it sets SERIATIM_JOURNAL_CONTENDED.
seriatim_journal_lock() {
    SERIATIM_JOURNAL_CONTENDED=""
    # Opening the file again would drop the lock for a moment, and another run could take it. So
    # only a check that says it is not held (3) opens it again.
    if [ -n "$SERIATIM_JOURNAL_LOCKED" ]; then
        local status=0
        seriatim_journal_py "$1" held "$SERIATIM_JOURNAL_LOCKED/lock" || status=$?
        if [ "$status" -eq 0 ]; then
            seriatim_journal_held "$1" "$2"
            return
        fi
        if [ "$status" -ne 3 ]; then
            printf "the journal lock can't be checked\n" >&2
            return 1
        fi
    fi
    SERIATIM_JOURNAL_LOCKED=""
    seriatim_journal_trusted "$2" || return 1
    # Opening a pipe would wait for ever, and a link would have root write elsewhere.
    if ! root_file_or_none "$2/lock"; then
        printf "the journal lock can't be taken\n" >&2
        return 1
    fi
    exec 9>>"$2/lock" || return 1
    local taken=0
    seriatim_journal_py "$1" lock "${3:-0}" || taken=$?
    if [ "$taken" != 0 ]; then
        exec 9>&-
        if [ "$taken" = 3 ]; then
            SERIATIM_JOURNAL_CONTENDED=1
            printf 'another run holds the journal lock\n' >&2
        else
            printf "the journal lock can't be taken\n" >&2
        fi
        return 1
    fi
    SERIATIM_JOURNAL_LOCKED="$2"
}

seriatim_journal_unlock() {
    exec 9>&-
    SERIATIM_JOURNAL_LOCKED=""
}

# seriatim_journal_held PYTHON DIR: whether this shell holds the lock of the directory.
seriatim_journal_held() {
    if [ "$2" != "$SERIATIM_JOURNAL_LOCKED" ] || ! seriatim_journal_py "$1" held "$2/lock"; then
        printf 'the journal lock is not held\n' >&2
        return 1
    fi
}

# seriatim_journal_list PYTHON DIR: print "<status> <file>" for each journal, oldest first. The
# status is open, complete or rolledback. One that can't be trusted or read fails the list.
seriatim_journal_list() {
    local names name status
    seriatim_journal_trusted "$2" || return 1
    names="$(seriatim_journal_py "$1" names "$2")" || return 1
    for name in $names; do
        seriatim_journal_trusted "$2/$name" || return 1
        if [ ! -f "$2/$name" ]; then
            printf "a journal can't be read: %s\n" "$2/$name" >&2
            return 1
        fi
        status="$(seriatim_journal_py "$1" status "$2/$name")" || {
            printf "a journal can't be read: %s\n" "$2/$name" >&2
            return 1
        }
        printf '%s %s\n' "$status" "$2/$name"
    done
}

# seriatim_journal_state PYTHON DIR: print "unfinished" if any journal is open, else "committed"
# if one is complete, else "none". The guard starts the sidecar only on "committed".
seriatim_journal_state() {
    local list line state=none
    list="$(seriatim_journal_list "$1" "$2")" || return 1
    while IFS= read -r line; do
        case "${line%% *}" in
            open) state=unfinished ;;
            complete) [ "$state" = unfinished ] || state=committed ;;
        esac
    done <<<"$list"
    echo "$state"
}

# seriatim_journal_new PYTHON DIR: start the next journal and print its file.
seriatim_journal_new() {
    seriatim_journal_held "$1" "$2" || return 1
    seriatim_journal_py "$1" new "$2"
}

# seriatim_journal_add PYTHON FILE KIND [ARGUMENT...]: record, before making a change, what
# undoes it. Never pass a key.
seriatim_journal_add() {
    seriatim_journal_held "$1" "$(dirname "$2")" || return 1
    seriatim_journal_trusted "$2" || return 1
    seriatim_journal_py "$1" add "${@:2}"
}

# seriatim_journal_commit PYTHON FILE: mark the run complete.
seriatim_journal_commit() {
    seriatim_journal_held "$1" "$(dirname "$2")" || return 1
    seriatim_journal_trusted "$2" || return 1
    seriatim_journal_py "$1" commit "$2"
}

# seriatim_journal_undo PYTHON FILE UNDO [kept]: call "UNDO KIND ARGUMENT..." for each pending
# entry, newest first; with "kept", for the kept ones too (a rollback that removes Seriatim).
# UNDO returns 0 once the change is undone, $SERIATIM_JOURNAL_KEEP to keep it while the node
# stays deployed, and anything else to leave it pending. A failed entry doesn't stop the
# others, and a later call does only what is left. UNDO runs in a subshell, so it can't set
# the caller's variables, and with set -e off, so it must check each command itself. It must
# accept a change that never happened, or that it has already undone. Returns 0 when nothing
# is pending, and then the journal is rolledback.
seriatim_journal_undo() {
    local python="$1" file="$2" undo="$3" kept="${4:-}"
    local index count arg status state marked i left=0 ended=""
    local args
    seriatim_journal_held "$python" "$(dirname "$file")" || return 1
    seriatim_journal_trusted "$file" || return 1
    # Nothing is undone unless the journal is durably unfinished first.
    seriatim_journal_py "$python" reopen "$file" "$kept" || return
    while IFS= read -r -d '' index <&8; do
        if [ "$index" = end ]; then
            ended=1
            break
        fi
        IFS= read -r -d '' count <&8 || break
        args=()
        for ((i = 0; i < count; i++)); do
            IFS= read -r -d '' arg <&8 || break 2
            args+=("$arg")
        done
        status=0
        # In a subshell, so UNDO can't change this loop's variables, and without the list and the
        # lock, so a process it leaves running holds neither.
        (
            exec 8<&- 9>&-
            "$undo" "${args[@]}"
        ) || status=$?
        case "$status" in
            0) state=undone ;;
            "$SERIATIM_JOURNAL_KEEP") state=kept ;;
            *) state=pending ;;
        esac
        if [ "$state" != pending ]; then
            marked=0
            seriatim_journal_py "$python" mark "$file" "$index" "$state" || marked=$?
            # With 4 the mark is in the file. If a power loss loses it, UNDO runs again.
            [ "$marked" -eq 0 ] || [ "$marked" -eq 4 ] || state=pending
        fi
        if [ "$state" = pending ]; then
            left=1
            printf 'not undone: entry %s (%s)\n' "$index" "${args[0]}" >&2
        fi
    done 8< <(seriatim_journal_py "$python" todo "$file")
    if [ -z "$ended" ]; then
        printf "a journal can't be read: %s\n" "$file" >&2
        return 1
    fi
    [ "$left" -eq 0 ] || return 1
    seriatim_journal_py "$python" finish "$file"
}
