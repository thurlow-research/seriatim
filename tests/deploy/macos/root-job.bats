#!/usr/bin/env bats
# deploy/macos/root-job.sh (TD-slice-6 §2, §3). bash 3.2 does not fail a test at a false `[[ ]]`
# unless it is the last command: end each one with `|| return 1`.

setup() {
    FIX="$BATS_TEST_TMPDIR/node"
    mkdir -p "$FIX/logs"
    source "$BATS_TEST_DIRNAME/../../../deploy/macos/root-job.sh"
    SCRIPTS="$FIX/scripts"
    : >"$FIX/untrusted"

    # The installed Python, and what root owns: neither exists here.
    find_python() { echo /v/python; }
    base_python() { echo /p/python3.12; }
    root_only_chain() { ! grep -qxF -- "$1" "$FIX/untrusted"; }
    # What would replace the job's process.
    sys_exec() { printf '%s\n' "$*" >>"$FIX/started"; }
}

job() { root_job "$FIX/logs/guard.log" "$FIX/scripts/guard.sh"; }

# Only the system's bash ran the script, with neither the installed Python nor logpipe.py.
ran_without_them() {
    [ "$(cat "$FIX/started")" = "/bin/bash $FIX/scripts/guard.sh" ]
}

@test "a trusted Python runs logpipe.py without site start-up" {
    run job

    [ "$status" = 0 ] || return 1
    [ "$(cat "$FIX/started")" = \
        "/p/python3.12 -I -S $FIX/scripts/logpipe.py $FIX/logs/guard.log /bin/bash $FIX/scripts/guard.sh" ]
}

@test "a venv Python that fails the check is not run" {
    find_python() { return 1; }

    run job

    ran_without_them || return 1
    grep -q "can't be trusted" "$FIX/logs/guard.log"
}

@test "a pinned Python that fails the check is not run" {
    base_python() { return 1; }

    run job

    ran_without_them
}

@test "a logpipe.py that anyone but root can write is not run" {
    echo "$FIX/scripts/logpipe.py" >"$FIX/untrusted"

    run job

    ran_without_them
}

@test "a trusted Python writes no log that anyone but root can write" {
    echo "$FIX/logs/guard.log" >"$FIX/untrusted"
    : >"$FIX/logs/guard.log"

    run job

    ran_without_them || return 1
    [ ! -s "$FIX/logs/guard.log" ]
}

@test "a log directory that anyone but root can write gets no logpipe.py" {
    echo "$FIX/logs" >"$FIX/untrusted"

    run job

    ran_without_them || return 1
    [ ! -e "$FIX/logs/guard.log" ]
}

@test "nothing is appended to a log that anyone but root can write" {
    find_python() { return 1; }
    echo "$FIX/logs/guard.log" >"$FIX/untrusted"
    : >"$FIX/logs/guard.log"

    run job

    ran_without_them || return 1
    [ ! -s "$FIX/logs/guard.log" ] || return 1
    [[ "$output" == *"can't be trusted"* ]]
}

# The startup step of a root plist, as launchd runs it, with the fixture as /usr and /usr/local
# and this user as root. launchctl and logger record, and ls lists $FIX/acl where it has no -e.
plist_entry() {
    local name="$1" log="$2" plist="$BATS_TEST_DIRNAME/../../../deploy/macos" program
    program="$(python3 -I -c '
import plistlib, sys

with open(sys.argv[1], "rb") as f:
    program = plistlib.load(f)["ProgramArguments"][2]
fix, uid = sys.argv[2], sys.argv[3]
program = program.replace("/usr /usr/local", f"{fix}/usr {fix}/usr/local")
program = program.replace("p=/usr/local/", f"p={fix}/usr/local/").replace("-user 0", f"-user {uid}")
print(program)
' "$plist/org.seriatim.$name.plist" "$FIX" "$(id -u)")" || return 2
    export FIX
    launchctl() { printf '%s\n' "$*" >>"$FIX/launchctl"; }
    logger() { :; }
    export -f launchctl logger
    if [ "$(uname)" != Darwin ] || [ -s "$FIX/acl" ] || [ -e "$FIX/acl.on" ]; then
        # $FIX/acl, and an entry on the directory $FIX/acl.on names, if -lde asks for it.
        ls() {
            local on arg
            cat "$FIX/acl"
            on="$(cat "$FIX/acl.on" 2>/dev/null)"
            for arg; do
                if [ "$1" = -lde ] && [ "$arg" = "$on" ]; then echo " 0: user:someone allow add_file"; fi
            done
        }
        export -f ls
    fi
    /bin/bash -c "$program" seriatim-root-job "$log" "$FIX/usr/local/seriatim/scripts/$name.sh"
}

