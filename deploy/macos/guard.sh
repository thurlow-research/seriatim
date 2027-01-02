#!/bin/bash
# The guard of a macOS node (TD-slice-6 §4.2). launchd runs it at boot and every 60 s, as root.
# It is the only thing that loads the sidecar outside an installer run: only for a committed
# install, and only while the pf policy holds. It stops the sidecar when a run finds that the
# policy no longer does. It also loads and catches up the weekly maintenance (§5, §8).
# /bin/bash 3.2.
# shellcheck shell=bash

# Root runs only the system's tools, so this comes before anything runs.
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH

SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" || exit 1
# shellcheck source=deploy/macos/check-local-only.sh
source "$SCRIPTS/check-local-only.sh" || exit 1
# shellcheck source=deploy/macos/journal.sh
source "$SCRIPTS/journal.sh" || exit 1

MAINTENANCE_JOB="org.seriatim.maintenance"
SUMMARY="/Library/Application Support/seriatim/logs/maintenance/last-maintenance.json"
# When the guard last started the maintenance job, so one that leaves no summary is not
# started again every minute.
KICKED="/usr/local/etc/seriatim/maintenance.kicked"
# How long to wait, in seconds, for the sidecar's processes to end: longer than its plist's
# ExitTimeOut, after which launchd kills it.
STOP_WAIT=70

# sidecar_gone PIDS: whether the node job is not loaded, none of PIDS is left and no sidecar
# runs. A process table that can't be read is not a yes.
sidecar_gone() {
    local pid running
    job_loaded "$NODE_JOB" && return 1
    PROCESSES="$(sys_ps -axww -o pid=,ppid=,command= 2>/dev/null)" || return 1
    [ -n "$PROCESSES" ] || return 1
    [ -z "$(sidecars)" ] || return 1
    running="$(printf '%s\n' "$PROCESSES" | awk '{ print $1 }')"
    for pid in $1; do
        if in_list "$pid" "$running"; then return 1; fi
    done
}

# Unload the sidecar and confirm that its processes are gone.
stop_sidecar() {
    local before="" job waited
    if job="$(job_pid "$NODE_JOB")"; then
        PROCESSES="$(sys_ps -axww -o pid=,ppid=,command= 2>/dev/null)"
        before="$job $(tree "$job")"
    fi
    if job_loaded "$NODE_JOB"; then
        seriatim_log WARN "stopping the sidecar"
        # Judged by what is left afterwards, not by what launchctl says.
        sys_launchctl bootout "system/$NODE_JOB" >/dev/null 2>&1 || true
    fi
    for ((waited = 0; waited <= STOP_WAIT; waited++)); do
        if sidecar_gone "$before"; then return 0; fi
        [ "$waited" = "$STOP_WAIT" ] || sleep 1
    done
    seriatim_log ERROR "the sidecar's processes are not confirmed gone"
    return 1
}

# Hold our own reference on pf, whether or not pf was already on, so that another program
# releasing its own can't turn pf off. A run that finds its token listed takes no second one.
hold_reference() {
    local token references listed=0 output
    token="$(cat "$PF_TOKEN" 2>/dev/null)"
    references="$(sys_pfctl -s References 2>/dev/null)" || return 1
    reference_listed "$token" "$references" || listed=$?
    case "$listed" in
        0) return 0 ;;
        1) ;;
        *)
            # A table that can't be read, but holds the token: take no second reference.
            # One that doesn't hold it anywhere, an empty one included, lists no such token.
            if printf '%s\n' "$references" | grep -qwF -- "$token"; then return 1; fi
            ;;
    esac
    output="$(sys_pfctl -E 2>&1)" || return 1
    token="$(printf '%s\n' "$output" | awk '$1 == "Token" && $2 == ":" { print $3; exit }')"
    case "$token" in
        "" | *[!0-9]*) return 1 ;;
    esac
    if ! store_token "$token"; then
        # A reference nobody remembers would be taken again every run.
        sys_pfctl -X "$token" >/dev/null 2>&1
        return 1
    fi
}

store_token() {
    local staged="$PF_TOKEN.new"
    rm -f "$staged" || return 1
    (umask 077 && printf '%s\n' "$1" >"$staged") || return 1
    mv -f "$staged" "$PF_TOKEN"
}

