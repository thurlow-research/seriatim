#!/usr/bin/env bats
# deploy/macos/check-local-only.sh, against a stubbed good node. Each test changes one thing.
# bash 3.2 does not fail a test at a false `[[ ]]` unless it is the last command: end each one
# with `|| return 1`.

put() {
    local file="$FIX/$1"
    shift
    printf '%s\n' "$@" >"$file"
}

# plist FILE JSON
plist() {
    mkdir -p "$(dirname "$1")"
    "$python" -c 'import json, plistlib, sys
with open(sys.argv[1], "wb") as f:
    plistlib.dump(json.loads(sys.argv[2]), f)' "$1" "$2"
}

settings() {
    "$python" -c 'import json, sys
s = {"ollama_url": "http://127.0.0.1:11435", "ollama_service": "org.seriatim.ollama",
     "ollama_context_length": 8192, "ollama_kv_cache_type": None,
     "ollama_flash_attention": True, "cuda_visible_devices": None, "cuda_device_order": None,
     "metrics_textfile_dir": sys.argv[2]}
s.update(json.loads(sys.argv[1]))
print(json.dumps(s))' "$1" "$metrics" >"$FIX/settings.json"
}

ollama_plist() {
    plist "$LAUNCH_DAEMONS/org.seriatim.ollama.plist" '{"Label": "org.seriatim.ollama",
        "ProgramArguments": ["/v/python", "/s/logpipe.py", "/o/ollama", "serve"],
        "EnvironmentVariables": {"OLLAMA_HOST": "'"${1:-127.0.0.1:11435}"'",
        "OLLAMA_NUM_PARALLEL": "'"${2:-1}"'", "OLLAMA_CONTEXT_LENGTH": "8192",
        "OLLAMA_FLASH_ATTENTION": "1"}}'
}

node_plist() {
    plist "$NODE_PLIST" '{"Label": "org.seriatim.node",
        "ProgramArguments": ["'"$FIX"'/venv/bin/python", "/s/logpipe.py", "/l", "'"$FIX"'/venv/bin/python", "-m", "seriatim_node"],
        "EnvironmentVariables": {"SERIATIM_NODE_CONFIG": "'"$NODE_TOML"'"'"${1:+, $1}"'}}'
}

pf_anchor() { put "pf/rules.com.apple_000.seriatim" "$@"; }

response() {
    printf 'HTTP/1.1 200 OK\r\n\r\n{"ollama": {"exposure": "%s"}}' "$1" >"$FIX/response"
}

