#!/usr/bin/env bats
# deploy/macos/update-models.sh and maintenance.sh, with the sidecar, the check and the trust
# rules stubbed (check-local-only.bats tests those).
# bash 3.2 does not fail a test at a false `[[ ]]` unless it is the last command: end each one
# with `|| return 1`.

setup() {
    hostpy="$(command -v python3)"
    macos="$BATS_TEST_DIRNAME/../../../deploy/macos"
    FIX="$BATS_TEST_TMPDIR"
    CALLS="$FIX/calls"
    : >"$CALLS"
    printf '{"models": ["a:1", "bad:1", "c:1"], "admin_key": "sk-secret"}' >"$FIX/deploy.json"
}

# The stubs go in after the script is sourced, so they replace its functions.
update() {
    # shellcheck source=deploy/macos/update-models.sh
    source "$macos/update-models.sh"
    CONFIG="$FIX/deploy.json"
    find_python() { echo /venv/bin/python; }
    base_python() { echo "$hostpy"; }
    check_owner() { [ -z "${FOREIGN:-}" ] || problem "a foreign listener"; }
    sys_ps() { :; }
    sys_as_account() {
        local key=""
        IFS= read -r key
        printf '%s key=%s\n' "${*//$'\n'/ }" "$key" >>"$CALLS"
        local model="${*: -1}"
        echo '{"status": "downloading"}'
        case "$model" in
            bad:1)
                echo "failed $model: pull: refused sk-secret"
                return 1
                ;;
            silent:1) return 7 ;;
        esac
        echo "pulled $model"
    }
    run_check() {
        echo check >>"$CALLS"
        echo "PASS bind Ollama's port listens on loopback only"
        return "${CHECK_STATUS:-0}"
    }
    main
}

maintain() {
    # shellcheck source=deploy/macos/maintenance.sh
    source "$macos/maintenance.sh"
    LOG_DIR="$FIX/logs/maintenance"
    find_python() { echo /venv/bin/python; }
    base_python() { echo "${SUMMARY_PYTHON:-$hostpy}"; }
    root_only_chain() { return "${UNSAFE:-0}"; }
    run_update() {
        echo update >>"$CALLS"
        printf '%s\n' "pulled a:1" "failed bad:1: verify: not listed" \
            "FAIL firewall only the gateway reaches 11434"
        return "${UPDATE_STATUS:-0}"
    }
    main
}

summary() {
    "$hostpy" -c 'import json, sys
print(json.dumps(json.load(open(sys.argv[1]))[sys.argv[2]]))' \
        "$FIX/logs/maintenance/last-maintenance.json" "$1"
}

@test "[MU1] each listed model is pulled once through the sidecar, then the check runs" {
    printf '{"models": ["a:1", "c:1"], "admin_key": "sk-secret"}' >"$FIX/deploy.json"
    run update
    [ "$status" -eq 0 ]
    [ "$(grep -c -- '--model a:1 ' "$CALLS")" -eq 1 ]
    [ "$(grep -c -- '--model c:1 ' "$CALLS")" -eq 1 ]
    [ "$(grep -c -- '-m seriatim_node pull --own-account-peer --url http://127.0.0.1:11434 ' "$CALLS")" -eq 2 ]
    [ "$(tail -n 1 "$CALLS")" = check ]
    [ "$(sed -n 1p <<<"$output")" = "pulled a:1" ]
}

@test "[MU1] the key is in the environment, as the node account, and on no command line" {
    run update
    grep -q '^_seriatim-node /bin/bash -c .* bash /venv/bin/python -I -m seriatim_node pull .* key=sk-secret$' "$CALLS"
    [ "$(grep -c -- 'sk-secret.*key=' "$CALLS")" -eq 0 ]
    [[ "$output" != *sk-secret* ]] || return 1
}

@test "[MU2] a failed pull still runs the others and the check, and exits non-zero" {
    run update
    [ "$status" -ne 0 ]
    [[ "$output" == *"failed bad:1: pull: refused ***"* ]] || return 1
    [[ "$output" == *"pulled c:1"* ]] || return 1
    [ "$(tail -n 1 "$CALLS")" = check ]
}

@test "[MU2] a pull with no result line, and a failed check, each exit non-zero" {
    printf '{"models": ["silent:1"], "admin_key": "sk-secret"}' >"$FIX/deploy.json"
    run update
    [ "$status" -ne 0 ]
    [[ "$output" == *"failed silent:1: pull: no result (exit 7)"* ]] || return 1
    printf '{"models": []}' >"$FIX/deploy.json"
    CHECK_STATUS=1 run update
    [ "$status" -ne 0 ]
}

@test "[MU2] every listed model is pulled when no file can be written" {
    # bash 3.2 puts a here-string in a temporary file, and skips the loop it feeds when it can't.
    run /bin/bash -c '
        source "$1/update-models.sh"
        CONFIG=$2 hostpy=$3
        find_python() { echo /venv/bin/python; }
        base_python() { echo "$hostpy"; }
        sidecar_owns_port() { :; }
        sys_as_account() { cat >/dev/null; echo "pulled ${*: -1}"; }
        run_check() { :; }
        trap "" XFSZ
        ulimit -f 0
        main' bash "$macos" "$FIX/deploy.json" "$hostpy"
    [ "$status" -eq 0 ]
    [ "$output" = "$(printf '%s\n' "pulled a:1" "pulled bad:1" "pulled c:1")" ]
}

@test "the key is not sent unless the sidecar owns the port" {
    FOREIGN=1 run update
    [ "$status" -ne 0 ]
    [[ "$output" == *"failed a:1: pull: port 11434 is not confirmed"* ]] || return 1
    [ "$(cat "$CALLS")" = check ]
}

