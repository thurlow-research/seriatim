#!/usr/bin/env bats
# deploy/macos/guard.sh (TD-slice-6 §4.2). A test that proves a TD ID starts its name with it
# in brackets. bash 3.2 does not fail a test at a false `[[ ]]` unless it is the last command:
# end each one with `|| return 1`.

put() {
    local file="$FIX/$1"
    shift
    printf '%s\n' "$@" >"$file"
}

# journal STATUS [COMPLETED]: the one journal of the node.
journal() {
    put journal/1.json "{\"status\": \"$1\", \"completed\": \"${2:-}\", \"entries\": []}"
}

now() { date -u +%Y-%m-%dT%H:%M:%SZ; }

rules() { cat "$FIX/pf/rules.com.apple_000.seriatim" 2>/dev/null; }

setup() {
    FIX="$BATS_TEST_TMPDIR/node"
    mkdir -p "$FIX/pf" "$FIX/jobs" "$FIX/journal" "$FIX/LaunchDaemons"
    # Looked up once: sourcing the script narrows PATH.
    python="${python:-$(command -v python3)}"
    # Under its own name: guard() has a local "python", which a stub would read instead.
    test_python="$python"
    source "$BATS_TEST_DIRNAME/../../../deploy/macos/guard.sh"
    CONFIG="$FIX/seriatim-deploy.json"
    PF_TOKEN="$FIX/pf.token"
    NODE_PLIST="$FIX/org.seriatim.node.plist"
    LAUNCH_DAEMONS="$FIX/LaunchDaemons"
    SERIATIM_JOURNAL_DIR="$FIX/journal"
    SUMMARY="$FIX/last-maintenance.json"
    KICKED="$FIX/maintenance.kicked"
    STOP_WAIT=1

    put seriatim-deploy.json '{"gateway_addresses": ["192.0.2.1"]}'
    "$python" -c 'import plistlib, sys
with open(sys.argv[1], "wb") as f:
    plistlib.dump({"EnvironmentVariables": {"OLLAMA_HOST": "127.0.0.1:11435"}}, f)' \
        "$LAUNCH_DAEMONS/org.seriatim.ollama.plist"
    journal complete "$(now)"
    put pf/info "Status: Enabled for 0 days 00:01:00"
    put pf/interfaces "en0" "lo0 (skip)"
    put pf/main 'anchor "com.apple/*" all'
    put pf/nat 'rdr-anchor "com.apple/*" all'
    put pf/anchors "  com.apple" "  com.apple/000.seriatim"
    put ps "1 0 /sbin/launchd"
    : >"$FIX/calls"
    references 4242
    put pf.token 4242
    : >"$NODE_PLIST"

    # The installed Python, and what root owns: neither exists here.
    find_python() { echo /v/python; }
    base_python() { echo "$test_python"; }
    seriatim_journal_trusted() { [ -e "$1" ]; }
    : >"$FIX/untrusted"
    root_only_chain() { ! grep -qxF -- "$1" "$FIX/untrusted"; }
    sys_plist_buddy() { return 1; }
    # The environment a running process has, one entry a line in the fixture.
    process_environment() { [ ! -f "$FIX/env.$1" ] || tr '\n' '\0' <"$FIX/env.$1"; }
    # A signal ends its process, unless the fixture says the process ignores it. As the kernel
    # has it, an account reaches only its own processes: owner.PID marks another account's.
    sys_as_account() {
        [ "$1 $2" = "_seriatim-node /bin/kill" ] || return 1
        echo "kill $3 $4" >>"$FIX/calls"
        [ ! -f "$FIX/owner.$4" ] || return 1
        [ ! -f "$FIX/ignores$3" ] || return 0
        awk -v pid="$4" '$1 != pid' "$FIX/ps" >"$FIX/ps.new"
        mv "$FIX/ps.new" "$FIX/ps"
    }
    sys_ps() { cat "$FIX/ps"; }
    sys_launchctl() {
        local name
        case "$1" in
            print)
                name="${2##*/}"
                [ -f "$FIX/jobs/$name" ] || return 113
                printf '\tpid = %s\n' "$(cat "$FIX/jobs/$name")"
                return 0
                ;;
        esac
        echo "launchctl $*" >>"$FIX/calls"
        case "$1" in
            bootout)
                rm -f "$FIX/jobs/${2##*/}"
                [ -f "$FIX/stuck" ] || put ps "1 0 /sbin/launchd"
                ;;
            bootstrap)
                name="${3##*/}"
                put "jobs/${name%.plist}" 900
                ;;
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
            "-f -")
                echo "pfctl load" >>"$FIX/calls"
                cat >"$FIX/pf/rules.$anchor"
                ;;
            "-E")
                echo "pfctl -E" >>"$FIX/calls"
                references 5151
                printf 'pf enabled\nToken : 5151\n' >&2
                ;;
            "-X "*) echo "pfctl $*" >>"$FIX/calls" ;;
            "-s info") cat "$FIX/pf/info" ;;
            "-s Interfaces -vv") cat "$FIX/pf/interfaces" ;;
            "-v -s Anchors") cat "$FIX/pf/anchors" ;;
            "-s References") cat "$FIX/pf/references" ;;
            "-s rules") cat "$FIX/pf/${anchor:+rules.}${anchor:-main}" 2>/dev/null || true ;;
            "-s nat") cat "$FIX/pf/nat${anchor:+.}$anchor" 2>/dev/null || true ;;
            *) return 1 ;;
        esac
    }
}

