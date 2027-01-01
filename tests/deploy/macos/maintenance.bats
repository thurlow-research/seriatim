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
    sys_as_account() {
        printf '%s key=%s\n' "$*" "${SERIATIM_PULL_KEY:-}" >>"$CALLS"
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
    base_python() { echo "$hostpy"; }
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
    [ "$(grep -c -- '-m seriatim_node pull --url http://127.0.0.1:11434 ' "$CALLS")" -eq 2 ]
    [ "$(tail -n 1 "$CALLS")" = check ]
    [ "$(sed -n 1p <<<"$output")" = "pulled a:1" ]
}

@test "[MU1] the key is in the environment, as the node account, and on no command line" {
    run update
    grep -q '^_seriatim-node --preserve-env=SERIATIM_PULL_KEY /venv/bin/python -I .* key=sk-secret$' "$CALLS"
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

@test "a log directory others can write stops maintenance before anything runs" {
    UNSAFE=1 run maintain
    [ "$status" -ne 0 ]
    [ ! -s "$CALLS" ]
}