# The gateway addresses, into ADDRESSES, and Ollama's port, from the root-owned deploy config
# and Ollama plist.
read_policy_inputs() {
    local gateways gateway host
    ADDRESSES=()
    gateways="$(seriatim_deploy_config "$PY" "$CONFIG" gateway_addresses)" || return 1
    while IFS= read -r gateway; do
        if [ -n "$gateway" ]; then ADDRESSES[${#ADDRESSES[@]}]="$gateway"; fi
    done <<<"$gateways"
    [ "${#ADDRESSES[@]}" != 0 ] || return 1
    host="$(plist_env "$LAUNCH_DAEMONS/$OLLAMA_JOB.plist" OLLAMA_HOST)" || return 1
    OLLAMA_PORT="${host##*:}"
    case "$OLLAMA_PORT" in
        "" | *[!0-9]*) return 1 ;;
    esac
}

load_rules() {
    local rules
    rules="$(seriatim_pf_rules "$PY" "$OLLAMA_PORT" "${ADDRESSES[@]}")" || return 1
    printf '%s\n' "$rules" | sys_pfctl -a "$SERIATIM_PF_ANCHOR" -f - >/dev/null 2>&1
}

# guard_sidecar STATE: steps 2 to 4 of §4.2. Only a committed install loads the sidecar.
guard_sidecar() {
    local state="$1" held=1 stopped=0 reason
    if ! hold_reference; then
        seriatim_log ERROR "our pf reference can't be held"
        held=0
    fi
    if ! read_policy_inputs; then
        seriatim_log ERROR "the gateway addresses or Ollama's port can't be read"
        stop_sidecar
        return 1
    fi
    if ! reason="$(policy_holds "$PY" "$OLLAMA_PORT" "${ADDRESSES[@]}")"; then
        seriatim_log ERROR "the pf policy does not hold: $reason"
        # Before any repair, so no listener or open connection outlives the policy. The
        # rules are loaded even if a process is left: they only restrict.
        stop_sidecar || stopped=1
        load_rules || seriatim_log ERROR "the pf rules can't be loaded"
        if ! reason="$(policy_holds "$PY" "$OLLAMA_PORT" "${ADDRESSES[@]}")"; then
            seriatim_log ERROR "the pf policy still does not hold, the sidecar stays off: $reason"
            return 1
        fi
        [ "$stopped" = 0 ] || return 1
    fi
    [ "$held" = 1 ] || return 1
    [ "$state" = committed ] || return 0
    job_loaded "$NODE_JOB" && return 0
    # One that outlived its job still has its port and its connections.
    if ! sidecar_gone ""; then
        seriatim_log ERROR "a sidecar process outside its job is left: nothing is loaded"
        return 1
    fi
    seriatim_log INFO "loading the sidecar"
    if ! sys_launchctl bootstrap system "$NODE_PLIST"; then
        seriatim_log ERROR "the sidecar can't be loaded"
        return 1
    fi
}

# Whether the maintenance is over eight days old: by its summary, or with none, by the newest
# commit in the journal. Not if the guard started it within the last day.
maintenance_due() {
    "$PY" -I -S -c '
import calendar, json, os, sys, time

summary, journals, kicked = sys.argv[1:]
now = time.time()


def age(text):
    return now - calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


try:
    if 0 <= now - os.stat(kicked).st_mtime < 86400:
        sys.exit(1)
except FileNotFoundError:
    pass
try:
    with open(summary, encoding="utf-8") as f:
        seconds = age(json.load(f)["time"])
except FileNotFoundError:
    committed = []
    for name in os.listdir(journals):
        if name.endswith(".json"):
            with open(os.path.join(journals, name), encoding="utf-8") as f:
                journal = json.load(f)
            if journal["status"] == "complete":
                committed.append(journal["completed"])
    if not committed:
        sys.exit(1)
    seconds = age(max(committed))
except (ValueError, KeyError, TypeError):
    sys.exit(0)  # a summary that says no time is no record of a run
sys.exit(0 if seconds > 8 * 86400 else 1)
' "$SUMMARY" "$SERIATIM_JOURNAL_DIR" "$KICKED"
}

# A run interrupted after the commit left maintenance disabled; a node that was off at its
# calendar time has not run it.
keep_maintenance() {
    if ! job_loaded "$MAINTENANCE_JOB"; then
        seriatim_log INFO "loading the maintenance job"
        sys_launchctl enable "system/$MAINTENANCE_JOB" &&
            sys_launchctl bootstrap system "$LAUNCH_DAEMONS/$MAINTENANCE_JOB.plist" || {
            seriatim_log ERROR "the maintenance job can't be loaded"
            return 1
        }
    fi
    maintenance_due || return 0
    : >"$KICKED" || return 1
    seriatim_log INFO "starting the overdue maintenance"
    sys_launchctl kickstart "system/$MAINTENANCE_JOB"
}

# Whether another process holds the journal's lock, as an installer run does.
locked_elsewhere() {
    "$PY" -I -S -c '
import fcntl, sys

with open(sys.argv[1], "a") as f:
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(0)
sys.exit(1)
' "$SERIATIM_JOURNAL_DIR/lock"
}

guard() {
    local python state status=0
    if ! { python="$(find_python)" && PY="$(base_python "$python")"; }; then
        seriatim_log ERROR "the installed Python can't be trusted"
        stop_sidecar
        return 1
    fi
    if ! seriatim_journal_trusted "$SERIATIM_JOURNAL_DIR"; then
        stop_sidecar
        return 1
    fi
    # An installer run holds it, and looks after the sidecar until it ends.
    if ! seriatim_journal_lock "$PY" "$SERIATIM_JOURNAL_DIR"; then
        locked_elsewhere && return 0
        seriatim_log ERROR "the journal lock can't be taken"
        stop_sidecar
        return 1
    fi
    if ! state="$(seriatim_journal_state "$PY" "$SERIATIM_JOURNAL_DIR")"; then
        seriatim_log ERROR "the journal can't be read: the install is not taken as committed"
        state=unreadable
    fi
    # Not committed and not loaded: nothing to keep, and nothing to change.
    if [ "$state" = committed ] || job_loaded "$NODE_JOB"; then
        guard_sidecar "$state" || status=1
    fi
    if [ "$state" = committed ]; then
        keep_maintenance || status=1
    fi
    seriatim_journal_unlock
    return "$status"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    guard
fi