references() {
    put pf/references "TOKENS:" "PID      Process Name      TOKEN      TIMESTAMP" \
        "77       pfctl             $1       0 days 00:01:02"
}

# The sidecar as it runs under its job.
serving() {
    put jobs/org.seriatim.node 200
    put ps "200 1 /v/python /s/logpipe.py /l /v/python -m seriatim_node" \
        "201 200 /v/python -m seriatim_node"
}

# called TEXT: how many calls were just that.
called() { grep -c -x -F -- "$1" "$FIX/calls" || true; }

# The number of the line a call first has.
at() { grep -n -F -- "$1" "$FIX/calls" | head -n 1 | cut -d : -f 1; }

loaded_node() { called "launchctl bootstrap system $NODE_PLIST"; }

booted_out() { called "launchctl bootout system/org.seriatim.node"; }

@test "[MG1] the rules are loaded before the node job, and every rule is inbound" {
    run guard
    [ "$status" -eq 0 ]
    [ "$(loaded_node)" = 1 ]
    [ "$(at 'pfctl load')" -lt "$(at "bootstrap system $NODE_PLIST")" ]
    [ "$(rules)" = "$(seriatim_pf_rules "$python" 11435 192.0.2.1)" ]
    [ "$(rules | grep -c .)" = 4 ]
    [ "$(rules | grep -c -E '^(pass|block return) in quick ')" = 4 ]
}

@test "[MG1] an uncommitted install never starts the sidecar and changes nothing" {
    journal open
    run guard
    [ "$status" -eq 0 ]
    [ ! -s "$FIX/calls" ]
}

@test "[MG1] an uncommitted install keeps the rules while its sidecar job is loaded" {
    journal open
    serving
    run guard
    [ "$(called 'pfctl load')" = 1 ]
    [ -n "$(rules)" ]
    [ "$(loaded_node)" = 0 ]
}

@test "[MG1] a journal that can't be read is not a committed install" {
    put journal/1.json "not a journal"
    run guard
    [ "$status" -eq 0 ]
    [ ! -s "$FIX/calls" ]
}

