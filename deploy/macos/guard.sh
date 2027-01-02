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

# Whether launchd says it has no such job (113). A query that fails any other way is not a yes.
job_absent() {
    local status=0
    sys_launchctl print "system/$1" >/dev/null 2>&1 || status=$?
    [ "$status" = 113 ]
}

# sidecar_gone PIDS: whether the node job is confirmed not loaded, none of PIDS is left and no
# sidecar runs. A process table that can't be read is not a yes.
sidecar_gone() {
    local pid running
    job_absent "$NODE_JOB" || return 1
    PROCESSES="$(sys_ps -axww -o pid=,ppid=,command= 2>/dev/null)" || return 1
    [ -n "$PROCESSES" ] || return 1
    [ -z "$(sidecars)" ] || return 1
    running="$(printf '%s\n' "$PROCESSES" | awk '{ print $1 }')"
    for pid in $1; do
        if in_list "$pid" "$running"; then return 1; fi
    done
}

# managed_process PID: whether the system, not the command line, says that the process belongs
# to the sidecar's account and runs an installed program. lsof lists the program first.
managed_process() {
    local found program
    found="$(sys_lsof -a -p "$1" -u "$NODE_ACCOUNT" -d txt -Fn 2>/dev/null)" || return 1
    program="$(printf '%s\n' "$found" | awk '/^n/ { print substr($0, 2); exit }')"
    case "$program" in
        "$PROGRAMS"/*) return 0 ;;
        *) return 1 ;;
    esac
}

# signal_orphans SIGNAL: send it to each sidecar left that is ours. Call it only once the job is
# gone, when launchd no longer stops them and can't start them again. It is sent as the
# sidecar's account, never as root, so the kernel refuses it for any other account's process.
signal_orphans() {
    local pid
    PROCESSES="$(sys_ps -axww -o pid=,ppid=,command= 2>/dev/null)" || return 0
    for pid in $(sidecars); do
        managed_process "$pid" || continue
        seriatim_log WARN "sending $1 to a sidecar left without its job"
        sys_as_account "$NODE_ACCOUNT" /bin/kill "-$1" "$pid" 2>/dev/null || true
    done
}

# The one way the guard ends the sidecar: unload its job, end what is left once the job is
# gone, and confirm that its processes are gone, all within one deadline.
stop_sidecar() {
    local before="" job waited termed=0
    if job="$(job_pid "$NODE_JOB")"; then
        PROCESSES="$(sys_ps -axww -o pid=,ppid=,command= 2>/dev/null)"
        before="$job $(tree "$job")"
    fi
    if ! job_absent "$NODE_JOB"; then
        seriatim_log WARN "stopping the sidecar"
        # Judged by what is left afterwards, not by what launchctl says.
        sys_launchctl bootout "system/$NODE_JOB" >/dev/null 2>&1 || true
    fi
    for ((waited = 0; waited <= STOP_WAIT; waited++)); do
        if sidecar_gone "$before"; then return 0; fi
        if [ "$termed" = 0 ] && job_absent "$NODE_JOB"; then
            signal_orphans TERM
            termed=1
        fi
        [ "$waited" = "$STOP_WAIT" ] || sleep 1
    done
    # As launchd does at the end of a job's ExitTimeOut.
    if job_absent "$NODE_JOB"; then
        signal_orphans KILL
        sleep 1
        if sidecar_gone "$before"; then return 0; fi
    fi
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
    # Root writes only where root alone can (TD-slice-6 §2).
    root_only_chain "$(dirname "$PF_TOKEN")" || return 1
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
    # Only the form the installer writes: Ollama takes its default port for others, so the
    # rules could guard the wrong one.
    [[ "$host" =~ ^127\.0\.0\.1:([1-9][0-9]{0,4})$ ]] || return 1
    OLLAMA_PORT="${BASH_REMATCH[1]}"
    [ "$OLLAMA_PORT" -le 65535 ] || return 1
    local live=0
    ollama_runs_at "$host" || live=$?
    # No process to ask: an anchor that already names this port stands, but none replaces it.
    CONFIRMED=1
    [ "$live" != 2 ] || CONFIRMED=0
    [ "$live" != 1 ]
}

# ollama_runs_at HOST: whether the running Ollama job has this OLLAMA_HOST. launchd keeps the
# definition it loaded, so an edited plist can name a port that nothing serves. Returns 0 if it
# has, or no Ollama job is loaded; 2 if the loaded job has no process; else 1, an environment
# that can't be read included.
ollama_runs_at() {
    local text pid live
    job_absent "$OLLAMA_JOB" && return 0
    text="$(sys_launchctl print "system/$OLLAMA_JOB" 2>/dev/null)" || return 1
    pid="$(printf '%s\n' "$text" | awk '$1 == "pid" && $2 == "=" { print $3; exit }')"
    [ -n "$pid" ] || return 2
    live="$(process_environment "$pid" | tr '\0' '\n' | sed -n 's/^OLLAMA_HOST=//p')"
    [ "$live" = "$1" ]
}

load_rules() {
    local rules
    rules="$(seriatim_pf_rules "$PY" "$OLLAMA_PORT" "${ADDRESSES[@]}")" || return 1
    printf '%s\n' "$rules" | sys_pfctl -a "$SERIATIM_PF_ANCHOR" -f - >/dev/null 2>&1
}

# guard_sidecar STATE: steps 2 to 4 of §4.2. Only a committed install loads the sidecar.
guard_sidecar() {
    local state="$1" held=1 inputs=1 policy=1 stopped=0 reason
    if ! hold_reference; then
        seriatim_log ERROR "our pf reference can't be held"
        held=0
    fi
    if ! read_policy_inputs; then
        seriatim_log ERROR "the gateway addresses or Ollama's port can't be read, or differ from the running job's"
        inputs=0
    elif ! reason="$(policy_holds "$PY" "$OLLAMA_PORT" "${ADDRESSES[@]}")"; then
        seriatim_log ERROR "the pf policy does not hold: $reason"
        policy=0
    fi
    # One stop for every fault, so a process that won't end delays the repair only once.
    # Without our reference, another program releasing its own could turn pf off.
    if [ "$held$inputs$policy" != 111 ]; then
        stop_sidecar || stopped=1
    fi
    # Stopped first, so no listener or open connection outlives the policy. The rules are
    # loaded even if a process is left: they only restrict.
    if [ "$policy" = 0 ]; then
        if [ "$CONFIRMED" = 0 ]; then
            seriatim_log ERROR "the Ollama job has no process to confirm its port: the anchor is left as it is"
            return 1
        fi
        load_rules || seriatim_log ERROR "the pf rules can't be loaded"
        if ! reason="$(policy_holds "$PY" "$OLLAMA_PORT" "${ADDRESSES[@]}")"; then
            seriatim_log ERROR "the pf policy still does not hold, the sidecar stays off: $reason"
            return 1
        fi
    fi
    [ "$held$inputs$stopped" = 110 ] || return 1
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
# commit in the journal. Not if the guard started it within the last day. Returns 0 if it is
# due, 1 if not, and 2 if that can't be read.
maintenance_due() {
    local list state file
    local complete=()
    list="$(seriatim_journal_list "$PY" "$SERIATIM_JOURNAL_DIR")" || return 2
    while read -r state file; do
        [ "$state" != complete ] || complete[${#complete[@]}]="$file"
    done <<<"$list"
    "$PY" -I -S -c '
import calendar, json, os, sys, time

summary, kicked, journals = sys.argv[1], sys.argv[2], sys.argv[3:]
now = time.time()


def age(text):
    return now - calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


def due():
    try:
        if 0 <= now - os.stat(kicked).st_mtime < 86400:
            return False
    except FileNotFoundError:
        pass
    try:
        with open(summary, encoding="utf-8") as f:
            try:
                return age(json.load(f)["time"]) > 8 * 86400
            except (ValueError, KeyError, TypeError):
                return True  # a summary that says no time is no record of a run
    except FileNotFoundError:
        pass
    committed = []
    for path in journals:
        with open(path, encoding="utf-8") as f:
            committed.append(json.load(f)["completed"])
    return bool(committed) and age(max(committed)) > 8 * 86400


try:
    sys.exit(0 if due() else 1)
except Exception:
    sys.exit(2)
' "$SUMMARY" "$KICKED" ${complete[@]+"${complete[@]}"}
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
    local due=0
    maintenance_due || due=$?
    case "$due" in
        0) ;;
        1) return 0 ;;
        *)
            seriatim_log ERROR "whether the maintenance is due can't be read"
            return 1
            ;;
    esac
    # A new file, so that nothing an old link names is written.
    root_only_chain "$(dirname "$KICKED")" && rm -f "$KICKED" && : >"$KICKED" || return 1
    seriatim_log INFO "starting the overdue maintenance"
    sys_launchctl kickstart "system/$MAINTENANCE_JOB"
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
        # Judged by that try: the run that held it may have ended since.
        [ -z "$SERIATIM_JOURNAL_CONTENDED" ] || return 0
        seriatim_log ERROR "the journal lock can't be taken"
        stop_sidecar
        return 1
    fi
    if ! state="$(seriatim_journal_state "$PY" "$SERIATIM_JOURNAL_DIR")"; then
        seriatim_log ERROR "the journal can't be read: the install is not taken as committed"
        state=unreadable
    fi
    # Not committed, and no job or sidecar left: nothing to keep, and nothing to change.
    if [ "$state" = committed ] || ! sidecar_gone ""; then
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
