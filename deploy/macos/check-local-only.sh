#!/bin/bash
# The local-only check of a macOS node (SPEC REQ-53; TD-slice-6 §7). It changes no setting.
#
# It prints one line per item, "PASS|FAIL|N/A <id> <text>", then a timestamped summary, and
# exits 1 if any item failed. An item it can't read is a FAIL. No line holds an address, a
# name, a path or a key, so the output can be pasted. Run it with sudo. /bin/bash 3.2.
# shellcheck shell=bash

# Root runs only the system's tools, never one a user can put first on the caller's PATH.
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH
# CPython takes its own path from either of these, even in isolated mode.
unset __PYVENV_LAUNCHER__ PYTHONEXECUTABLE

# shellcheck source=deploy/macos/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

CONFIG="/usr/local/etc/seriatim/seriatim-deploy.json"
NODE_TOML="/usr/local/etc/seriatim/node.toml"
PF_TOKEN="/usr/local/etc/seriatim/pf.token"
NODE_PLIST="/usr/local/seriatim/launchd/org.seriatim.node.plist"
LAUNCH_DAEMONS="/Library/LaunchDaemons"
LAUNCH_AGENTS="/Library/LaunchAgents"
APPLICATIONS="/Applications"
USERS_DIR="/Users"
NODE_JOB="org.seriatim.node"
OLLAMA_JOB="org.seriatim.ollama"
GUARD_JOB="org.seriatim.guard"
PROGRAMS="/usr/local/seriatim"
NODE_ACCOUNT="_seriatim-node"
# A line of "ls -le" for an access control entry that lets someone write.
ACL_WRITE='^ *[0-9]+: .* allow .*(write|append|delete|add_file|add_subdirectory|chown)'

problem() { PROBLEMS="${PROBLEMS:+$PROBLEMS; }$1"; }