# fault NAME: one of the faults MC5 names, outside our anchor or in it.
fault() {
    case "$1" in
        off) put pf/info "Status: Disabled for 0 days 00:01:00" ;;
        no-anchor) put pf/main 'anchor "other/*" all' ;;
        qualified) put pf/main 'anchor "com.apple/*" inet all' ;;
        from) put pf/main 'anchor "com.apple/*" from 192.0.2.9 to any' ;;
        to) put pf/main 'anchor "com.apple/*" from any to 192.0.2.9' ;;
        anchor-pass)
            put pf/anchors "  com.apple" "  com.apple/000.a" "  com.apple/000.seriatim"
            put pf/rules.com.apple_000.a 'pass quick all'
            ;;
        quick-anchor)
            put pf/main 'anchor "other" all quick' 'anchor "com.apple/*" all'
            put pf/anchors "  com.apple" "  com.apple/000.seriatim" "  other"
            put pf/rules.other 'pass all'
            ;;
        skipped) put pf/interfaces "en0 (skip)" "lo0 (skip)" ;;
        pass) put pf/main 'pass quick all' 'anchor "com.apple/*" all' ;;
        block) put pf/main 'block drop quick proto tcp from any to any port = 11434' \
            'anchor "com.apple/*" all' ;;
        unparsed) put pf/main 'match all' 'anchor "com.apple/*" all' ;;
        rdr) put pf/nat 'rdr pass proto tcp from any to any port = 11434 -> 127.0.0.1 port 1' ;;
        binat) put pf/nat 'binat pass on en0 inet from 192.0.2.9 to any -> 192.0.2.8' ;;
    esac
}

@test "[MG3] a fault the guard can't repair boots the sidecar out first and leaves it off" {
    local name
    for name in off no-anchor qualified from to skipped pass anchor-pass quick-anchor \
        block unparsed rdr binat; do
        rm -rf "$FIX"
        setup
        serving
        fault "$name"
        run guard
        [ "$status" -ne 0 ] || return 1
        [ "$(booted_out)" = 1 ] || return 1
        [ "$(at 'bootout system/org.seriatim.node')" -lt "$(at 'pfctl load')" ] || return 1
        [ "$(loaded_node)" = 0 ] || return 1
        [ ! -f "$FIX/jobs/org.seriatim.node" ] || return 1
        [[ "$output" == *"the pf policy still does not hold"* ]] || return 1
    done
}

@test "[MG3] a missing, extra, reordered or altered rule is repaired after the sidecar stops" {
    local good bad
    good="$(seriatim_pf_rules "$python" 11435 192.0.2.1)"
    for bad in "" "$(printf '%s\n' "$good" | sed 1d)" "$good"$'\n''pass quick all' \
        "$(printf '%s\n' "$good" | sed -n '2p;1p;3,4p' | sed '1!G;h;$!d')" \
        "${good//192.0.2.1/192.0.2.7}"; do
        serving
        : >"$FIX/calls"
        put pf/rules.com.apple_000.seriatim "$bad"
        run guard
        [ "$status" -eq 0 ] || return 1
        [ "$(at 'bootout system/org.seriatim.node')" -lt "$(at 'pfctl load')" ] || return 1
        [ "$(at 'pfctl load')" -lt "$(at "bootstrap system $NODE_PLIST")" ] || return 1
        [ "$(rules)" = "$good" ] || return 1
    done
}

@test "[MG3] a sidecar process left behind is logged and nothing is started" {
    serving
    : >"$FIX/stuck"
    : >"$FIX/ignores-TERM"
    : >"$FIX/ignores-KILL"
    run guard
    [ "$status" -ne 0 ]
    [ "$(loaded_node)" = 0 ]
    [ -n "$(rules)" ]
    [[ "$output" == *"not confirmed gone"* ]] || return 1
    # The next run, with the policy holding, starts no second one beside it.
    run guard
    [ "$status" -ne 0 ]
    [ "$(loaded_node)" = 0 ]
}

@test "[MG1] a run that finds the journal lock held changes nothing" {
    serving
    : >"$FIX/journal/lock"
    "$python" -c 'import fcntl, sys, time
f = open(sys.argv[1], "a")
fcntl.flock(f, fcntl.LOCK_EX)
open(sys.argv[2], "w").close()
time.sleep(30)' "$FIX/journal/lock" "$FIX/held" 3>&- &
    local holder=$! tries=0
    while [ ! -f "$FIX/held" ] && [ "$tries" -lt 100 ]; do
        sleep 0.1
        tries=$((tries + 1))
    done
    run guard
    kill "$holder"
    [ "$status" -eq 0 ]
    [ ! -s "$FIX/calls" ]
}

