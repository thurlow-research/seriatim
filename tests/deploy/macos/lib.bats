#!/usr/bin/env bats
# deploy/macos/lib.sh. A test that proves a TD ID starts its name with it in brackets.
# bash 3.2 does not fail a test at a false `[[ ]]` unless it is the last command: end each one
# with `|| return 1`.

setup() {
    source "$BATS_TEST_DIRNAME/../../../deploy/macos/lib.sh"
    python="$(command -v python3)"
    config="$BATS_TEST_TMPDIR/seriatim-deploy.json"
}

@test "on macOS the scripts are tested on bash 3.2" {
    [ "$(uname -s)" = Darwin ] || skip "not macOS"
    [ "${BASH_VERSINFO[0]}" -eq 3 ]
}

@test "a log line has the time, the level and the message on one line" {
    run seriatim_log WARN $'two\r\nlines'
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\ WARN\ two\ \ lines$ ]]
}

@test "a log line is appended to the file as it is printed" {
    printf 'earlier\n' >"$BATS_TEST_TMPDIR/log"
    run seriatim_log INFO "hello" "$BATS_TEST_TMPDIR/log"
    [ "$status" -eq 0 ]
    [ "$(sed -n 1p "$BATS_TEST_TMPDIR/log")" = earlier ]
    [ "$(sed -n 2p "$BATS_TEST_TMPDIR/log")" = "$output" ]
}

@test "a log file that cannot be written, and an unknown level, fail" {
    run seriatim_log INFO "hello" "$BATS_TEST_TMPDIR/none/log"
    [ "$status" -ne 0 ]
    run seriatim_log DEBUG "hello"
    [ "$status" -eq 2 ]
}

@test "the deploy config's values are read" {
    printf '{"s": "a b", "l": ["x", "y"], "o": {"k": 1}}' >"$config"
    run seriatim_deploy_config "$python" "$config"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    run seriatim_deploy_config "$python" "$config" s
    [ "$output" = "a b" ]
    run seriatim_deploy_config "$python" "$config" l
    [ "$output" = $'x\ny' ]
    run seriatim_deploy_config "$python" "$config" o
    [ "$output" = '{"k": 1}' ]
    run seriatim_deploy_config "$python" "$config" absent
    [ "$status" -eq 3 ]
    [ -z "$output" ]
}

@test "a missing, broken or non-object deploy config fails without repeating it" {
    run seriatim_deploy_config "$python" "$config"
    [ "$status" -eq 1 ]
    for text in '{"admin_key": "sk-secret"' '["sk-secret"]' '"sk-secret"' ''; do
        printf '%s' "$text" >"$config"
        run seriatim_deploy_config "$python" "$config" admin_key
        [ "$status" -eq 1 ]
        [[ "$output" != *sk-secret* ]] || return 1
        [[ "$output" == *"$config"* ]] || return 1
    done
}