# Whether only root can write this one file or directory: root owns it, neither its group nor
# others may write it, and no access control entry lets anyone write. A link's own permissions
# don't matter.
root_only() {
    local info listing
    info="$(sys_stat "$1")" || return 1
    [ "${info%% *}" = 0 ] || return 1
    if [ ! -L "$1" ]; then
        (((8#${info##* } & 8#022) == 0)) || return 1
    fi
    listing="$(sys_acl "$1")" || return 1
    if printf '%s\n' "$listing" | grep -Eq "$ACL_WRITE"; then
        return 1
    fi
}

# Whether a program is one root may run (TD-slice-6 §2): it is in the installed programs, and
# it, every parent of it and whatever a link leads to are root's alone. Only the program itself
# may be a link, never a directory on its way.
trusted_program() {
    local path="$1" part hops=0
    while [ "$hops" -lt 8 ]; do
        case "$path" in
            */../* | */./* | */.. | */.) return 1 ;;
            "$PROGRAMS"/*) ;;
            *) return 1 ;;
        esac
        root_only "$path" || return 1
        part="$(dirname "$path")"
        while [ "$part" != / ]; do
            [ ! -L "$part" ] && root_only "$part" || return 1
            part="$(dirname "$part")"
        done
        if [ ! -L "$path" ]; then
            [ -f "$path" ] && [ -x "$path" ]
            return
        fi
        part="$(sys_readlink "$path")" || return 1
        case "$part" in
            /*) path="$part" ;;
            *) path="$(dirname "$path")/$part" ;;
        esac
        hops=$((hops + 1))
    done
    return 1
}

# Whether a path, with its "." and ".." taken out as text, is in the venvs or the Pythons.
in_runtime() {
    printf '%s\n' "$1" | awk -v venv="$PROGRAMS/venv" -v python="$PROGRAMS/python" '
        {
            n = split($0, part, "/")
            depth = 0
            for (i = 1; i <= n; i++) {
                if (part[i] == "" || part[i] == ".") continue
                if (part[i] == "..") { if (depth) depth--; continue }
                kept[++depth] = part[i]
            }
            path = ""
            for (i = 1; i <= depth; i++) path = path "/" kept[i]
            exit !(index(path "/", venv "/") == 1 || index(path "/", python "/") == 1)
        }'
}

# Whether root alone can write everything Python loads (TD-slice-6 §2): each file and directory
# under the venvs and the Pythons, and no link there leads anywhere else. Isolated mode still
# runs the installation's own start-up files, so the launcher alone is not enough.
trusted_runtime() {
    local tree found listing link target
    for tree in "$PROGRAMS/venv" "$PROGRAMS/python"; do
        [ ! -L "$tree" ] && [ -d "$tree" ] || return 1
        # The tree's own access control list, which the listing of its content leaves out.
        root_only "$tree" || return 1
        found="$(sys_unsafe_entries "$tree")" || return 1
        [ -z "$found" ] || return 1
        listing="$(sys_acl_tree "$tree")" || return 1
        if printf '%s\n' "$listing" | grep -Eq "$ACL_WRITE"; then return 1; fi
        found="$(sys_links "$tree")" || return 1
        while IFS= read -r link; do
            [ -n "$link" ] || continue
            target="$(sys_readlink "$link")" || return 1
            case "$target" in
                /*) ;;
                *) target="$(dirname "$link")/$target" ;;
            esac
            # What the link says, and where it ends up.
            in_runtime "$target" || return 1
            target="$(sys_resolve "$link")" || return 1
            in_runtime "$target" || return 1
        done <<<"$found"
    done
}

# Whether root alone can write a path and every directory above it, none of them reached
# through a link (TD-slice-6 §2).
root_only_chain() {
    local part="$1"
    while [ "$part" != / ]; do
        [ ! -L "$part" ] && root_only "$part" || return 1
        part="$(dirname "$part")"
    done
}

# The node plist's program arguments name the venv's Python just before "-m seriatim_node".
find_python() {
    local i=0 arg previous="" before=""
    # It names the program, and gives the sidecar's settings.
    root_only_chain "$NODE_PLIST" || return 1
    while arg="$(sys_plist_buddy -c "Print :ProgramArguments:$i" "$NODE_PLIST" 2>/dev/null)"; do
        if [ "$previous" = "-m" ] && [ "$arg" = "seriatim_node" ]; then
            trusted_program "$before" && trusted_runtime || return 1
            printf '%s\n' "$before"
            return 0
        fi
        before="$previous"
        previous="$arg"
        i=$((i + 1))
    done
    return 1
}

# no_library_zip PREFIX XY: nowhere CPython would find its library zipped, which it looks for
# before os.py: lib/pythonXY.zip beside the program and in every directory above it. A "lib"
# there that anyone but root can write would let one appear after the check.
no_library_zip() {
    local dir="$1/bin" lib
    while :; do
        lib="${dir%/}/lib"
        if [ -e "$lib" ] || [ -L "$lib" ]; then
            [ ! -e "$lib/python$2.zip" ] && [ ! -L "$lib/python$2.zip" ] || return 1
            lib="$(sys_resolve "$lib")" && root_only_chain "$lib" || return 1
        fi
        [ "$dir" != / ] || return 0
        dir="$(dirname "$dir")"
    done
}

# base_python LAUNCHER: the pinned Python the venv's launcher leads to, the one root runs, if
# its start-up takes nothing from outside it (TD-slice-6 §2). With -I -S it reads no venv, site
# or .pth file. CPython then finds its library from the program's own place, unless one of the
# override files says otherwise, or the library is missing and it falls back to a path fixed
# when it was built.
base_python() {
    local program name prefix found version
    program="$(sys_resolve "$1")" || return 1
    case "$program" in
        "$PROGRAMS"/python/*/bin/python3.[0-9]*) ;;
        *) return 1 ;;
    esac
    trusted_program "$program" || return 1
    name="${program##*/}"
    prefix="${program%/bin/*}"
    [ -f "$prefix/lib/$name/os.py" ] && [ -d "$prefix/lib/$name/lib-dynload" ] || return 1
    found="$(sys_startup_overrides "$prefix")" || return 1
    [ -z "$found" ] || return 1
    version="${name#python}"
    no_library_zip "$prefix" "${version//[!0-9]/}" || return 1
    printf '%s\n' "$program"
}

# The sidecar's settings as it resolves them itself, with the node plist's environment. This
# loads the venv's packages, so it runs as the sidecar's account and never as root.
show_config() {
    [ "$PY" != false ] || return 1
    sys_as_account "$NODE_ACCOUNT" "$PY" -I -S -c '
import plistlib, subprocess, sys

with open(sys.argv[1], "rb") as f:
    environment = plistlib.load(f).get("EnvironmentVariables", {})
run = subprocess.run(
    [sys.argv[2], "-I", "-m", "seriatim_node", "show-config"],
    env=environment,
    capture_output=True,
    timeout=60,
)
if run.returncode != 0:
    sys.exit(1)
sys.stdout.buffer.write(run.stdout)
' "$NODE_PLIST" "$NODE_PYTHON"
}

# setting KEY: one of the sidecar's settings; empty when unset. Fails if none were read.
setting() {
    [ -n "$SETTINGS" ] || return 1
    printf '%s' "$SETTINGS" | "$PY" -I -S -c '
import json, sys

value = json.load(sys.stdin).get(sys.argv[1])
if value is not None:
    print(json.dumps(value) if not isinstance(value, str) else value)
' "$1"
}

# The host and the port of the sidecar's ollama_url, the host as a canonical address.
ollama_target() {
    local url
    url="$(setting ollama_url)" || return 1
    "$PY" -I -S -c '
import ipaddress, sys, urllib.parse

url = urllib.parse.urlsplit(sys.argv[1])
print(ipaddress.ip_address(url.hostname), url.port or 80)
' "$url"
}