@test "[MG3] a journal lock that can't be taken stops the sidecar" {
    mkdir "$FIX/journal/lock"
    serving
    run guard
    [ "$status" -ne 0 ]
    [ "$(booted_out)" = 1 ]
}

@test "[MG3] a config that names no gateway stops the sidecar" {
    serving
    put seriatim-deploy.json '{"gateway_addresses": []}'
    run guard
    [ "$status" -ne 0 ]
    [ "$(booted_out)" = 1 ]
    [ "$(loaded_node)" = 0 ]
}

@test "[MG3] an installed Python that can't be trusted stops the sidecar" {
    serving
    base_python() { return 1; }
    run guard
    [ "$status" -ne 0 ]
    [ "$(booted_out)" = 1 ]
}

@test "[MG3] a running sidecar under a policy that holds is left alone" {
    seriatim_pf_rules "$python" 11435 192.0.2.1 >"$FIX/pf/rules.com.apple_000.seriatim"
    serving
    run guard
    [ "$status" -eq 0 ]
    [ "$(booted_out)" = 0 ]
    [ "$(loaded_node)" = 0 ]
    [ "$(called 'pfctl load')" = 0 ]
}

@test "[MG4] with pf already enabled the guard takes one reference, and later runs none" {
    rm "$FIX/pf.token"
    references 9999
    run guard
    [ "$status" -eq 0 ]
    [ "$(cat "$PF_TOKEN")" = 5151 ]
    run guard
    run guard
    [ "$(called 'pfctl -E')" = 1 ]
}

@test "[MG4] a token that is no longer listed is replaced" {
    references 9999
    run guard
    [ "$status" -eq 0 ]
    [ "$(called 'pfctl -E')" = 1 ]
    [ "$(cat "$PF_TOKEN")" = 5151 ]
}

@test "[MG4] a stale token is replaced when pf lists no reference at all" {
    : >"$FIX/pf/references"
    run guard
    [ "$status" -eq 0 ]
    [ "$(cat "$PF_TOKEN")" = 5151 ]
}

@test "[MG4] a reference that can't be stored is released and the sidecar not started" {
    PF_TOKEN="$FIX/none/pf.token"
    run guard
    [ "$status" -ne 0 ]
    [ "$(called 'pfctl -X 5151')" = 1 ]
    [ "$(loaded_node)" = 0 ]
}

@test "[MG4] no token is written where anyone but root can write" {
    rm "$PF_TOKEN"
    references 9999
    echo "$FIX" >"$FIX/untrusted"
    run guard
    [ "$status" -ne 0 ] || return 1
    [ ! -e "$PF_TOKEN" ] || return 1
    [ "$(called 'pfctl -X 5151')" = 1 ] || return 1
    [ "$(loaded_node)" = 0 ]
}

maintenance_loaded() {
    called "launchctl bootstrap system $LAUNCH_DAEMONS/org.seriatim.maintenance.plist"
}

kicked() { called "launchctl kickstart system/org.seriatim.maintenance"; }

@test "[MG5] a committed install with no maintenance job gets it enabled and loaded" {
    run guard
    [ "$(called 'launchctl enable system/org.seriatim.maintenance')" = 1 ]
    [ "$(maintenance_loaded)" = 1 ]
    [ "$(kicked)" = 0 ]
    run guard
    [ "$(maintenance_loaded)" = 1 ]
}

@test "[MG5] with no summary, maintenance runs once the commit is over eight days old" {
    journal complete 2020-01-01T00:00:00Z
    run guard
    [ "$(kicked)" = 1 ]
    run guard
    [ "$(kicked)" = 1 ]
}