setup() {
    FIX="$BATS_TEST_TMPDIR/node"
    mkdir -p "$FIX/pf" "$FIX/jobs" "$FIX/disabled"
    # macOS's temporary directory is reached through a link, which no program's path may hold.
    FIX="$(cd "$FIX" && pwd -P)"
    # Looked up once: sourcing the script narrows PATH, where macOS's own python3 has no
    # tomllib, and `again` runs setup a second time.
    python="${python:-$(command -v python3)}"
    metrics="$FIX/metrics dir"
    source "$BATS_TEST_DIRNAME/../../../deploy/macos/check-local-only.sh"
    CONFIG="$FIX/seriatim-deploy.json"
    NODE_TOML="$FIX/node.toml"
    PF_TOKEN="$FIX/pf.token"
    NODE_PLIST="$FIX/launchd/org.seriatim.node.plist"
    LAUNCH_DAEMONS="$FIX/LaunchDaemons"
    LAUNCH_AGENTS="$FIX/LaunchAgents"
    APPLICATIONS="$FIX/Applications"
    USERS_DIR="$FIX/Users"
    PROGRAMS="$FIX"
    printf '0\t%s\n' "$FIX/root" >"$FIX/accounts"

    # As installed: the venv's launcher is a link to the pinned Python, which has its library.
    mkdir -p "$FIX/venv/bin" "$FIX/python/3/bin" "$FIX/python/3/lib/python3.12/lib-dynload"
    : >"$FIX/python/3/lib/python3.12/os.py"
    printf '#!/bin/sh\nif [ "$3" = seriatim_node ]; then exec cat "%s"; fi\nexec "%s" "$@"\n' \
        "$FIX/settings.json" "$python" >"$FIX/python/3/bin/python3.12"
    chmod +x "$FIX/python/3/bin/python3.12"
    ln -s "$FIX/python/3/bin/python3.12" "$FIX/venv/bin/python"
    NODE_ACCOUNT="node-account"
    sys_as_account() {
        echo "$1 $2" >>"$FIX/as_account"
        shift
        "$@"
    }
    settings '{}'
    ollama_plist
    node_plist
    put seriatim-deploy.json '{"gateway_addresses": ["192.0.2.1", "::ffff:192.0.2.2"], "admin_key": "sk-secret"}'
    put node.toml 'allowed_peers = ["192.0.2.1", "::ffff:192.0.2.2"]'
    put pf.token 4242

    put jobs/org.seriatim.ollama 100
    put jobs/org.seriatim.node 200
    put jobs/org.seriatim.guard 400
    put disabled/system '"org.other" => disabled'
    put ps \
        "100 1 /v/python /s/logpipe.py /o/ollama serve" \
        "101 100 /o/ollama serve" \
        "200 1 /v/python /s/logpipe.py /l /v/python -m seriatim_node" \
        "201 200 /v/python -m seriatim_node" \
        "300 1 /opt/node_exporter --collector.textfile.directory=$metrics"
    put lstart "Fri Jan  1 00:00:00 2100"
    put env "SERIATIM_NODE_CONFIG=$NODE_TOML" "HOME=/x"
    ollama_env=(OLLAMA_HOST=127.0.0.1:11435 OLLAMA_NUM_PARALLEL=1 OLLAMA_CONTEXT_LENGTH=8192
        OLLAMA_FLASH_ATTENTION=1)
    put env.100 "${ollama_env[@]}"
    put listen.11434 p201 f3 "n*:11434"
    put listen.11435 p101 f3 "n127.0.0.1:11435"
    put client p999 f3 "n127.0.0.1:50000->127.0.0.1:11434" \
        f4 "n127.0.0.1:50000->127.0.0.1:11434"
    put established p201 f5 "n127.0.0.1:11434->127.0.0.1:50000"
    response local_only

    put pf/info "Status: Enabled for 0 days 00:01:00"
    put pf/interfaces "en0" "lo0 (skip)"
    put pf/main 'scrub-anchor "com.apple/*" all fragment reassemble' 'anchor "com.apple/*" all'
    put pf/nat 'nat-anchor "com.apple/*" all' 'rdr-anchor "com.apple/*" all'
    put pf/anchors "  com.apple" "  com.apple/000.seriatim" "  com.apple/200.AirDrop"
    seriatim_pf_rules "$python" 11435 192.0.2.1 ::ffff:192.0.2.2 >"$FIX/pf/rules.com.apple_000.seriatim"
    put pf/references "TOKENS:" "PID      Process Name      TOKEN      TIMESTAMP" \
        "77       pfctl             4242       0 days 00:01:02"

    sys_plist_buddy() {
        "$python" -c 'import plistlib, sys
print(plistlib.load(open(sys.argv[1], "rb"))["ProgramArguments"][int(sys.argv[2])])' \
            "$3" "${2##*:}"
    }
    sys_launchctl() {
        # rc.<target> makes a print fail; print.<domain>_<label> is one domain's job.
        if [ "$1" = print ]; then
            [ ! -f "$FIX/rc.${2//\//_}" ] || return "$(cat "$FIX/rc.${2//\//_}")"
            [ ! -f "$FIX/print.${2//\//_}" ] || {
                cat "$FIX/print.${2//\//_}"
                return 0
            }
        fi
        case "$1" in
            print)
                local name="${2##*/}"
                case "$2" in
                    system | gui/[0-9]* | user/[0-9]*)
                        if [ "$2" = system ] || [ "$2" = "${2%/*}/501" ]; then
                            printf '\tservices = {\n'
                            cat "$FIX/services.${2//\//_}" 2>/dev/null
                            printf '\t}\n'
                            return 0
                        fi
                        ;;
                esac
                if [ -f "$FIX/jobs/$name" ]; then
                    printf '\tpid = %s\n' "$(cat "$FIX/jobs/$name")"
                else
                    cat "$FIX/print.$name" 2>/dev/null || return 113
                fi
                ;;
            print-disabled) cat "$FIX/disabled/${2//\//_}" 2>/dev/null ;;
            *) return 1 ;;
        esac
    }
    sys_lsof() {
        case "$*" in
            *-sTCP:LISTEN*)
                cat "$FIX/listen.${2##*:}" 2>/dev/null || return 1
                [ ! -f "$FIX/lsof.rc" ] || return "$(cat "$FIX/lsof.rc")"
                ;;
            *-sTCP:ESTABLISHED*) cat "$FIX/established" ;;
            *) cat "$FIX/client" ;;
        esac
    }
    sys_pfctl() {
        local anchor=""
        if [ "$1" = -a ]; then
            anchor="${2//\//_}"
            shift 2
        fi
        case "$*" in
            "-n -v -f -") cat ;;
            "-s info") cat "$FIX/pf/info" ;;
            "-s Interfaces -vv") cat "$FIX/pf/interfaces" ;;
            "-v -s Anchors") cat "$FIX/pf/anchors" ;;
            "-s References") cat "$FIX/pf/references" ;;
            "-s rules") cat "$FIX/pf/${anchor:+rules.}${anchor:-main}" 2>/dev/null || true ;;
            "-s nat") cat "$FIX/pf/nat${anchor:+.}$anchor" 2>/dev/null || true ;;
            *) return 1 ;;
        esac
    }
    sys_ps() {
        case "$*" in
            -axww*) cat "$FIX/ps" ;;
            *lstart=*) [ "$TZ" = UTC0 ] && cat "$FIX/lstart" ;;
            *) return 1 ;;
        esac
    }
    # The kernel's record: a count, the executable, padding, two arguments, the environment.
    sys_procargs() {
        local file="$FIX/env.$2"
        [ -f "$file" ] || file="$FIX/env"
        "$python" -c 'import struct, sys
entries = b"".join(e + b"\0" for e in open(sys.argv[1], "rb").read().splitlines())
head = struct.pack("i", 2) + b"/v/python\0\0\0\0/v/python\0A=argument\0"
sys.stdout.buffer.write(head + entries + b"\0ptr_munge=\0")' "$file"
    }
    sys_accounts() { cat "$FIX/accounts"; }
    sys_stat() { echo "0 755"; }
    sys_acl() { echo "-rwxr-xr-x  1 root  wheel  1 Jan  1 00:00 x"; }
    sys_connect() {
        exec 3<"$FIX/response"
        exec 4>"$FIX/request"
    }
    sys_owner() { echo 501; }
    # The test's files are not root's, and GNU ls has no -e.
    real_unsafe_entries="$(declare -f sys_unsafe_entries)"
    sys_unsafe_entries() { :; }
    sys_acl_tree() { :; }
}