# The installed scripts, with an entry that only records that it ran.
installed() {
    local scripts="$FIX/usr/local/seriatim/scripts"
    rm -rf "$FIX/usr" "$FIX/launchctl" "$FIX/acl.on"
    mkdir -p "$scripts"
    : >"$FIX/acl"
    echo 'printf "%s\n" "$*" >>"$FIX/started"' >"$scripts/root-job.sh"
    : >"$scripts/lib.sh"
    chmod -R go-w "$FIX/usr"
}

# rejected NAME: nothing installed ran, and the sidecar's job was unloaded.
rejected() {
    run plist_entry "$1" "$FIX/logs/$1.log"
    [ "$status" = 1 ] || return 1
    [ ! -e "$FIX/started" ] || return 1
    [ "$(cat "$FIX/launchctl")" = "bootout system/org.seriatim.node" ]
}

@test "each root plist starts the entry when the scripts are root's alone" {
    local name
    for name in guard maintenance; do
        installed
        rm -f "$FIX/started"

        run plist_entry "$name" "$FIX/logs/$name.log"

        [ "$status" = 0 ] || return 1
        [ "$(cat "$FIX/started")" = \
            "$FIX/logs/$name.log $FIX/usr/local/seriatim/scripts/$name.sh" ] || return 1
        [ ! -e "$FIX/launchctl" ] || return 1
    done
}

@test "each root plist reads no installed script that anyone but root can change" {
    local name path
    for name in guard maintenance; do
        for path in usr usr/local usr/local/seriatim usr/local/seriatim/scripts \
            usr/local/seriatim/scripts/root-job.sh usr/local/seriatim/scripts/lib.sh; do
            installed
            chmod g+w "$FIX/$path"
            rejected "$name" || return 1
        done

        installed
        ln -s lib.sh "$FIX/usr/local/seriatim/scripts/journal.sh"
        rejected "$name" || return 1

        installed
        echo " 0: user:someone allow write" >"$FIX/acl"
        rejected "$name" || return 1

        for path in usr usr/local usr/local/seriatim usr/local/seriatim/scripts; do
            installed
            echo "$FIX/$path" >"$FIX/acl.on"
            rejected "$name" || return 1
        done

        installed
        rm -rf "$FIX/usr/local/seriatim/scripts"
        rejected "$name" || return 1
    done
}

@test "each root plist runs its script without writing a log that is not root's" {
    local name scripts="$FIX/usr/local/seriatim/scripts" source="$BATS_TEST_DIRNAME/../../../deploy/macos"
    for name in guard maintenance; do
        installed
        cp "$source/root-job.sh" "$source/check-local-only.sh" "$source/lib.sh" "$scripts/"
        echo 'echo the script ran' >"$scripts/$name.sh"
        chmod -R go-w "$FIX/usr"
        # Owned by this user, not by root.
        echo before >"$FIX/logs/$name.log"

        run plist_entry "$name" "$FIX/logs/$name.log"

        [ "$status" = 0 ] || return 1
        [[ "$output" == *"the script ran"* ]] || return 1
        [ "$(cat "$FIX/logs/$name.log")" = before ] || return 1
    done
}