@test "[MG5] the summary's time decides when there is one" {
    journal complete 2020-01-01T00:00:00Z
    put last-maintenance.json "{\"time\": \"$(now)\"}"
    run guard
    [ "$(kicked)" = 0 ]
    journal complete "$(now)"
    put last-maintenance.json '{"time": "2020-01-01T00:00:00Z"}'
    run guard
    [ "$(kicked)" = 1 ]
}

@test "[MG5] an uncommitted install loads no maintenance job" {
    journal open
    serving
    run guard
    [ "$(maintenance_loaded)" = 0 ]
    [ "$(kicked)" = 0 ]
}

@test "[MG4] a reference that can't be held stops a running sidecar" {
    seriatim_pf_rules "$python" 11435 192.0.2.1 >"$FIX/pf/rules.com.apple_000.seriatim"
    serving
    references 9999
    PF_TOKEN="$FIX/none/pf.token"
    run guard
    [ "$status" -ne 0 ]
    [ "$(booted_out)" = 1 ]
    [ "$(loaded_node)" = 0 ]
}

@test "[MG3] a sidecar that outlived its job keeps the policy on an unfinished install" {
    journal open
    put ps "1 0 /sbin/launchd" "200 1 /v/python -m seriatim_node"
    # Another account's, so the guard can't end it.
    : >"$FIX/owner.200"
    run guard
    [ "$status" -ne 0 ]
    [ -n "$(rules)" ]
    [ "$(loaded_node)" = 0 ]
}

@test "[MG1] a lock released just after it was found held changes nothing" {
    serving
    seriatim_journal_lock() {
        SERIATIM_JOURNAL_CONTENDED=1
        return 1
    }
    run guard
    [ "$status" -eq 0 ]
    [ ! -s "$FIX/calls" ]
}

@test "[MG3] a launchctl query that fails is not a stopped sidecar" {
    serving
    put ps "1 0 /sbin/launchd"
    eval "$(declare -f sys_launchctl | sed '1s/sys_launchctl/answering_launchctl/')"
    sys_launchctl() {
        [ "$1 $2" != "print system/org.seriatim.node" ] || return 5
        answering_launchctl "$@"
    }
    fault skipped
    run guard
    [ "$status" -ne 0 ]
    [ "$(booted_out)" = 1 ]
    [[ "$output" == *"not confirmed gone"* ]] || return 1
}

@test "[MG3] an Ollama address other than the one the installer writes stops the sidecar" {
    local host
    for host in '::1' '[::1]:11435' 'localhost:11435' '127.0.0.1' '127.0.0.1:' \
        '127.0.0.1:0' '127.0.0.1:65536' 'x:127.0.0.1:11435'; do
        serving
        : >"$FIX/calls"
        "$python" -c 'import plistlib, sys
with open(sys.argv[1], "wb") as f:
    plistlib.dump({"EnvironmentVariables": {"OLLAMA_HOST": sys.argv[2]}}, f)' \
            "$LAUNCH_DAEMONS/org.seriatim.ollama.plist" "$host"
        run guard
        [ "$status" -ne 0 ] || return 1
        [ "$(booted_out)" = 1 ] || return 1
        [ "$(loaded_node)" = 0 ] || return 1
    done
}

@test "[MG5] no kick mark is written where anyone but root can write" {
    journal complete 2020-01-01T00:00:00Z
    echo "$FIX" >"$FIX/untrusted"
    run guard
    [ "$status" -ne 0 ] || return 1
    [ ! -e "$KICKED" ] || return 1
    [ "$(kicked)" = 0 ]
}

@test "[MG5] a link where the kick mark goes is replaced, not written through" {
    journal complete 2020-01-01T00:00:00Z
    echo kept >"$FIX/other"
    touch -t 202001010000 "$FIX/other"
    ln -s other "$KICKED"
    run guard
    [ "$(kicked)" = 1 ] || return 1
    [ ! -L "$KICKED" ] || return 1
    [ "$(cat "$FIX/other")" = kept ]
}