# fails ID...: the check fails, and those items are the ones that fail.
fails() {
    local id got
    run main
    [ "$status" -eq 1 ] || return 1
    got="$(printf '%s\n' "$output" | awk '$1 == "FAIL" { print $2 }' | tr '\n' ' ')"
    [ "$got" = "$* " ] || {
        printf '%s\n' "$output"
        return 1
    }
}

passes() {
    run main
    [ "$status" -eq 0 ] || {
        printf '%s\n' "$output"
        return 1
    }
}

# again COMMAND...: run it on a fresh good node.
again() {
    rm -rf "$FIX"
    setup
}

@test "[MC1] every item passes on a stubbed good node, with order N/A" {
    passes
    [ "$(printf '%s\n' "$output" | grep -c '^PASS ')" -eq 10 ] || return 1
    [[ "$output" == *"N/A order "* ]] || return 1
    [[ "$output" == *"0 item(s) failed"* ]] || return 1
    grep -q 'Authorization: Bearer sk-secret' "$FIX/request"
}

@test "[MC2] a non-loopback, missing or foreign Ollama listener fails bind" {
    put listen.11435 p101 f3 "n*:11435"
    fails bind
    again
    rm "$FIX/listen.11435"
    fails bind
    again
    put listen.11435 p900 f3 "n127.0.0.1:11435"
    fails bind
}

@test "[MC2] a missing, loopback-only or foreign sidecar listener fails owner" {
    put listen.11434 p900 f3 "n*:11434"
    fails owner exposure
    again
    put listen.11434 p201 f3 "n127.0.0.1:11434"
    fails owner exposure
    again
    rm "$FIX/listen.11434"
    fails owner exposure
}

@test "[MC2] a second sidecar fails single" {
    echo "900 1 /v/python -m seriatim_node" >>"$FIX/ps"
    fails single copies service firewall
}

@test "[MC3] an app in either Applications fails autostart" {
    mkdir -p "$APPLICATIONS/Ollama.app"
    fails autostart
    again
    mkdir -p "$USERS_DIR/a/Applications/Ollama.app"
    fails autostart
}

