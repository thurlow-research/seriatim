#!/bin/bash
# The guard and maintenance jobs, which run as root (TD-slice-6 §2, §3). The job's plist starts
# this only after the installed scripts pass §2's rule. It needs no installed program to start
# the job's script, and a log it can't use never stops the script. /bin/bash 3.2.
#
# usage: root-job.sh LOG SCRIPT
# shellcheck shell=bash

# Root runs only the system's tools, so this comes before anything runs.
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH

SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" || exit 1
# shellcheck source=deploy/macos/lib.sh
source "$SCRIPTS/lib.sh" || exit 1

MAX_LOG_BYTES=$((10 * 1024 * 1024))

sys_exec() { exec "$@"; }

# usable_log LOG: whether root alone can write it and every directory above it, and it is a
# regular file or not there yet. Opening anything else, such as a pipe, can wait for ever.
usable_log() {
    root_only_chain "$(dirname "$1")" || return 1
    [ -e "$1" ] || [ -L "$1" ] || return 0
    [ -f "$1" ] && root_only_chain "$1"
}

# Five files in all, as logpipe.py keeps. The job is its log's only writer, runs once at a
# time and ends, so rotating before it starts is enough.
rotate_log() {
    local log="$1" size number
    [ -f "$log" ] || return 0
    size="$(wc -c <"$log")" || return 0
    [ "$size" -gt "$MAX_LOG_BYTES" ] || return 0
    for number in 3 2 1; do
        [ ! -e "$log.$number" ] || mv -f "$log.$number" "$log.$((number + 1))"
    done
    mv -f "$log" "$log.1"
}

root_job() {
    local log="$1" script="$2"
    # All may read the log.
    umask 022
    if usable_log "$log"; then
        rotate_log "$log"
        exec >>"$log" 2>&1
    else
        logger -t seriatim "ERROR a root job's log can't be used: it runs without it"
    fi
    sys_exec /bin/bash "$script"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    root_job "$@"
fi