plist_env() {
    "$PY" -I -S -c '
import plistlib, sys

with open(sys.argv[1], "rb") as f:
    value = plistlib.load(f).get("EnvironmentVariables", {}).get(sys.argv[2])
if value is not None:
    print(value)
' "$1" "$2"
}

job_loaded() { sys_launchctl print "system/$1" >/dev/null 2>&1; }

job_pid() {
    local text pid
    text="$(sys_launchctl print "system/$1" 2>/dev/null)" || return 1
    pid="$(printf '%s\n' "$text" | awk '$1 == "pid" && $2 == "=" { print $3; exit }')"
    [ -n "$pid" ] || return 1
    printf '%s\n' "$pid"
}

# The process and its descendants, one id per line.
tree() {
    printf '%s\n' "$PROCESSES" | awk -v root="$1" '
        { parent[$1] = $2 }
        END {
            for (pid in parent) {
                p = pid
                for (n = 0; n < 64 && p != ""; n++) {
                    if (p == root) { print pid; break }
                    p = parent[p]
                }
            }
        }'
}

in_list() { printf '%s\n' "$2" | grep -qx -- "$1"; }

# "<pid> <address>" for each listener on a port; nothing when there is none.
listeners() {
    local found status=0
    found="$(sys_lsof -nP "-iTCP:$1" -sTCP:LISTEN -Fpn 2>/dev/null)" || status=$?
    if [ "$status" != 0 ]; then
        # lsof exits 1 when nothing matches. Records with a failure are only part of the list.
        [ "$status" = 1 ] && [ -z "$found" ]
        return
    fi
    printf '%s\n' "$found" | awk '
        /^p/ { pid = substr($0, 2) }
        /^n/ { a = substr($0, 2); sub(/:[0-9]+$/, "", a); gsub(/[][]/, "", a); print pid, a }'
}

is_loopback() {
    case "$1" in
        127.* | ::1) return 0 ;;
        *) return 1 ;;
    esac
}

# The pids of serving sidecars. logpipe.py carries its child's command line and is not one.
sidecars() {
    printf '%s\n' "$PROCESSES" | awk '
        /logpipe\.py/ { next }
        /( -m seriatim_node|\/seriatim-node)[ \t]*$/ { print $1 }'
}

# Whether a process started strictly after a file last changed, by its modification time and
# its change time, so a file moved or copied into place with an old time still counts.
started_after() {
    local started
    # In UTC: a local time is said twice when the clocks go back.
    started="$(TZ=UTC0 LC_ALL=C sys_ps -o lstart= -p "$1")" || return 2
    "$PY" -I -S -c '
import calendar, os, sys, time

started = calendar.timegm(time.strptime(" ".join(sys.argv[1].split()), "%a %b %d %H:%M:%S %Y"))
info = os.stat(sys.argv[2])
sys.exit(0 if started > max(info.st_mtime, info.st_ctime) else 1)
' "$started" "$2"
}

# runs_with PID PLIST: whether the process's environment is the plist's. launchd keeps the
# definition it loaded, so a job restarted after an edit can still run the old values, one
# removed from the plist included. No setting of ours, Ollama's or CUDA's may come from elsewhere.
runs_with() {
    process_environment "$1" | "$PY" -I -S -c '
import plistlib, sys

with open(sys.argv[1], "rb") as f:
    want = plistlib.load(f).get("EnvironmentVariables", {})
have = dict(x.split("=", 1) for x in sys.stdin.buffer.read().decode("utf-8", "surrogateescape").split("\0") if "=" in x)
if not have:
    sys.exit(2)
if any(k.startswith(("SERIATIM_NODE_", "OLLAMA_", "CUDA_")) and k not in want for k in have):
    sys.exit(1)
sys.exit(0 if all(have.get(k) == str(v) for k, v in want.items()) else 1)
' "$2"
}

# process_environment PID: its environment's entries, each ended by a NUL. Prints nothing if
# they can't be read.
process_environment() {
    sys_procargs "$PY" "$1" | "$PY" -I -S -c '
import struct, sys

record = sys.stdin.buffer.read()
count = struct.unpack_from("i", record)[0]
# The count, the executable, NULs to align, then the arguments and the environment.
rest = record[record.index(b"\0", 4) :].lstrip(b"\0").split(b"\0")[count:]
for entry in rest:
    if not entry:
        break
    sys.stdout.buffer.write(entry + b"\0")
' 2>/dev/null
}

# same_environment PID WHAT PLIST: a problem if the process runs other values than the plist's.
same_environment() {
    local status=0
    runs_with "$1" "$3" || status=$?
    case "$status" in
        0) ;;
        1) problem "the $2 does not run with its plist's environment" ;;
        *) return 1 ;;
    esac
}

