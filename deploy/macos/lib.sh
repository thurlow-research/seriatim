# What the macOS deploy scripts share (TD-slice-6 §1): logging and the deploy config.
# Each system call a script makes is wrapped here, so that bats can stub it; a wrapper is
# added with the first script that calls it. Sourced, not run. /bin/bash 3.2.
# shellcheck shell=bash

# seriatim_log LEVEL MESSAGE [FILE]: write "<UTC time> <LEVEL> <message>" to stdout and, with
# FILE, append it there. A line break in the message becomes a space. Never pass a key or an
# address.
seriatim_log() {
    local level="$1" message="$2" file="${3:-}" line
    case "$level" in
        INFO | WARN | ERROR) ;;
        *)
            printf 'seriatim_log: unknown level: %s\n' "$level" >&2
            return 2
            ;;
    esac
    message="${message//$'\r'/ }"
    message="${message//$'\n'/ }"
    line="$(date -u +%Y-%m-%dT%H:%M:%SZ) $level $message" || return 1
    if [ -n "$file" ]; then
        printf '%s\n' "$line" >>"$file" || return 1
    fi
    printf '%s\n' "$line"
}

# seriatim_deploy_config PYTHON CONFIG [KEY]: read the deploy config, a JSON object, with
# PYTHON. With no KEY, only check it. With KEY, print its value: a string as it is, a list of
# strings one per line, anything else as JSON on one line. A missing key returns 3. It holds a
# key, so no error repeats its content.
seriatim_deploy_config() {
    local status=0
    "$1" -I -c '
import json, sys

try:
    with open(sys.argv[1], encoding="utf-8") as f:
        config = json.load(f)
except Exception:
    sys.exit(1)
if not isinstance(config, dict):
    sys.exit(1)
if len(sys.argv) > 2:
    if sys.argv[2] not in config:
        sys.exit(3)
    value = config[sys.argv[2]]
    if isinstance(value, str):
        print(value)
    elif isinstance(value, list) and all(isinstance(v, str) for v in value):
        for v in value:
            print(v)
    else:
        print(json.dumps(value))
' "${@:2}" || status=$?
    if [ "$status" -ne 0 ] && [ "$status" -ne 3 ]; then
        printf "the deploy config can't be read as a JSON object: %s\n" "$2" >&2
    fi
    return "$status"
}
