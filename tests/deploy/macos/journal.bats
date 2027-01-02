#!/usr/bin/env bats
# deploy/macos/journal.sh. A test that proves a TD ID starts its name with it in brackets.
# bash 3.2 does not fail a test at a false `[[ ]]` unless it is the last command: end each one
# with `|| return 1`.

setup() {
    source "$BATS_TEST_DIRNAME/../../../deploy/macos/lib.sh"
    source "$BATS_TEST_DIRNAME/../../../deploy/macos/journal.sh"
    python="$(command -v python3)"
    # Without links: macOS's temporary directory is reached through one.
    tmp="$(cd "$BATS_TEST_TMPDIR" && pwd -P)"
    dir="$tmp/journal"
    mkdir "$dir"
    : >"$tmp/calls"
    # Root owns everything and no one else may write it.
    sys_stat() { echo "0 700"; }
    sys_acl() { echo "drwx------  2 root  wheel  64 $1"; }
}

# Takes the lock as another process would: run is a subshell, which opens the file itself.
other() {
    SERIATIM_JOURNAL_LOCKED=""
    seriatim_journal_lock "$python" "$dir"
}

# A journal with the entries "a", "b b" and "c", under the lock.
three() {
    seriatim_journal_lock "$python" "$dir"
    file="$(seriatim_journal_new "$python" "$dir")"
    seriatim_journal_add "$python" "$file" a
    seriatim_journal_add "$python" "$file" "b b" "two words" "" $'two\nlines'
    seriatim_journal_add "$python" "$file" c
}

# Records its arguments. The kind named in FAIL fails, and the one in KEEP is kept.
undo() {
    printf '<%s>' "$@" >>"$tmp/calls"
    printf '\n' >>"$tmp/calls"
    [ "$1" != "${FAIL:-}" ] || return 1
    [ "$1" != "${KEEP:-}" ] || return "$SERIATIM_JOURNAL_KEEP"
}

kinds() { sed -n 's/^<\([^>]*\)>.*/\1/p' "$tmp/calls" | tr '\n' ,; }

states() {
    "$python" -c 'import json, sys
j = json.load(open(sys.argv[1]))
print(j["status"], *[e["state"] for e in j["entries"]])' "$1"
}

@test "[MJ1] an entry is on disk before the change, and entries are undone in reverse" {
    three
    run "$python" -c 'import json, sys
print([e["args"][0] for e in json.load(open(sys.argv[1]))["entries"]])' "$file"
    [ "$output" = "['a', 'b b', 'c']" ]
    seriatim_journal_undo "$python" "$file" undo
    [ "$(cat "$tmp/calls")" = $'<c>\n<b b><two words><><two\nlines>\n<a>' ]
    [ "$(states "$file")" = "rolledback undone undone undone" ]
}

@test "[MJ1] a failed entry stays pending, the others run, and a retry does only that one" {
    three
    FAIL="b b"
    run seriatim_journal_undo "$python" "$file" undo
    [ "$status" -eq 1 ]
    [[ "$output" == *"not undone: entry 1 (b b)"* ]] || return 1
    [ "$(kinds)" = "c,b b,a," ]
    [ "$(states "$file")" = "open undone pending undone" ]
    [ "$(seriatim_journal_state "$python" "$dir")" = unfinished ]
    FAIL=""
    : >"$tmp/calls"
    seriatim_journal_undo "$python" "$file" undo
    [ "$(kinds)" = "b b," ]
    [ "$(states "$file")" = "rolledback undone undone undone" ]
}

@test "[MJ1] two writers can't run at once" {
    seriatim_journal_lock "$python" "$dir"
    run other
    [ "$status" -eq 1 ]
    [[ "$output" == *"another run holds the journal lock"* ]] || return 1
    seriatim_journal_unlock
    run other
    [ "$status" -eq 0 ]
}