# loaded PID WHAT FILE...: a problem if the process started before one of the files changed.
loaded() {
    local pid="$1" what="$2" file status
    shift 2
    for file in "$@"; do
        status=0
        started_after "$pid" "$file" || status=$?
        case "$status" in
            0) ;;
            1)
                problem "the $what started before a settings file last changed"
                return 0
                ;;
            *) return 1 ;;
        esac
    done
}

check_bind() {
    local target host port found pid address tree_pids job served=0 foreign=0 open=0
    target="$(ollama_target)" || return 1
    host="${target% *}"
    port="${target#* }"
    found="$(listeners "$port")" || return 1
    if [ -z "$found" ]; then
        problem "nothing listens on Ollama's port"
        return 0
    fi
    job="$(job_pid "$OLLAMA_JOB")" || {
        problem "the Ollama job is not running"
        return 0
    }
    tree_pids="$(tree "$job")"
    while read -r pid address; do
        is_loopback "$address" || open=1
        if [ "$address" = "$host" ]; then
            served=1
            in_list "$pid" "$tree_pids" || foreign=1
        fi
    done <<<"$found"
    if [ "$open" = 1 ]; then
        problem "Ollama's port listens on <other>, not only on loopback"
    fi
    if [ "$served" = 0 ]; then
        problem "Ollama does not listen on the address the sidecar connects to"
    fi
    if [ "$foreign" = 1 ]; then
        problem "a listener on the sidecar's Ollama address does not belong to the Ollama job"
    fi
}

check_owner() {
    local job found pid address tree_pids foreign=0 outside=0
    job="$(job_pid "$NODE_JOB")" || {
        problem "the sidecar job is not running"
        return 0
    }
    found="$(listeners "$SERIATIM_SIDECAR_PORT")" || return 1
    if [ -z "$found" ]; then
        problem "nothing listens on $SERIATIM_SIDECAR_PORT"
        return 0
    fi
    tree_pids="$(tree "$job")"
    while read -r pid address; do
        in_list "$pid" "$tree_pids" || foreign=1
        is_loopback "$address" || outside=1
    done <<<"$found"
    if [ "$foreign" = 1 ]; then
        problem "a listener on $SERIATIM_SIDECAR_PORT does not belong to the sidecar job"
    fi
    if [ "$outside" = 0 ]; then
        problem "$SERIATIM_SIDECAR_PORT listens on loopback only, so no gateway reaches it"
    fi
}

check_single() {
    local count
    [ -n "$PROCESSES" ] || return 1
    count="$(sidecars | grep -c .)"
    if [ "$count" = 0 ]; then
        problem "no sidecar runs"
    elif [ "$count" != 1 ]; then
        problem "more than one sidecar runs"
    fi
}

# Whether a plist's program or arguments name ollama; prints its label if they do.
ollama_label() {
    "$PY" -I -S -c '
import plistlib, sys

with open(sys.argv[1], "rb") as f:
    job = plistlib.load(f)
words = [job.get("Program", "")] + list(job.get("ProgramArguments", []))
if any("ollama" in str(w).lower() for w in words):
    print(job["Label"])
' "$1"
}

# disabled DOMAIN LABEL: launchd reports the job disabled there. A refusal is not disabled.
disabled() {
    local text
    text="$(sys_launchctl print-disabled "$1" 2>/dev/null)" || return 1
    printf '%s\n' "$text" | awk -v label="\"$2\"" '
        $1 == label && ($3 == "true" || $3 == "disabled") { found = 1 }
        END { exit !found }'
}

# The labels of a launchd domain's loaded jobs. Fails with 3 unless the listing holds a whole
# services block of lines it can read; an empty block is a domain with no jobs.
domain_jobs() {
    local text
    text="$(sys_launchctl print "$1" 2>/dev/null)" || return $?
    printf '%s\n' "$text" | awk '
        /^[ \t]*services = [{]/ { inside = 1; next }
        inside && /^[ \t]*[}]/ { whole = 1; exit }
        inside && NF >= 3 {
            sub(/^[ \t]*[^ \t]+[ \t]+[^ \t]+[ \t]+/, "")
            print
            next
        }
        inside && NF { exit }
        END { if (!whole) exit 3 }'
}

# Whether a loaded job's program or arguments name ollama: 0 yes; 1 no, or it is gone (113);
# 2 it can't be read, or it says neither what it runs.
runs_ollama() {
    local text status=0
    text="$(sys_launchctl print "$1" 2>/dev/null)" || status=$?
    [ "$status" != 113 ] || return 1
    [ "$status" = 0 ] || return 2
    printf '%s\n' "$text" | awk '
        /^[ \t]*program( identifier)? = / {
            known = 1
            if (tolower($0) ~ /ollama/) found = 1
        }
        /^[ \t]*arguments = [{]/ { inside = 1; next }
        inside && /^[ \t]*[}]/ { inside = 0; known = 1 }
        inside && tolower($0) ~ /ollama/ { found = 1 }
        END { exit found ? 0 : known && !inside ? 1 : 2 }'
}