@test "[MC3] a running app, or another running Ollama, fails autostart" {
    echo "900 1 /Applications/Ollama.app/Contents/MacOS/Ollama" >>"$FIX/ps"
    fails autostart
    again
    echo "900 1 /usr/local/bin/ollama serve" >>"$FIX/ps"
    fails autostart
}

@test "[MC3] another job that runs ollama fails unless it is disabled" {
    local job='{"Label": "homebrew.ollama", "ProgramArguments": ["/opt/bin/ollama", "serve"]}'
    plist "$LAUNCH_DAEMONS/brew.plist" "$job"
    fails autostart
    put disabled/system '"homebrew.ollama" => disabled'
    passes
    plist "$LAUNCH_AGENTS/brew.plist" "$job"
    fails autostart
}

@test "[MC3] an enabled plist of a logged-out user fails autostart" {
    local job='{"Label": "user.ollama", "Program": "/opt/bin/ollama"}'
    plist "$USERS_DIR/a/Library/LaunchAgents/o.plist" "$job"
    fails autostart
    put disabled/gui_501 '"user.ollama" => true'
    put disabled/user_501 '"user.ollama" => true'
    passes
}

@test "[MC3] a loaded job that runs ollama, with no plist on disk, fails autostart" {
    put services.system "       0      0 local.hidden"
    put print.local.hidden "	program = /opt/bin/ollama"
    fails autostart
    put disabled/system '"local.hidden" => disabled'
    passes
    again
    mkdir -p "$USERS_DIR/a"
    put services.gui_501 "     812      - application.helper"
    put print.application.helper "	arguments = {" "		/x/Ollama" "	}"
    fails autostart
}

@test "[MC3] our label outside the system domain is another job" {
    mkdir -p "$USERS_DIR/a"
    put services.gui_501 "     812      - org.seriatim.ollama"
    put print.gui_501_org.seriatim.ollama "	program = /opt/bin/ollama"
    fails autostart
}

@test "[MC4] a job that runs other values than its plist's fails" {
    put env.100 OLLAMA_HOST=127.0.0.1:11435 OLLAMA_NUM_PARALLEL=4
    fails environment copies
    again
    node_plist '"SERIATIM_NODE_OLLAMA_URL": "http://127.0.0.1:11435"'
    fails copies service
}

@test "[MC4] a setting launchd still supplies after it left the plist fails" {
    put env "SERIATIM_NODE_CONFIG=$NODE_TOML" SERIATIM_NODE_OLLAMA_SERVICE=x
    fails copies service
    again
    put env.100 "${ollama_env[@]}" OLLAMA_MODELS=/x
    fails environment copies
}

@test "[MC4] a wrong or missing environment value, and a stale job, fail" {
    ollama_plist 0.0.0.0:11435
    fails environment copies
    again
    ollama_plist 127.0.0.1:11435 2
    fails environment copies
    again
    put lstart "Thu Jan  1 00:00:00 1998"
    fails environment copies service firewall
}

@test "[MC4] a copy that differs, or a wrong service name, fails" {
    settings '{"ollama_context_length": 4096}'
    fails copies
    again
    settings '{"ollama_kv_cache_type": "q8_0"}'
    fails copies
    again
    settings '{"ollama_service": "other"}'
    fails service
}

@test "[MC5] pf off, a skipped interface, and no or a qualified com.apple line fail" {
    put pf/info "Status: Disabled"
    fails firewall
    again
    put pf/interfaces "en0 (skip)" "lo0 (skip)"
    fails firewall
    local line
    for line in 'anchor "other" all' 'anchor "com.apple/*" in all' 'anchor "com.apple/*" inet all' \
        'anchor "com.apple/*" proto tcp from 192.0.2.9 to any'; do
        again
        put pf/main "$line"
        fails firewall
    done
}

@test "[MC5] a missing, extra, reordered or altered rule in our anchor fails" {
    local change
    for change in '1d' '$a\
pass in quick all' '1{h;d;}
2{G;}' 's/11435/11436/'; do
        again
        sed "$change" "$FIX/pf/rules.com.apple_000.seriatim" >"$FIX/changed"
        cp "$FIX/changed" "$FIX/pf/rules.com.apple_000.seriatim"
        fails firewall
    done
}