@test "a writer waits for the lock for as long as it is told to" {
    (
        seriatim_journal_lock "$python" "$dir"
        : >"$tmp/locked"
        sleep 1
    ) 3>&- &
    while [ ! -e "$tmp/locked" ]; do sleep 0.1; done
    seriatim_journal_lock "$python" "$dir" 30
    wait
}

@test "a process that an undo leaves running does not hold the lock" {
    three
    # A background subshell never execs, so only a closed descriptor keeps the lock from it.
    leave() { (sleep 30; :) 3>&- >/dev/null 2>&1 & echo $! >>"$tmp/pids"; }
    seriatim_journal_undo "$python" "$file" leave
    seriatim_journal_unlock
    run seriatim_journal_lock "$python" "$dir"
    xargs kill <"$tmp/pids"
    [ "$status" -eq 0 ]
}

@test "nothing is written or undone without the lock" {
    three
    seriatim_journal_unlock
    run seriatim_journal_new "$python" "$dir"
    [ "$status" -eq 1 ]
    run seriatim_journal_add "$python" "$file" d
    [ "$status" -eq 1 ]
    run seriatim_journal_commit "$python" "$file"
    [ "$status" -eq 1 ]
    run seriatim_journal_undo "$python" "$file" undo
    [ "$status" -eq 1 ]
    [ ! -s "$tmp/calls" ]
    [ "$(states "$file")" = "open pending pending pending" ]
}

@test "a kept entry is left until a rollback that removes Seriatim" {
    three
    KEEP=a
    seriatim_journal_undo "$python" "$file" undo
    [ "$(states "$file")" = "rolledback kept undone undone" ]
    : >"$tmp/calls"
    seriatim_journal_undo "$python" "$file" undo
    [ ! -s "$tmp/calls" ]
    KEEP=""
    seriatim_journal_undo "$python" "$file" undo kept
    [ "$(kinds)" = "a," ]
    [ "$(states "$file")" = "rolledback undone undone undone" ]
}

@test "a kept entry that fails in that rollback stays pending for a plain retry" {
    three
    KEEP=a
    seriatim_journal_undo "$python" "$file" undo
    KEEP="" FAIL=a
    run seriatim_journal_undo "$python" "$file" undo kept
    [ "$status" -eq 1 ]
    [ "$(states "$file")" = "open pending undone undone" ]
    FAIL=""
    : >"$tmp/calls"
    seriatim_journal_undo "$python" "$file" undo
    [ "$(kinds)" = "a," ]
    [ "$(states "$file")" = "rolledback undone undone undone" ]
}

@test "locking again keeps the lock, and another directory's is refused" {
    seriatim_journal_lock "$python" "$dir"
    seriatim_journal_lock "$python" "$dir"
    run seriatim_journal_lock "$python" "$tmp"
    [ "$status" -eq 1 ]
    run other
    [ "$status" -eq 1 ]
}

@test "locking again keeps the lock when the check itself fails" {
    seriatim_journal_lock "$python" "$dir"
    # A Python that fails only the ownership check, and one that can't start at all.
    printf '#!/bin/sh\n[ "$7" != held ] || exit 1\nexec "%s" "$@"\n' "$python" >"$tmp/broken"
    chmod +x "$tmp/broken"
    for probe in "$tmp/broken" "$tmp/missing"; do
        # Not under run: a subshell could not drop this shell's lock.
        status=0
        seriatim_journal_lock "$probe" "$dir" 2>"$tmp/err" || status=$?
        [ "$status" -eq 1 ]
        [[ "$(cat "$tmp/err")" == *"the journal lock can't be checked"* ]] || return 1
        run other
        [ "$status" -eq 1 ]
    done
    seriatim_journal_held "$python" "$dir"
}

@test "an undo that sets the loop's variables can't mark the wrong entry" {
    three
    meddle() { index=0 left=0; [ "$1" != c ]; }
    run seriatim_journal_undo "$python" "$file" meddle
    [ "$status" -eq 1 ]
    [ "$(states "$file")" = "open undone undone pending" ]
}

