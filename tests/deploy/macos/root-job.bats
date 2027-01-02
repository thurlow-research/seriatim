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

@test "nothing is appended to a log that anyone but root can write" {
    find_python() { return 1; }
    echo "$FIX/logs/guard.log" >"$FIX/untrusted"
    : >"$FIX/logs/guard.log"

    run job

    ran_without_them || return 1
    [ ! -s "$FIX/logs/guard.log" ] || return 1
    [[ "$output" == *"can't be trusted"* ]]
}