@test "[MC5] an earlier quick pass or block, or an unparsed line, fails" {
    local line
    for line in 'pass in quick all' 'pass quick proto tcp from any to any port = 11435' \
        'pass in quick proto tcp from any to any port 11000:12000' \
        'block drop in quick proto tcp from any to any port = 11434' 'antispoof for en0' \
        'pass in quick from any to any label "allow proto udp"'; do
        again
        put pf/main "$line" 'anchor "com.apple/*" all'
        fails firewall
        again
        put pf/anchors "  com.apple/000.a" "  com.apple/000.seriatim"
        put pf/rules.com.apple_000.a "$line"
        fails firewall
    done
}

@test "[MC5] rules that cannot match, and later anchors, pass" {
    put pf/main 'pass out quick all' 'pass in quick proto udp from any to any port = 11434' \
        'pass in quick proto tcp from any to any port = 22' 'pass in all' 'anchor "com.apple/*" all'
    put pf/rules.com.apple_200.AirDrop 'pass in quick all'
    passes
}

@test "[MC5] a pass in a quick anchor, and an rdr pass to either port, fail" {
    put pf/main 'anchor "x" quick all' 'anchor "com.apple/*" all'
    put pf/anchors "  x" "  com.apple/000.seriatim"
    put pf/rules.x 'pass in all'
    fails firewall
    again
    put pf/main 'anchor "gone" quick all' 'anchor "com.apple/*" all'
    fails firewall
    again
    put pf/main 'anchor "x" all' 'anchor "com.apple/*" all'
    put pf/anchors "  x" "  y" "  com.apple/000.seriatim"
    put pf/rules.x 'anchor "../y" quick all'
    put pf/rules.y 'pass in all'
    fails firewall
    local line
    for line in 'rdr pass inet proto tcp from any to any port = 11434 -> 127.0.0.1 port 1' \
        'rdr pass inet proto tcp from any to any port = 80 -> 127.0.0.1 port 11435'; do
        again
        put pf/nat "$line"
        fails firewall
        again
        put pf/nat.com.apple_200.AirDrop "$line"
        fails firewall
    done
}

@test "[MC5] a missing reference and an unloaded guard fail" {
    put pf.token 5555
    fails firewall
    again
    rm "$FIX/jobs/org.seriatim.guard"
    fails firewall
}

@test "[MC5] a wrong allowed_peers, or an override in the plist or the process, fails" {
    put node.toml 'allowed_peers = ["192.0.2.1"]'
    fails firewall
    again
    node_plist '"SERIATIM_NODE_ALLOWED_PEERS": "192.0.2.9"'
    fails copies service firewall
    again
    put env "SERIATIM_NODE_CONFIG=$NODE_TOML" SERIATIM_NODE_ALLOWED_PEERS=x
    fails copies service firewall
    again
    put env "SERIATIM_NODE_CONFIG=/elsewhere"
    fails copies service firewall
}

@test "[MC5] a mapped gateway gets an IPv4 rule" {
    run seriatim_pf_rules "$python" 11435 ::ffff:192.0.2.2
    [ "$status" -eq 0 ] || return 1
    [[ "$output" == *"from 192.0.2.2 to any port 11434"* ]] || return 1
    [[ "$output" != *ffff:* ]] || return 1
}

@test "[MC5] a log option's \"to\" is not the destination, and a binat pass fails" {
    put pf/main 'pass in log (to pflog1) quick proto tcp from any port = 5000 to any port = 11434' \
        'anchor "com.apple/*" all'
    fails firewall
    again
    put pf/main 'pass in quick proto tcp from any to any port = 22 to any' 'anchor "com.apple/*" all'
    fails firewall
    again
    put pf/nat 'binat pass on en0 inet from 192.0.2.9 to any -> 192.0.2.8'
    fails firewall
    again
    put pf/nat.com.apple_200.AirDrop 'binat pass on en0 proto tcp from 192.0.2.9 to any -> 192.0.2.8'
    fails firewall
    again
    put pf/nat 'binat pass on en0 proto udp from 192.0.2.9 to any -> 192.0.2.8' \
        'binat on en0 inet from 192.0.2.9 to any -> 192.0.2.8'
    passes
}

@test "[MC5] a process older than node.toml, or a replaced node.toml with an old time, fails" {
    # The start time is later than the modification time but not than the change time.
    put lstart "Thu Jan  1 00:00:00 2026"
    touch -t 200001010000 "$NODE_TOML" "$NODE_PLIST" "$LAUNCH_DAEMONS/org.seriatim.ollama.plist"
    fails environment copies service firewall
}