@test "the state is committed only while no journal is unfinished" {
    [ "$(seriatim_journal_state "$python" "$dir")" = none ]
    three
    [ "$(seriatim_journal_state "$python" "$dir")" = unfinished ]
    seriatim_journal_commit "$python" "$file"
    [ "$(seriatim_journal_state "$python" "$dir")" = committed ]
    first="$file"
    second="$(seriatim_journal_new "$python" "$dir")"
    [ "$second" = "$dir/2.json" ]
    [ "$(seriatim_journal_state "$python" "$dir")" = unfinished ]
    seriatim_journal_undo "$python" "$second" undo
    [ "$(seriatim_journal_state "$python" "$dir")" = committed ]
    # A committed journal that has begun to go back no longer counts.
    FAIL=c
    run seriatim_journal_undo "$python" "$first" undo
    [ "$(seriatim_journal_state "$python" "$dir")" = unfinished ]
    FAIL=""
    seriatim_journal_undo "$python" "$first" undo
    [ "$(seriatim_journal_state "$python" "$dir")" = none ]
}

@test "journals are listed oldest first, by number" {
    seriatim_journal_lock "$python" "$dir"
    for _ in 1 2 3 4 5 6 7 8 9 10; do seriatim_journal_new "$python" "$dir" >/dev/null; done
    run seriatim_journal_list "$python" "$dir"
    [ "${lines[0]}" = "open $dir/1.json" ]
    [ "${lines[9]}" = "open $dir/10.json" ]
}

@test "a complete journal takes no entry, and one going back is not committed" {
    three
    seriatim_journal_commit "$python" "$file"
    run seriatim_journal_add "$python" "$file" d
    [ "$status" -eq 1 ]
    run seriatim_journal_commit "$python" "$file"
    [ "$status" -eq 1 ]
    FAIL=a
    run seriatim_journal_undo "$python" "$file" undo
    run seriatim_journal_commit "$python" "$file"
    [ "$status" -eq 1 ]
}

@test "a rollback that undid nothing still stops a commit and a new entry" {
    three
    run seriatim_journal_undo "$python" "$file" false
    [ "$status" -eq 1 ]
    [ "$(states "$file")" = "open pending pending pending" ]
    run seriatim_journal_commit "$python" "$file"
    [ "$status" -eq 1 ]
    run seriatim_journal_add "$python" "$file" d
    [ "$status" -eq 1 ]
    [ "$(states "$file")" = "open pending pending pending" ]
}

@test "an entry without a kind is refused, and the journal can still be read" {
    three
    run seriatim_journal_add "$python" "$file"
    [ "$status" -eq 1 ]
    [ "$(states "$file")" = "open pending pending pending" ]
    seriatim_journal_undo "$python" "$file" undo
    [ "$(states "$file")" = "rolledback undone undone undone" ]
}

@test "an entry that could not be read back is refused, and nothing is written" {
    three
    before="$(cat "$file")"
    run seriatim_journal_add "$python" "$file" ""
    [ "$status" -eq 1 ]
    run seriatim_journal_add "$python" "$file" d $'\xff'
    [ "$status" -eq 1 ]
    [ "$(cat "$file")" = "$before" ]
}

@test "a journal that others can write takes no entry and is not committed" {
    three
    before="$(cat "$file")"
    sys_stat() { if [ "$1" = "$file" ]; then echo "501 700"; else echo "0 700"; fi; }
    run seriatim_journal_add "$python" "$file" d
    [ "$status" -eq 1 ]
    run seriatim_journal_commit "$python" "$file"
    [ "$status" -eq 1 ]
    [ "$(cat "$file")" = "$before" ]
}

@test "a link to the directory, spelled with a slash at the end, is refused" {
    ln -s "$dir" "$tmp/alias"
    run seriatim_journal_lock "$python" "$tmp/alias/"
    [ "$status" -eq 1 ]
    run seriatim_journal_state "$python" "$tmp/alias/"
    [ "$status" -eq 1 ]
}