# "<user id> <tab> <home>" of every account, wherever its home is, and of each directory in
# Users, which can be an account the database does not list.
user_homes() {
    local accounts home uid
    accounts="$(sys_accounts "$PY")" || return 1
    [ -n "$accounts" ] || return 1
    for home in "$USERS_DIR"/*; do
        [ -d "$home" ] || continue
        uid="$(sys_owner "$home")" || return 1
        accounts="$accounts"$'\n'"$uid"$'\t'"$home"
    done
    # By the whole row: service accounts share a home, and each has its own domains.
    printf '%s\n' "$accounts" | awk '!seen[$0]++'
}

# The number of loaded jobs but ours that run ollama, in the system domain and in the domains
# of each user in HOMES. A user who is logged out has none; their plists are read on disk.
loaded_ollama_jobs() {
    local domains="system" homes="$1" uid domain label labels status count=0
    # Root's jobs are the system domain's. "nobody" has a number past 2^31 and no domain.
    for uid in $(printf '%s\n' "$homes" | awk -F '\t' '$1 > 0 && $1 < 2147483648 && !seen[$1]++ { print $1 }'); do
        domains="$domains gui/$uid user/$uid"
    done
    for domain in $domains; do
        status=0
        labels="$(domain_jobs "$domain")" || status=$?
        if [ "$status" != 0 ]; then
            [ "$domain" != system ] || return 1
            case "$status" in
                112 | 113 | 125) continue ;; # no such domain: the user is logged out
                *) return 1 ;;
            esac
        fi
        while IFS= read -r label; do
            # Only the system domain's job is ours.
            [ -n "$label" ] && [ "$domain/$label" != "system/$OLLAMA_JOB" ] || continue
            status=0
            runs_ollama "$domain/$label" || status=$?
            case "$status" in
                0) disabled "$domain" "$label" || count=$((count + 1)) ;;
                1) ;;
                *) return 1 ;;
            esac
        done <<<"$labels"
    done
    printf '%s\n' "$count"
}

check_autostart() {
    local app plist label home homes uid job tree_pids="" pid ppid command apps=0 jobs=0 running=0
    [ -n "$PROCESSES" ] || return 1
    homes="$(user_homes)" || return 1
    if [ -e "$APPLICATIONS/Ollama.app" ]; then apps=1; fi
    while IFS=$'\t' read -r uid home; do
        app="$home/Applications/Ollama.app"
        if [ -e "$app" ]; then apps=$((apps + 1)); fi
    done <<<"$homes"
    if [ "$apps" != 0 ]; then problem "an Ollama app is installed"; fi

    if job="$(job_pid "$OLLAMA_JOB")"; then tree_pids="$(tree "$job")"; fi
    while read -r pid ppid command; do
        case "$command" in
            *Ollama.app/Contents/MacOS/Ollama*) running=1 ;;
        esac
        case "${command%% *}" in
            ollama | */ollama) in_list "$pid" "$tree_pids" || running=1 ;;
        esac
    done <<<"$PROCESSES"
    if [ "$running" = 1 ]; then problem "an Ollama that is not our job's runs"; fi

    for plist in "$LAUNCH_DAEMONS"/*.plist "$LAUNCH_AGENTS"/*.plist; do
        [ -e "$plist" ] || continue
        [ "$plist" = "$LAUNCH_DAEMONS/$OLLAMA_JOB.plist" ] && continue
        label="$(ollama_label "$plist")" || return 1
        [ -n "$label" ] || continue
        case "$plist" in
            "$LAUNCH_DAEMONS"/*)
                disabled system "$label" || jobs=$((jobs + 1))
                ;;
            *) jobs=$((jobs + 1)) ;;
        esac
    done
    while IFS=$'\t' read -r uid home; do
        for plist in "$home"/Library/LaunchAgents/*.plist; do
            [ -e "$plist" ] || continue
            label="$(ollama_label "$plist")" || return 1
            [ -n "$label" ] || continue
            if ! disabled "gui/$uid" "$label" || ! disabled "user/$uid" "$label"; then
                jobs=$((jobs + 1))
            fi
        done
    done <<<"$homes"
    if [ "$jobs" != 0 ]; then problem "$jobs other job(s) would start Ollama"; fi
    jobs="$(loaded_ollama_jobs "$homes")" || return 1
    if [ "$jobs" != 0 ]; then problem "$jobs other loaded job(s) run Ollama"; fi
}

check_environment() {
    local target port value job
    target="$(ollama_target)" || return 1
    port="${target#* }"
    value="$(plist_env "$LAUNCH_DAEMONS/$OLLAMA_JOB.plist" OLLAMA_HOST)" || return 1
    if ! "$PY" -I -S -c '
import ipaddress, sys, urllib.parse

url = urllib.parse.urlsplit("http://" + sys.argv[1])
sys.exit(0 if ipaddress.ip_address(url.hostname).is_loopback and url.port == int(sys.argv[2]) else 1)
' "$value" "$port" 2>/dev/null; then
        problem "OLLAMA_HOST is not loopback at the sidecar's Ollama port"
    fi
    value="$(plist_env "$LAUNCH_DAEMONS/$OLLAMA_JOB.plist" OLLAMA_NUM_PARALLEL)" || return 1
    if [ "$value" != 1 ]; then problem "OLLAMA_NUM_PARALLEL is not 1"; fi
    job="$(job_pid "$OLLAMA_JOB")" || {
        problem "the Ollama job is not running"
        return 0
    }
    same_environment "$job" "Ollama job" "$LAUNCH_DAEMONS/$OLLAMA_JOB.plist" || return 1
    loaded "$job" "Ollama job" "$LAUNCH_DAEMONS/$OLLAMA_JOB.plist"
}

# One form for a setting from either side.
normal() {
    case "$1:$2" in
        OLLAMA_FLASH_ATTENTION:1) echo true ;;
        OLLAMA_FLASH_ATTENTION:0) echo false ;;
        *) printf '%s\n' "$2" ;;
    esac
}

# The one serving sidecar, which the sidecar job must have started.
sidecar_pid() {
    local job pid
    job="$(job_pid "$NODE_JOB")" || return 1
    pid="$(sidecars)"
    [ "$(printf '%s\n' "$pid" | grep -c .)" = 1 ] || return 1
    in_list "$pid" "$(tree "$job")" || return 1
    printf '%s\n' "$pid"
}

check_copies() {
    local pid job pair name key ours theirs
    pid="$(sidecar_pid)" || return 1
    job="$(job_pid "$OLLAMA_JOB")" || return 1
    loaded "$pid" "sidecar" "$NODE_TOML" "$NODE_PLIST" || return 1
    same_environment "$pid" "sidecar" "$NODE_PLIST" || return 1
    same_environment "$job" "Ollama job" "$LAUNCH_DAEMONS/$OLLAMA_JOB.plist" || return 1
    loaded "$job" "Ollama job" "$LAUNCH_DAEMONS/$OLLAMA_JOB.plist" || return 1
    for pair in OLLAMA_CONTEXT_LENGTH:ollama_context_length \
        OLLAMA_KV_CACHE_TYPE:ollama_kv_cache_type \
        OLLAMA_FLASH_ATTENTION:ollama_flash_attention \
        CUDA_VISIBLE_DEVICES:cuda_visible_devices \
        CUDA_DEVICE_ORDER:cuda_device_order; do
        name="${pair%:*}"
        key="${pair#*:}"
        theirs="$(plist_env "$LAUNCH_DAEMONS/$OLLAMA_JOB.plist" "$name")" || return 1
        ours="$(setting "$key")" || return 1
        if [ "$(normal "$name" "$theirs")" != "$(normal "$name" "$ours")" ]; then
            problem "$name differs between Ollama and the sidecar"
        fi
    done
}

check_order() { NOT_APPLICABLE="macOS has no GPU order to fix"; }

check_service() {
    local name pid
    pid="$(sidecar_pid)" || return 1
    same_environment "$pid" "sidecar" "$NODE_PLIST" || return 1
    loaded "$pid" "sidecar" "$NODE_TOML" "$NODE_PLIST" || return 1
    name="$(setting ollama_service)" || return 1
    if [ "$name" != "$OLLAMA_JOB" ]; then
        problem "SERIATIM_NODE_OLLAMA_SERVICE does not name $OLLAMA_JOB"
    fi
    if ! job_loaded "$OLLAMA_JOB"; then problem "the $OLLAMA_JOB job is not loaded"; fi
}

# reference_listed TOKEN TABLE: whether a row of "pfctl -s References" holds this token. A row
# ends "<token> <n> days <time>"; the process id, its name and the age are not tokens.
# Returns 1 if none does, 2 if the token or a line of the table can't be read.
reference_listed() {
    case "$1" in
        "" | *[!0-9]*) return 1 ;;
    esac
    printf '%s\n' "$2" | awk -v token="$1" '
        /^[ \t]*$/ || /^TOKENS:[ \t]*$/ { next }
        !header && $1 == "PID" && /TOKEN/ { header = 1; next }
        header && NF >= 6 && $1 ~ /^[0-9]+$/ && $(NF - 1) == "days" && $(NF - 3) ~ /^[0-9]+$/ {
            # As text: a token has more digits than a number here keeps.
            if (($(NF - 3) "") == (token "")) found = 1
            next
        }
        { bad = 1 }
        END { exit bad || !header ? 2 : found ? 0 : 1 }'
}

check_firewall() {
    local gateways gateway target reason token references listed pid environment peers
    local -a addresses=()
    gateways="$(seriatim_deploy_config "$PY" "$CONFIG" gateway_addresses 2>/dev/null)" || return 1
    while IFS= read -r gateway; do
        if [ -n "$gateway" ]; then addresses[${#addresses[@]}]="$gateway"; fi
    done <<<"$gateways"
    if [ "${#addresses[@]}" = 0 ]; then
        problem "the deploy config names no gateway"
        return 0
    fi
    target="$(ollama_target)" || return 1
    if ! reason="$(policy_holds "$PY" "${target#* }" "${addresses[@]}")"; then
        problem "$reason"
    fi

    token="$(cat "$PF_TOKEN" 2>/dev/null)"
    references="$(sys_pfctl -s References 2>/dev/null)" || return 1
    listed=0
    reference_listed "$token" "$references" || listed=$?
    case "$listed" in
        0) ;;
        1) problem "our pf reference is not listed" ;;
        *) return 1 ;;
    esac
    if ! job_loaded "$GUARD_JOB"; then problem "the guard is not loaded"; fi

    # The running sidecar's allowed peers, from what it started with.
    peers=0
    "$PY" -I -S -c '
import ipaddress, sys, tomllib

with open(sys.argv[1], "rb") as f:
    listed = tomllib.load(f).get("allowed_peers")
if isinstance(listed, str):
    listed = [x.strip() for x in listed.split(",") if x.strip()]
def address(text):
    parsed = ipaddress.ip_address(text)
    return getattr(parsed, "ipv4_mapped", None) or parsed

want = {address(x) for x in sys.argv[2:]}
sys.exit(0 if listed and {address(x) for x in listed} == want else 3)
' "$NODE_TOML" "${addresses[@]}" 2>/dev/null || peers=$?
    case "$peers" in
        0) ;;
        3) problem "node.toml's allowed_peers is not the gateway addresses" ;;
        *) return 1 ;;
    esac
    environment="$(plist_env "$NODE_PLIST" SERIATIM_NODE_ALLOWED_PEERS)" || return 1
    if [ -n "$environment" ]; then problem "the node plist overrides allowed_peers"; fi
    pid="$(sidecar_pid)" || return 1
    environment="$(process_environment "$pid" | "$PY" -I -S -c '
import os, sys

have = dict(x.split(b"=", 1) for x in sys.stdin.buffer.read().split(b"\0") if b"=" in x)
if not have:
    sys.exit(1)
if b"SERIATIM_NODE_ALLOWED_PEERS" in have:
    print("peers")
if have.get(b"SERIATIM_NODE_CONFIG") != os.fsencode(sys.argv[1]):
    print("config")
' "$NODE_TOML")" || return 1
    case "$environment" in
        *peers*) problem "the running sidecar overrides allowed_peers" ;;
    esac
    case "$environment" in
        *config*) problem "the running sidecar does not read node.toml" ;;
    esac
    loaded "$pid" "sidecar" "$NODE_TOML" "$NODE_PLIST"
}

check_metrics() {
    local directory found="" pid ppid command
    directory="$(setting metrics_textfile_dir)" || return 1
    if [ -z "$directory" ]; then
        NOT_APPLICABLE="no metrics directory is set"
        return 0
    fi
    [ -n "$PROCESSES" ] || return 1
    while read -r pid ppid command; do
        # The executable, not an argument that names it.
        case "${command%% *}" in
            node_exporter | */node_exporter) found=" $command " ;;
        esac
    done <<<"$PROCESSES"
    if [ -z "$found" ]; then
        problem "the exporter is not running"
        return 0
    fi
    # On by default, unless turned off, or all defaults are and it isn't turned back on.
    case "$found" in
        *" --no-collector.textfile "* | *" --collector.textfile=false "*)
            problem "the exporter's textfile collector is off"
            ;;
        *" --collector.textfile "* | *" --collector.textfile=true "*) ;;
        *" --collector.disable-defaults "*)
            problem "the exporter's textfile collector is off"
            ;;
    esac
    case "$found" in
        *" --collector.textfile.directory=$directory "*) ;;
        *" --collector.textfile.directory $directory "*) ;;
        *" --collector.textfile.directory=$directory/ "*) ;;
        *) problem "the exporter does not read the metrics directory" ;;
    esac
}

