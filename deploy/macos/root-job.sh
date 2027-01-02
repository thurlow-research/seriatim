#!/bin/bash
# The guard and maintenance jobs, which run as root (TD-slice-6 §2, §3). The job's plist starts
# this only after the installed scripts pass §2's rule. The job's script runs under logpipe.py
# if the installed Python, logpipe.py and the log pass it too; else without logpipe.py, so the
# guard still stops the sidecar. /bin/bash 3.2.
#
# usage: root-job.sh LOG SCRIPT
# shellcheck shell=bash

# Root runs only the system's tools, so this comes before anything runs.
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH

SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" || exit 1
# shellcheck source=deploy/macos/check-local-only.sh
source "$SCRIPTS/check-local-only.sh" || exit 1

sys_exec() { exec "$@"; }

root_job() {
    local log="$1" script="$2" python pinned logged=0
    # Root writes the log, with logpipe.py or without it, only where root alone can write.
    if root_only_chain "$(dirname "$log")" &&
        { [ ! -e "$log" ] && [ ! -L "$log" ] || root_only_chain "$log"; }; then
        logged=1
    fi
    if python="$(find_python)" && pinned="$(base_python "$python")" &&
        root_only_chain "$SCRIPTS/logpipe.py"; then
        if [ "$logged" = 1 ]; then
            # -S, as the check assumes: site start-up would run files it didn't look at.
            sys_exec "$pinned" -I -S "$SCRIPTS/logpipe.py" "$log" /bin/bash "$script"
            return
        fi
        seriatim_log ERROR "the log can't be trusted: the job runs without it"
    else
        if [ "$logged" = 1 ]; then exec >>"$log" 2>&1; fi
        seriatim_log ERROR "the installed Python or logpipe.py can't be trusted: the job runs without them"
    fi
    sys_exec /bin/bash "$script"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    root_job "$@"
fi