@test "a journal or directory that others can write is refused unread" {
    three
    for unsafe in "501 700" "0 720" "0 702"; do
        sys_stat() { echo "$unsafe"; }
        run seriatim_journal_state "$python" "$dir"
        [ "$status" -eq 1 ]
        run seriatim_journal_undo "$python" "$file" undo
        [ "$status" -eq 1 ]
    done
    sys_stat() { echo "0 700"; }
    mv "$file" "$tmp/elsewhere"
    ln -s "$tmp/elsewhere" "$file"
    run seriatim_journal_state "$python" "$dir"
    [ "$status" -eq 1 ]
    run seriatim_journal_undo "$python" "$file" undo
    [ "$status" -eq 1 ]
    [ ! -s "$tmp/calls" ]
}

@test "a broken journal fails, and nothing is undone" {
    three
    for text in '' '{"status": "open"' '{"status": "done", "entries": []}' \
        '{"status": "open", "entries": [{"args": [], "state": "pending"}]}' \
        '{"status": "complete", "completed": "2027-01-01T00:00:00Z", "entries": {}}' \
        '{"status": "complete", "completed": "2027-01-01T00:00:00Z", "entries": ""}' \
        '{"status": "complete", "completed": "2027-01-01T00:00:00Z", "entries": [{"args": "a", "state": "undone"}]}' \
        '{"status": "complete", "completed": "2027-01-01T00:00:00Z", "entries": [{"args": [""], "state": "undone"}]}' \
        '{"status": "complete", "completed": "2027-01-01T00:00:00Z", "entries": [{"args": ["a\u0000b"], "state": "undone"}]}' \
        '{"status": "complete", "completed": "2027-01-01T00:00:00Z", "entries": [{"args": ["\udc80"], "state": "undone"}]}'; do
        printf '%s' "$text" >"$file"
        run seriatim_journal_state "$python" "$dir"
        [ "$status" -eq 1 ]
        run seriatim_journal_undo "$python" "$file" undo
        [ "$status" -eq 1 ]
    done
    [ ! -s "$tmp/calls" ]
}

@test "a journal in a state that no run writes does not count as committed" {
    three
    seriatim_journal_commit "$python" "$file"
    second="$(seriatim_journal_new "$python" "$dir")"
    [ "$(seriatim_journal_state "$python" "$dir")" = unfinished ]
    entry() { printf '{"args": ["a"], "state": "%s"}' "$1"; }
    for text in '"status": "complete", "completed": "2027-01-01T00:00:00Z", "going_back": true, "entries": []' \
        "\"status\": \"rolledback\", \"going_back\": true, \"entries\": [$(entry pending)]" \
        "\"status\": \"rolledback\", \"entries\": [$(entry undone)]" \
        "\"status\": \"complete\", \"completed\": \"2027-01-01T00:00:00Z\", \"entries\": [$(entry undone)]" \
        "\"status\": \"open\", \"entries\": [$(entry kept)]" \
        '"status": "open", "going_back": false, "entries": []'; do
        printf '{%s}' "$text" >"$second"
        run seriatim_journal_state "$python" "$dir"
        [ "$status" -eq 1 ]
        run seriatim_journal_undo "$python" "$second" undo
        [ "$status" -eq 1 ]
    done
    [ ! -s "$tmp/calls" ]
}

@test "an undo that fails with 3 leaves its entry pending" {
    three
    fails() { ( exit 3 ); }
    run seriatim_journal_undo "$python" "$file" fails
    [ "$status" -eq 1 ]
    [ "$(states "$file")" = "open pending pending pending" ]
}

@test "a complete journal without a valid completion time is refused" {
    three
    for completed in '' ', "completed": null' ', "completed": ""' ', "completed": "today"'; do
        printf '{"status": "complete", "entries": []%s}' "$completed" >"$file"
        run seriatim_journal_state "$python" "$dir"
        [ "$status" -eq 1 ]
    done
}