@test "the command the node account runs puts the key in the pull's environment" {
    source "$macos/update-models.sh"
    printf '#!/bin/sh\nfor last; do :; done\necho "pulled $last $SERIATIM_PULL_KEY"\n' >"$FIX/python"
    chmod +x "$FIX/python"
    sys_as_account() { shift; "$@"; }
    sidecar_owns_port() { :; }
    run pull_one "$FIX/python" sk-secret a:1
    [[ "$output" == "failed a:1: pull: no result"* ]] || return 1
    sys_as_account() { shift; "$@" | sed 's/ sk-secret$//'; }
    run pull_one "$FIX/python" sk-secret a:1
    [ "$output" = "pulled a:1" ]
}

@test "the scripts take no tool from the caller's PATH" {
    printf '#!/bin/sh\ntouch "%s/ran"\n' "$FIX" >"$FIX/dirname"
    chmod +x "$FIX/dirname"
    for script in update-models maintenance; do
        PATH="$FIX:$PATH" /bin/bash -c 'source "$1"' bash "$macos/$script.sh"
    done
    [ ! -e "$FIX/ran" ]
}

@test "an empty list pulls nothing and says so, and still runs the check" {
    printf '{"models": []}' >"$FIX/deploy.json"
    run update
    [ "$status" -eq 0 ]
    [[ "$output" == *"no models are listed"* ]] || return 1
    [ "$(cat "$CALLS")" = check ]
}

@test "unreadable models or a missing key pull nothing, and the check still runs" {
    for text in '{"models": "a:1"}' '{"models": [""]}' '{"models": ["a:1"]}' 'not json'; do
        printf '%s' "$text" >"$FIX/deploy.json"
        : >"$CALLS"
        run update
        [ "$status" -ne 0 ]
        [ "$(cat "$CALLS")" = check ]
    done
}

@test "[MU3] maintenance writes the summary with each model's and check's result" {
    run maintain
    [ "$status" -eq 0 ]
    [ "$(summary ok)" = true ]
    [ "$(summary models)" = '[{"model": "a:1", "result": "pulled"}, {"model": "bad:1", "result": "failed: verify: not listed"}]' ]
    [ "$(summary checks)" = '[{"id": "firewall", "result": "FAIL"}]' ]
    [[ "$(summary time)" =~ ^\"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}Z\"$ ]] || return 1
    grep -q '^pulled a:1$' "$FIX"/logs/maintenance/maintenance-*.log
}

@test "[MU3] maintenance deletes only its own old logs" {
    mkdir -p "$FIX/logs/maintenance"
    for name in maintenance-old.log maintenance-new.log other.log; do
        : >"$FIX/logs/maintenance/$name"
    done
    touch -t 200001010000 "$FIX/logs/maintenance/maintenance-old.log" "$FIX/logs/maintenance/other.log"
    run maintain
    [ "$status" -eq 0 ]
    [ ! -e "$FIX/logs/maintenance/maintenance-old.log" ]
    [ -e "$FIX/logs/maintenance/maintenance-new.log" ]
    [ -e "$FIX/logs/maintenance/other.log" ]
}

@test "[MU3] a failed update exits non-zero and is written to the summary" {
    UPDATE_STATUS=1 run maintain
    [ "$status" -ne 0 ]
    [ "$(summary ok)" = false ]
}

@test "a log directory others can write stops maintenance before anything is made or runs" {
    UNSAFE=1 run maintain
    [ "$status" -ne 0 ]
    [ ! -s "$CALLS" ]
    [ ! -e "$FIX/logs" ]
}

@test "the summary reaches the disk before it is published, and then its directory does" {
    # A Python that notes each flush and rename, called as `-I -S -c CODE DIR STATUS`.
    cat >"$FIX/noting.py" <<'PY'
import fcntl, os, stat, sys

calls, code = sys.argv[1], sys.argv[2]
sys.argv = ["-c"] + sys.argv[3:]
fsync, control, replace = os.fsync, fcntl.fcntl, os.replace


def note(what):
    with open(calls, "a") as f:
        print(what, file=f)


def flushed(fd):
    note("flush dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "flush file")


def noted_fsync(fd):
    flushed(fd)
    fsync(fd)


def noted_fcntl(fd, op, *args):
    if op == getattr(fcntl, "F_FULLFSYNC", None):
        flushed(fd)
    return control(fd, op, *args)


def noted_replace(source, target):
    note("replace")
    replace(source, target)


os.fsync, fcntl.fcntl, os.replace = noted_fsync, noted_fcntl, noted_replace
exec(compile(code, "summary", "exec"), {})
PY
    printf '#!/bin/sh\ncode=$4\nshift 4\nexec "%s" -I -S "%s" "%s" "$code" "$@"\n' \
        "$hostpy" "$FIX/noting.py" "$CALLS" >"$FIX/python"
    chmod +x "$FIX/python"
    SUMMARY_PYTHON="$FIX/python" run maintain
    [ "$status" -eq 0 ]
    [ "$(grep -v '^update$' "$CALLS")" = "$(printf '%s\n' "flush file" replace "flush dir")" ]
    [ "$(summary ok)" = true ]
}

@test "another run's staging file is left alone, and none of this run's is left behind" {
    mkdir -p "$FIX/logs/maintenance"
    echo other >"$FIX/logs/maintenance/last-maintenance.json.new"
    run maintain
    [ "$status" -eq 0 ]
    [ "$(cat "$FIX/logs/maintenance/last-maintenance.json.new")" = other ]
    [ "$(summary ok)" = true ]
    [ "$(find "$FIX/logs/maintenance" -name 'last-maintenance.*' | wc -l)" -eq 2 ]
}