# The key goes only down a connection whose far end is in the sidecar job's process tree.
check_exposure() {
    local key job client="" peers="" tree_pids pid attempt answer
    key="$(seriatim_deploy_config "$PY" "$CONFIG" admin_key 2>/dev/null)" || return 1
    case "$key" in
        "" | *[![:graph:]]*) return 1 ;;
    esac
    PROBLEMS=""
    check_owner || return 1
    if [ -n "$PROBLEMS" ]; then
        PROBLEMS="$SERIATIM_SIDECAR_PORT is not confirmed as the sidecar's, so it was not asked"
        return 0
    fi
    job="$(job_pid "$NODE_JOB")" || return 1
    sys_connect "$SERIATIM_SIDECAR_PORT" 2>/dev/null || return 1
    for attempt in 1 2 3 4 5; do
        client="$(sys_lsof -nP -a -p "$$" "-iTCP:$SERIATIM_SIDECAR_PORT" -Fn 2>/dev/null |
            sed -n "s/^n127\.0\.0\.1:\([0-9]*\)->127\.0\.0\.1:$SERIATIM_SIDECAR_PORT\$/\1/p" |
            sort -u)"
        peers="$(sys_lsof -nP "-iTCP:$SERIATIM_SIDECAR_PORT" -sTCP:ESTABLISHED -Fpn 2>/dev/null |
            awk -v name="n127.0.0.1:$SERIATIM_SIDECAR_PORT->127.0.0.1:$client" '
                /^p/ { pid = substr($0, 2) }
                $0 == name { print pid }')"
        [ -n "$client" ] && [ -n "$peers" ] && break
        [ "$attempt" = 5 ] || sleep 1
    done
    # Read the process table again: the connection can be a process started since.
    PROCESSES="$(sys_ps -axww -o pid=,ppid=,command=)"
    tree_pids="$(tree "$job")"
    for pid in ${peers:-none}; do
        if [ "$(printf '%s\n' "$client" | grep -c .)" != 1 ] || ! in_list "$pid" "$tree_pids"; then
            exec 3<&- 4>&-
            problem "the connection to $SERIATIM_SIDECAR_PORT is not the sidecar's"
            return 0
        fi
    done
    printf 'GET /seriatim/status HTTP/1.0\r\nHost: 127.0.0.1:%s\r\nAuthorization: Bearer %s\r\nConnection: close\r\n\r\n' \
        "$SERIATIM_SIDECAR_PORT" "$key" >&4
    answer=0
    "$PY" -I -S -c '