@test "[MC6] a wrong metrics directory fails, and an unset one is N/A" {
    settings '{"metrics_textfile_dir": "/elsewhere"}'
    fails metrics
    again
    settings '{"metrics_textfile_dir": null}'
    passes
    [[ "$output" == *"N/A metrics "* ]] || return 1
}

@test "[MC6] a collector that isn't running, or only an argument naming the exporter, fails" {
    local exporter="300 1 /opt/node_exporter --collector.textfile.directory=$metrics"
    put ps "$(grep -v '^300 ' "$FIX/ps")" "$exporter --collector.disable-defaults"
    fails metrics
    again
    put ps "$(grep -v '^300 ' "$FIX/ps")" "$exporter --collector.disable-defaults --collector.textfile"
    passes
    again
    put ps "$(grep -v '^300 ' "$FIX/ps")" \
        "300 1 /bin/tail /opt/node_exporter --collector.textfile.directory=$metrics"
    fails metrics
}

@test "[MC7] a launchd job or domain that can't be read fails autostart; a gone one doesn't" {
    put services.system "       0      0 local.broken"
    put rc.system_local.broken 1
    fails autostart
    put rc.system_local.broken 113
    passes
    again
    mkdir -p "$USERS_DIR/a"
    put rc.gui_501 1
    fails autostart
    put rc.gui_501 125
    passes
}

@test "[MC6] anything but local_only, no answer, and a foreign far end fail exposure" {
    response exposed
    fails exposure
    again
    : >"$FIX/response"
    fails exposure
    again
    put established p900 f5 "n127.0.0.1:11434->127.0.0.1:50000"
    fails exposure
    [ ! -s "$FIX/request" ]
}

@test "[MC7] an item that cannot be read fails, the rest run, and no address is printed" {
    rm "$FIX/seriatim-deploy.json"
    fails firewall exposure
    [[ "$output" == *"FAIL firewall could not be read"* ]] || return 1
    [[ "$output" == *"PASS metrics"* ]] || return 1
    again
    put listen.11435 p101 f3 "n192.0.2.7:11435"
    put pf/main 'pass in quick proto tcp from 192.0.2.9 to any port = 11434' 'anchor "com.apple/*" all'
    fails bind firewall
    [[ "$output" != *192.0.2.* ]] || return 1
    [[ "$output" != *ffff:* ]] || return 1
    [[ "$output" != *sk-secret* ]] || return 1
}

@test "[MC7] a listing with no whole services block, or a job that says nothing it runs, fails autostart" {
    local listing
    for listing in 'unrecognized' '	services = {' "$(printf '\tservices = {\n\todd\n\t}')"; do
        again
        put print.system "$listing"
        fails autostart
    done
    again
    put services.system "       0      0 local.odd"
    put print.local.odd "	state = running"
    fails autostart
}

@test "[MC4] a value that only begins like the plist's, up to a space, fails" {
    put env.100 "${ollama_env[@]:0:2}" "OLLAMA_CONTEXT_LENGTH=8192 more" OLLAMA_FLASH_ATTENTION=1
    fails environment copies
}

@test "[MC3] a home outside Users is scanned, and an unread account database fails autostart" {
    printf '501\t%s\n' "$FIX/elsewhere home" >>"$FIX/accounts"
    plist "$FIX/elsewhere home/Library/LaunchAgents/o.plist" \
        '{"Label": "user.ollama", "Program": "/opt/bin/ollama"}'
    fails autostart
    again
    mkdir -p "$FIX/elsewhere/Applications/Ollama.app"
    printf '501\t%s\n' "$FIX/elsewhere" >>"$FIX/accounts"
    fails autostart
    again
    sys_accounts() { return 1; }
    fails autostart
}

