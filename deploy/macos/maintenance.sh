#!/bin/bash
# The weekly maintenance of a macOS node (TD-slice-6 §8, as TD-slice-5 §7): update the models,
# which runs the local-only check (it requires the guard and node jobs), delete this script's
# logs older than 30 days, and write last-maintenance.json. Run it with sudo. /bin/bash 3.2.
#
# It exits non-zero if anything failed.
# shellcheck shell=bash

# Root runs only the system's tools, so this comes before anything runs.
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH

SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" || exit 1
# shellcheck source=deploy/macos/check-local-only.sh
source "$SCRIPTS/check-local-only.sh" || exit 1

LOG_DIR="/Library/Application Support/seriatim/logs/maintenance"

run_update() { /bin/bash "$SCRIPTS/update-models.sh"; }

# make_trusted_dir DIR: create what is missing of DIR, each part only below a chain that root
# alone can write. A chain that fails is left as it was.
make_trusted_dir() {
    if [ -e "$1" ] || [ -L "$1" ]; then
        root_only_chain "$1"
        return
    fi
    make_trusted_dir "$(dirname "$1")" || return 1
    mkdir "$1" 2>/dev/null || [ -d "$1" ]
}

# Root writes and deletes here, so only root may be able to change it or any parent of it.
log_dir_ready() {
    make_trusted_dir "$LOG_DIR" && root_only_chain "$LOG_DIR"
}

# Delete this script's own logs last written more than 30 days ago. The service logs are
# logpipe.py's to rotate.
delete_old_logs() {
    find "$LOG_DIR" -maxdepth 1 -type f -name 'maintenance-*.log' -mtime +30 -exec rm -f {} +
}

# write_summary PYTHON STATUS OUTPUT: write last-maintenance.json from the update's output
# lines, replacing it in one step. Each run stages in a file of its own, so two runs at once
# publish whole summaries, and the one that finishes last stays. As journal.sh does, it flushes
# the staged file before the rename and the directory after it, so a power loss keeps it.
write_summary() {
    "$1" -I -S -c '
import datetime, fcntl, json, os, re, sys, tempfile

def flush(fd):
    # On macOS fsync leaves the data in the drive cache.
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is None:
        os.fsync(fd)
    else:
        fcntl.fcntl(fd, full)

models, checks = [], []
for line in sys.stdin.read().splitlines():
    done = re.fullmatch(r"pulled (.+)", line)
    failed = re.fullmatch(r"failed (\S+?): (.*)", line)
    check = re.fullmatch(r"(PASS|FAIL|N/A) (\S+) .*", line)
    if done:
        models.append({"model": done[1], "result": "pulled"})
    elif failed:
        models.append({"model": failed[1], "result": "failed: " + failed[2]})
    elif check:
        checks.append({"id": check[2], "result": check[1]})
summary = {
    "time": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "ok": sys.argv[2] == "0",
    "models": models,
    "checks": checks,
}
path = os.path.join(sys.argv[1], "last-maintenance.json")
fd, staged = tempfile.mkstemp(dir=sys.argv[1], prefix="last-maintenance.", suffix=".new")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(summary, f)
        f.write("\n")
        os.fchmod(f.fileno(), 0o644)
        f.flush()
        flush(f.fileno())
    os.replace(staged, path)
    directory = os.open(sys.argv[1], os.O_RDONLY)
    try:
        flush(directory)
    finally:
        os.close(directory)
finally:
    if os.path.exists(staged):
        os.remove(staged)
' "$LOG_DIR" "$2" <<<"$3"
}

main() {
    local log output python pinned status=0
    umask 022
    log_dir_ready || {
        seriatim_log ERROR "the maintenance log directory can't be used: nothing was done"
        return 1
    }
    log="$LOG_DIR/maintenance-$(date -u +%Y%m%dT%H%M%SZ).log"
    output="$(run_update 2>&1)" || status=1
    printf '%s\n' "$output" | tee -a "$log" || status=1
    delete_old_logs || {
        seriatim_log ERROR "old logs could not be deleted" "$log"
        status=1
    }
    if python="$(find_python)" && pinned="$(base_python "$python")" &&
        write_summary "$pinned" "$status" "$output"; then
        :
    else
        seriatim_log ERROR "last-maintenance.json could not be written" "$log"
        status=1
    fi
    return "$status"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main
fi
