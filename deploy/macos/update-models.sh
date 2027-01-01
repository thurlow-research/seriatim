#!/bin/bash
# Pull each model the deploy config lists through the sidecar, then run the local-only check
# (SPEC REQ-54; TD-slice-6 §8, as TD-slice-5 §7). Run it with sudo. /bin/bash 3.2.
#
# It prints one line per model, "pulled <model>" or "failed <model>: <step>: <reason>", then the
# check's lines, and exits non-zero if either failed. No output line holds the key.
# shellcheck shell=bash

# The check's file gives the system PATH, the pinned and venv Pythons' trust rules, the deploy
# config's path and lib.sh. Its own main does not run when it is sourced.
SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/macos/check-local-only.sh
source "$SCRIPTS/check-local-only.sh"

SIDECAR_URL="http://127.0.0.1:$SERIATIM_SIDECAR_PORT"

run_check() { /bin/bash "$SCRIPTS/check-local-only.sh"; }

# The listed models, one per line. Fails unless "models" is absent or a list of names.
listed_models() {
    "$1" -I -S -c '
import json, sys

with open(sys.argv[1], encoding="utf-8") as f:
    models = json.load(f).get("models", [])
if not isinstance(models, list):
    sys.exit(1)
for m in models:
    if not isinstance(m, str) or not m or not m.isprintable() or m != m.strip():
        sys.exit(1)
for m in models:
    print(m)
' "$CONFIG" 2>/dev/null
}

# pull_one VENV_PYTHON KEY MODEL: pull as the sidecar's account, never as root, and print the
# result line. The key goes in the environment, not on a command line.
pull_one() {
    local line status=0
    line="$(
        set -o pipefail
        cd / || exit 1
        export SERIATIM_PULL_KEY="$2"
        sys_as_account "$NODE_ACCOUNT" --preserve-env=SERIATIM_PULL_KEY \
            "$1" -I -m seriatim_node pull --url "$SIDECAR_URL" --model "$3" \
            </dev/null 2>/dev/null | tail -n 1
    )" || status=$?
    case "$line" in
        "pulled $3")
            if [ "$status" -eq 0 ]; then
                printf '%s\n' "$line"
                return 0
            fi
            ;;
        "failed $3: "*)
            printf '%s\n' "${line//"$2"/***}"
            return 1
            ;;
    esac
    printf 'failed %s: pull: no result (exit %s)\n' "$3" "$status"
    return 1
}

# Pull every listed model; a failed one does not stop the others.
pull_models() {
    local python pinned key models model failed=0
    python="$(find_python)" || {
        seriatim_log ERROR "the sidecar's Python can't be trusted or found: nothing was pulled"
        return 1
    }
    pinned="$(base_python "$python")" || {
        seriatim_log ERROR "the pinned Python can't be trusted or found: nothing was pulled"
        return 1
    }
    models="$(listed_models "$pinned")" || {
        seriatim_log ERROR "the deploy config's models can't be read: nothing was pulled"
        return 1
    }
    if [ -z "$models" ]; then
        seriatim_log INFO "no models are listed: nothing to pull"
        return 0
    fi
    key="$(seriatim_deploy_config "$pinned" "$CONFIG" admin_key 2>/dev/null)" && [ -n "$key" ] || {
        seriatim_log ERROR "the deploy config gives no admin key: nothing was pulled"
        return 1
    }
    while IFS= read -r model; do
        pull_one "$python" "$key" "$model" || failed=1
    done <<<"$models"
    return "$failed"
}

main() {
    local status=0
    pull_models || status=1
    run_check || status=1
    return "$status"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main
fi