import json, signal, sys

signal.alarm(30)
head, _, body = sys.stdin.buffer.read().partition(b"\r\n\r\n")
if head.split(b" ")[1:2] != [b"200"]:
    sys.exit(1)
sys.exit(0 if json.loads(body)["ollama"]["exposure"] == "local_only" else 3)
' <&3 2>/dev/null || answer=$?
    exec 3<&- 4>&-
    case "$answer" in
        0) ;;
        3) problem "the sidecar does not report local_only" ;;
        *) problem "the sidecar did not answer the status request" ;;
    esac
}

# item ID FUNCTION TEXT: run one check and print its line.
item() {
    local id="$1" check="$2" good="$3"
    PROBLEMS=""
    NOT_APPLICABLE=""
    # Not in a subshell: check_exposure looks its own connection up by this shell's id.
    if ! "$check" 2>/dev/null; then
        problem "could not be read"
    fi
    if [ -n "$PROBLEMS" ]; then
        FAILED=$((FAILED + 1))
        printf 'FAIL %s %s\n' "$id" "$PROBLEMS"
    elif [ -n "$NOT_APPLICABLE" ]; then
        printf 'N/A %s %s\n' "$id" "$NOT_APPLICABLE"
    else
        printf 'PASS %s %s\n' "$id" "$good"
    fi
}

main() {
    FAILED=0
    NODE_PYTHON="$(find_python)" || NODE_PYTHON=""
    PY="$(base_python "$NODE_PYTHON" 2>/dev/null)" || PY=false
    SETTINGS="$(show_config 2>/dev/null)" || SETTINGS=""
    PROCESSES="$(sys_ps -axww -o pid=,ppid=,command= 2>/dev/null)" || PROCESSES=""
    item bind check_bind "Ollama's port listens on loopback only"
    item owner check_owner "the sidecar job owns $SERIATIM_SIDECAR_PORT"
    item single check_single "exactly one sidecar runs"
    item autostart check_autostart "nothing else starts Ollama"
    item environment check_environment "the Ollama job's settings are in force"
    item copies check_copies "the sidecar's copies match Ollama's settings"
    item order check_order ""
    item service check_service "the sidecar names the Ollama job"
    item firewall check_firewall "only the gateway reaches $SERIATIM_SIDECAR_PORT"
    item metrics check_metrics "the exporter reads the metrics directory"
    item exposure check_exposure "the sidecar reports local_only"
    seriatim_log INFO "local-only check: $FAILED item(s) failed"
    [ "$FAILED" = 0 ]
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main
fi