@test "[MG5] a file that is no journal does not hide overdue maintenance" {
    journal complete 2020-01-01T00:00:00Z
    put journal/backup.json '{}'
    run guard
    [ "$(kicked)" = 1 ]
}

@test "[MG5] a summary that can't be read is reported, not taken as not due" {
    mkdir "$SUMMARY"
    run guard
    [ "$status" -ne 0 ]
    [ "$(kicked)" = 0 ]
    [[ "$output" == *"maintenance is due can't be read"* ]] || return 1
}

# A sidecar from the installed programs, with no job.
orphan() {
    put ps "1 0 /sbin/launchd" "200 1 $PROGRAMS/venv/bin/python -m seriatim_node"
}

@test "[MG3] only the sidecar account's orphan is ended, not another account's lookalike" {
    journal open
    orphan
    echo "300 1 $PROGRAMS/venv/bin/python -m seriatim_node" >>"$FIX/ps"
    : >"$FIX/owner.300"
    fault skipped
    run guard
    [ "$status" -ne 0 ] || return 1
    [ "$(grep -c '^200 ' "$FIX/ps")" = 0 ] || return 1
    [ "$(grep -c '^300 ' "$FIX/ps")" = 1 ] || return 1
    [[ "$output" == *"not confirmed gone"* ]]
}

# The account says whose a process is: no program path or open file is asked about.
@test "[MG3] the account's orphan is ended whatever program it runs" {
    journal open
    put ps "1 0 /sbin/launchd" "200 1 /v/python -m seriatim_node"
    fault skipped
    run guard
    [ "$(called 'kill -TERM 200')" = 1 ] || return 1
    [[ "$output" != *"not confirmed gone"* ]] || return 1
}

@test "[MG3] a process the job leaves behind gets TERM, not only KILL" {
    serving
    put ps "1 0 /sbin/launchd" "200 1 $PROGRAMS/venv/bin/python -m seriatim_node"
    : >"$FIX/stuck"
    fault skipped
    run guard
    [ "$(called 'kill -TERM 200')" = 1 ] || return 1
    [ "$(called 'kill -KILL 200')" = 0 ]
}

@test "[MG3] a sidecar that won't end delays the repair by one stop only" {
    serving
    : >"$FIX/stuck"
    references 9999
    PF_TOKEN="$FIX/none/pf.token"
    sleep() { echo "sleep" >>"$FIX/calls"; }
    run guard
    [ "$status" -ne 0 ]
    [ "$(booted_out)" = 1 ]
    [ "$(called 'pfctl load')" = 1 ]
    # STOP_WAIT, and the one after the last signal.
    [ "$(called 'sleep')" = 2 ]
}

@test "[MG3] a sidecar left without its job is ended when the policy fails" {
    journal open
    orphan
    fault skipped
    run guard
    [ "$(called 'kill -TERM 200')" = 1 ]
    [ "$(called 'kill -KILL 200')" = 0 ]
    [[ "$output" != *"not confirmed gone"* ]] || return 1
}

@test "[MG3] an orphan that ignores TERM is killed at the deadline, and the rules loaded" {
    journal open
    orphan
    : >"$FIX/ignores-TERM"
    run guard
    [ "$(called 'kill -KILL 200')" = 1 ]
    [ "$(at 'kill -KILL 200')" -lt "$(at 'pfctl load')" ]
    [[ "$output" != *"not confirmed gone"* ]] || return 1
}

@test "[MG3] an orphan that survives both signals doesn't stop the repair" {
    journal open
    orphan
    : >"$FIX/ignores-TERM"
    : >"$FIX/ignores-KILL"
    run guard
    [ "$status" -ne 0 ]
    [ -n "$(rules)" ]
    [[ "$output" == *"not confirmed gone"* ]] || return 1
}