@test "a subshell that closed the lock's descriptor does not hold the lock" {
    three
    before="$(cat "$file")"
    closed() {
        exec 9>&-
        seriatim_journal_add "$python" "$file" d
    }
    run closed
    [ "$status" -eq 1 ]
    [[ "$output" == *"the journal lock is not held"* ]] || return 1
    relock() {
        exec 9>&-
        seriatim_journal_lock "$python" "$dir"
    }
    run relock
    [ "$status" -eq 1 ]
    [[ "$output" == *"another run holds the journal lock"* ]] || return 1
    [ "$(cat "$file")" = "$before" ]
    # Once the holder lets go, the subshell takes the lock itself and can say so truthfully.
    (
        exec 9>&-
        while [ ! -e "$tmp/released" ]; do sleep 0.1; done
        seriatim_journal_lock "$python" "$dir" && ! (other) 2>/dev/null
    ) 3>&- &
    child=$!
    seriatim_journal_unlock
    : >"$tmp/released"
    wait "$child"
}

@test "the lock file opened again, without the lock, does not count" {
    three
    reopened() {
        exec 9>>"$dir/lock"
        seriatim_journal_add "$python" "$file" d
    }
    run reopened
    [ "$status" -eq 1 ]
}

@test "a descriptor that is another file does not count as the lock" {
    three
    exec 9>>"$tmp/other"
    run seriatim_journal_add "$python" "$file" d
    [ "$status" -eq 1 ]
}

@test "a staging file left writable by others does not become the journal" {
    three
    : >"$file.new"
    chmod 0666 "$file.new"
    seriatim_journal_add "$python" "$file" d
    run "$python" -c 'import os, sys
print(oct(os.stat(sys.argv[1]).st_mode & 0o777))' "$file"
    [ "$output" = 0o600 ]
}

@test "the rollback gets its arguments as UTF-8 under a locale that is not" {
    seriatim_journal_lock "$python" "$dir"
    file="$(seriatim_journal_new "$python" "$dir")"
    name=$'caf\xc3\xa9 \xe2\x98\x83'
    LC_ALL=en_US.ISO8859-1 seriatim_journal_add "$python" "$file" a "$name"
    LC_ALL=en_US.ISO8859-1 seriatim_journal_undo "$python" "$file" undo
    [ "$(cat "$tmp/calls")" = "<a><$name>" ]
}

@test "a commit whose directory flush fails is told apart from one that wrote nothing" {
    three
    no_flush True
    run seriatim_journal_commit "$python" "$file"
    [ "$status" -eq 4 ]
    [ "$(states "$file")" = "complete pending pending pending" ]
}

# Makes the directory flush fail, for the operations that match the Python condition.
no_flush() {
    SERIATIM_JOURNAL_PY='
import fcntl, os, stat, sys
fcntl.F_FULLFSYNC = None
real = os.fsync
def fsync(fd):
    if ('"$1"') and stat.S_ISDIR(os.fstat(fd).st_mode):
        raise OSError("no flush")
    real(fd)
os.fsync = fsync
'"$SERIATIM_JOURNAL_PY"
}

@test "a rollback that can't durably mark the journal unfinished undoes nothing" {
    three
    no_flush True
    run seriatim_journal_undo "$python" "$file" undo
    [ "$status" -eq 4 ]
    [ ! -s "$tmp/calls" ]
    [ "$(states "$file")" = "open pending pending pending" ]
}

@test "a mark that was published but not flushed does not count as a failed undo" {
    three
    no_flush 'sys.argv[1] == "mark"'
    seriatim_journal_undo "$python" "$file" undo
    [ "$(states "$file")" = "rolledback undone undone undone" ]
}

@test "a new journal that was published but not flushed is still named" {
    seriatim_journal_lock "$python" "$dir"
    no_flush True
    run seriatim_journal_new "$python" "$dir"
    [ "$status" -eq 4 ]
    [ "$output" = "$dir/1.json" ]
}