@test "[MC7] only a program root alone can write is run" {
    trusted_program "$FIX/venv/bin/python"
    ln -s "$FIX/venv/bin/python" "$FIX/inside"
    trusted_program "$FIX/inside"
    ln -s /bin/sh "$FIX/outside"
    run trusted_program "$FIX/outside"
    [ "$status" -eq 1 ] || return 1
    ln -s "$FIX" "$FIX/linked"
    run trusted_program "$FIX/linked/venv/bin/python"
    [ "$status" -eq 1 ] || return 1
    local info
    for info in "501 755" "0 775" "0 757"; do
        sys_stat() { echo "$info"; }
        run trusted_program "$FIX/venv/bin/python"
        [ "$status" -eq 1 ] || return 1
    done
    sys_stat() { echo "0 755"; }
    sys_acl() { printf '%s\n' '-rwxr-xr-x+ 1 root wheel 1 x' ' 0: user:dev allow write'; }
    run trusted_program "$FIX/venv/bin/python"
    [ "$status" -eq 1 ] || return 1
}

@test "[MC7] a runtime root alone can't write, or that leads elsewhere, is not trusted" {
    : >"$FIX/python/3/bin/python3"
    ln -s ../../python/3/bin/python3 "$FIX/venv/bin/python3"
    trusted_runtime
    local target
    for target in /bin/sh ../../../elsewhere "$FIX/venv/../launchd"; do
        ln -s "$target" "$FIX/venv/bin/other"
        run trusted_runtime
        [ "$status" -eq 1 ] || return 1
        rm "$FIX/venv/bin/other"
    done
    sys_acl_tree() { echo ' 0: user:dev allow write'; }
    run trusted_runtime
    [ "$status" -eq 1 ] || return 1
    sys_acl_tree() { return 1; }
    run trusted_runtime
    [ "$status" -eq 1 ] || return 1
    sys_acl_tree() { :; }
    # The top directory's own entry, which the recursive listing does not show.
    sys_acl() { [ "$1" != "$FIX/python" ] || echo ' 0: user:dev allow delete_child'; }
    run trusted_runtime
    [ "$status" -eq 1 ] || return 1
    sys_acl() { :; }
    # The real search: these files are the test user's, not root's.
    eval "$real_unsafe_entries"
    run trusted_runtime
    [ "$status" -eq 1 ] || return 1
}

@test "[MC7] a protected launcher with an untrusted runtime is never run" {
    printf '#!/bin/sh\n: >"%s"\n' "$FIX/ran" >"$FIX/venv/bin/python"
    sys_unsafe_entries() { echo "$1/lib/site-packages/x.pth"; }
    run main
    [ "$status" -eq 1 ] || return 1
    [[ "$output" == *"FAIL firewall could not be read"* ]] || return 1
    [ ! -e "$FIX/ran" ] && [ ! -e "$FIX/request" ]
}

@test "[MC7] a node plist a user can write gives root no program to run" {
    find_python
    sys_stat() {
        if [ "$1" = "$NODE_PLIST" ]; then echo "501 644"; else echo "0 755"; fi
    }
    run find_python
    [ "$status" -eq 1 ] || return 1
}

@test "[MC7] root runs the pinned Python, and the venv's packages load as the node account" {
    passes
    [ "$(cat "$FIX/as_account")" = "node-account $FIX/python/3/bin/python3.12" ] || return 1
    [ "$(base_python "$FIX/venv/bin/python")" = "$FIX/python/3/bin/python3.12" ]
}

@test "[MC7] no variable that moves Python's own path reaches the Python that root runs" {
    export __PYVENV_LAUNCHER__=/x PYTHONEXECUTABLE=/x
    source "$BATS_TEST_DIRNAME/../../../deploy/macos/check-local-only.sh"
    [ -z "${__PYVENV_LAUNCHER__:-}${PYTHONEXECUTABLE:-}" ]
}

@test "[MC7] a Python that could load its library from elsewhere is never run" {
    local extra
    for extra in bin/python3.12._pth lib/libpython3.12._pth pyvenv.cfg bin/pyvenv.cfg \
        bin/pybuilddir.txt; do
        again
        printf '#!/bin/sh\n: >"%s"\n' "$FIX/ran" >"$FIX/python/3/bin/python3.12"
        : >"$FIX/python/3/$extra"
        run main
        [ "$status" -eq 1 ] && [ ! -e "$FIX/ran" ] && [ ! -e "$FIX/as_account" ] || return 1
    done
    # With its library gone, CPython would look where it was built.
    again
    rm "$FIX/python/3/lib/python3.12/os.py"
    run base_python "$FIX/venv/bin/python"
    [ "$status" -eq 1 ] || return 1
    again
    rmdir "$FIX/python/3/lib/python3.12/lib-dynload"
    run base_python "$FIX/venv/bin/python"
    [ "$status" -eq 1 ] || return 1
    # A launcher that is a copy, not a link to the pinned Python.
    again
    rm "$FIX/venv/bin/python"
    cp "$FIX/python/3/bin/python3.12" "$FIX/venv/bin/python"
    run base_python "$FIX/venv/bin/python"
    [ "$status" -eq 1 ] || return 1
}