@test "[MG3] a plist that names another port than the running Ollama stops the sidecar" {
    serving
    put jobs/org.seriatim.ollama 300
    put env.300 "OLLAMA_HOST=127.0.0.1:11400"
    seriatim_pf_rules "$python" 11400 192.0.2.1 >"$FIX/pf/rules.com.apple_000.seriatim"
    run guard
    [ "$status" -ne 0 ]
    [ "$(booted_out)" = 1 ]
    [ "$(loaded_node)" = 0 ]
    [ "$(called 'pfctl load')" = 0 ]
    # An environment that can't be read is no agreement either.
    rm "$FIX/env.300"
    serving
    run guard
    [ "$status" -ne 0 ]
    [ "$(loaded_node)" = 0 ]
}

@test "[MG1] a running Ollama that has the plist's port lets the sidecar load" {
    put jobs/org.seriatim.ollama 300
    put env.300 "PATH=/usr/bin" "OLLAMA_HOST=127.0.0.1:11435"
    run guard
    [ "$status" -eq 0 ]
    [ "$(loaded_node)" = 1 ]
}

@test "[MG3] an Ollama job with no process keeps a matching anchor and gets no new one" {
    put jobs/org.seriatim.ollama ""
    serving
    seriatim_pf_rules "$python" 11435 192.0.2.1 >"$FIX/pf/rules.com.apple_000.seriatim"
    run guard
    [ "$status" -eq 0 ]
    [ "$(booted_out)" = 0 ]
    seriatim_pf_rules "$python" 11400 192.0.2.1 >"$FIX/pf/rules.com.apple_000.seriatim"
    run guard
    [ "$status" -ne 0 ]
    [ "$(booted_out)" = 1 ]
    [ "$(called 'pfctl load')" = 0 ]
    [ "$(loaded_node)" = 0 ]
}

# Each file the guard reads, and what can't be read as one.
@test "[MG3] a policy input or token that is no regular file of root's stops the sidecar" {
    local file kind path
    for file in CONFIG OLLAMA PF_TOKEN NODE_PLIST; do
        for kind in pipe directory untrusted absent; do
            [ "$file $kind" != "PF_TOKEN absent" ] || continue
            rm -rf "$FIX"
            setup
            serving
            seriatim_pf_rules "$python" 11435 192.0.2.1 >"$FIX/pf/rules.com.apple_000.seriatim"
            path="${!file:-$LAUNCH_DAEMONS/org.seriatim.ollama.plist}"
            case "$kind" in
                pipe) rm "$path" && mkfifo "$path" ;;
                directory) rm "$path" && mkdir "$path" ;;
                untrusted) echo "$path" >"$FIX/untrusted" ;;
                absent) rm "$path" ;;
            esac
            run guard
            [ "$status" -ne 0 ] || { echo "$file $kind: status" >&2; return 1; }
            [ "$(booted_out)" = 1 ] || { echo "$file $kind: not stopped" >&2; return 1; }
            [ "$(loaded_node)" = 0 ] || return 1
            # A reference that could not be recorded is never taken.
            [ "$(called 'pfctl -E')" = 0 ] || return 1
        done
    done
}

@test "[MG5] a journal, its lock or a summary that is a pipe does not hold the guard up" {
    local path
    for path in journal/2.json journal/lock last-maintenance.json; do
        rm -rf "$FIX"
        setup
        serving
        mkfifo "$FIX/$path"
        run guard
        # Each is reported, whatever the run then returns.
        [[ "$output" == *"can't be"* ]] || { echo "$path: $output" >&2; return 1; }
        [ "$(kicked)" = 0 ] || return 1
    done
}

@test "[MG5] a link at the kick mark does not put the maintenance off" {
    journal complete 2020-01-01T00:00:00Z
    echo new >"$FIX/other"
    touch -t 202001010000 "$FIX/other"
    ln -s other "$KICKED"
    touch -h -t 202001010000 "$KICKED"
    touch "$FIX/other"
    run guard
    [ "$(kicked)" = 1 ]
}

@test "[MG3] a journal lock that anyone but root can write is not taken" {
    : >"$FIX/journal/lock"
    echo "$FIX/journal/lock" >"$FIX/untrusted"
    serving
    run guard
    [ "$status" -ne 0 ] || return 1
    [ "$(booted_out)" = 1 ]
}