@test "[MC7] a zipped library CPython would take first means the Python is never run" {
    local zip
    # Beside the program, in the installation and above it, with os.py still in its place.
    for zip in python/3/bin/lib python/3/lib python/lib lib; do
        again
        base_python "$FIX/venv/bin/python" >/dev/null || return 1
        mkdir -p "$FIX/$zip"
        : >"$FIX/$zip/python312.zip"
        printf '#!/bin/sh\n: >"%s"\n' "$FIX/ran" >"$FIX/python/3/bin/python3.12"
        run main
        [ "$status" -eq 1 ] && [ ! -e "$FIX/ran" ] && [ ! -e "$FIX/as_account" ] || return 1
    done
    # None yet, in a directory above that someone else could put one in.
    again
    mkdir "$FIX/lib"
    base_python "$FIX/venv/bin/python" >/dev/null || return 1
    sys_stat() {
        if [ "$1" = "$FIX/lib" ]; then echo "501 755"; else echo "0 755"; fi
    }
    run base_python "$FIX/venv/bin/python"
    [ "$status" -eq 1 ] || return 1
}

@test "[MC7] a node plist reached through a linked directory gives root no program to run" {
    mv "$FIX/launchd" "$FIX/elsewhere"
    ln -s elsewhere "$FIX/launchd"
    run find_python
    [ "$status" -eq 1 ] || return 1
    run main
    [ "$status" -eq 1 ] || return 1
    [[ "$output" == *"FAIL firewall could not be read"* ]] || return 1
    [ ! -e "$FIX/as_account" ] && [ ! -e "$FIX/request" ]
}

@test "[MC7] a node plist naming a program outside the installed ones is not run" {
    PROGRAMS="$FIX/installed"
    run main
    [ "$status" -eq 1 ] || return 1
    [[ "$output" == *"FAIL firewall could not be read"* ]] || return 1
    [ ! -e "$FIX/request" ]
}

@test "[MC5] a number that is not a token, and an unreadable reference row, fail" {
    put pf/references "TOKENS:" "PID      Process Name      TOKEN      TIMESTAMP" \
        "4242     pfctl             99         0 days 00:01:02"
    fails firewall
    again
    echo "something else 4242" >>"$FIX/pf/references"
    fails firewall
}

@test "[MC4] the start time is read as UTC, whatever the local zone is" {
    local hour_ago
    hour_ago="$("$python" -c 'import time
print(time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(time.time() - 3600)))')"
    put lstart "$hour_ago"
    export TZ=Etc/GMT+12
    fails environment copies service firewall
}

@test "[MC7] a listener list that lsof could not finish fails" {
    put lsof.rc 1
    fails bind owner exposure
}

@test "[MC4] on macOS the kernel's record keeps a value with spaces whole" {
    [ "$(uname)" = Darwin ] || skip "needs the macOS sysctl"
    source "$BATS_TEST_DIRNAME/../../../deploy/macos/lib.sh"
    PY="$python"
    env -i "OLLAMA_MODELS=/a b" "$python" -c 'import time; time.sleep(20)' 3>&- &
    local pid=$!
    sleep 2
    process_environment "$pid" | tr '\0' '\n' >"$FIX/read"
    kill "$pid"
    grep -qx 'OLLAMA_MODELS=/a b' "$FIX/read"
}

@test "[MC3] each account of a shared home has its own domains" {
    printf '88\t%s\n501\t%s\n' "$FIX/shared" "$FIX/shared" >>"$FIX/accounts"
    put services.gui_501 "     812      - local.hidden"
    put print.local.hidden "	program = /opt/bin/ollama"
    fails autostart
    again
    printf '88\t%s\n501\t%s\n' "$FIX/shared" "$FIX/shared" >>"$FIX/accounts"
    plist "$FIX/shared/Library/LaunchAgents/o.plist" \
        '{"Label": "user.ollama", "Program": "/opt/bin/ollama"}'
    put disabled/gui_88 '"user.ollama" => true'
    put disabled/user_88 '"user.ollama" => true'
    fails autostart
}
