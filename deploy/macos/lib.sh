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
    "$1" -I -S -c '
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

# The system calls. bats replaces these; nothing else runs the programs.
sys_launchctl() { /bin/launchctl "$@"; }
sys_lsof() { /usr/sbin/lsof "$@"; }
sys_pfctl() { /sbin/pfctl "$@"; }
sys_ps() { /bin/ps "$@"; }
sys_plist_buddy() { /usr/libexec/PlistBuddy "$@"; }
# The user id that owns a directory.
sys_owner() { /usr/bin/stat -f %u "$1"; }
# "<owner's user id> <octal permissions>" of a file, of a link itself rather than its target.
sys_stat() { /usr/bin/stat -f '%u %Lp' "$1"; }
sys_readlink() { /usr/bin/readlink "$1"; }
# A file's listing with its access control list.
sys_acl() { /bin/ls -lde "$1"; }
# The same for everything under a directory, hidden files included; links aren't followed.
sys_acl_tree() { /bin/ls -lAeR "$1"; }
# Under a directory, itself included: what root doesn't own, or its group or others may write.
sys_unsafe_entries() {
    /usr/bin/find "$1" \( ! -user 0 -o ! -type l \( -perm -020 -o -perm -002 \) \) -print
}
sys_links() { /usr/bin/find "$1" -type l -print; }
# Where a link ends up.
sys_resolve() { /usr/bin/readlink -f "$1"; }
# The files beside a Python, or one level down, that change where it loads its library from.
sys_startup_overrides() {
    /usr/bin/find "$1" -maxdepth 2 \
        \( -name '*._pth' -o -name pyvenv.cfg -o -name pybuilddir.txt \) -print
}
# sys_as_account ACCOUNT COMMAND...: run a command as a service account, not as root.
sys_as_account() { /usr/bin/sudo -n -u "$1" "${@:2}"; }

# sys_accounts PYTHON: "<user id> <tab> <home>" for every account in the account database.
sys_accounts() {
    "$1" -I -S -c '
import pwd

for a in pwd.getpwall():
    print("%d\t%s" % (a.pw_uid, a.pw_dir))
'
}

# sys_procargs PYTHON PID: the kernel's record of a process's arguments and environment
# (sysctl KERN_PROCARGS2), raw. Unlike ps, it keeps where each entry ends.
sys_procargs() {
    "$1" -I -S -c '
import ctypes, sys

libc = ctypes.CDLL(None)


def sysctl(mib, buffer):
    size = ctypes.c_size_t(ctypes.sizeof(buffer))
    names = (ctypes.c_int * len(mib))(*mib)
    if libc.sysctl(names, len(mib), ctypes.byref(buffer), ctypes.byref(size), None, 0) != 0:
        sys.exit(1)
    return size.value


largest = ctypes.c_int()
sysctl((1, 8), largest)  # CTL_KERN, KERN_ARGMAX
record = ctypes.create_string_buffer(largest.value)
length = sysctl((1, 49, int(sys.argv[1])), record)  # CTL_KERN, KERN_PROCARGS2
sys.stdout.buffer.write(record.raw[:length])
' "$2"
}
# A connection to a loopback port: fd 3 reads it and fd 4 writes it.
sys_connect() {
    exec 3<>"/dev/tcp/127.0.0.1/$1" || return 1
    exec 4>&3
}

# A line of "ls -le" for an access control entry that lets someone write.
ACL_WRITE='^ *[0-9]+: .* allow .*(write|append|delete|add_file|add_subdirectory|chown)'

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

# Whether root alone can write a path and every directory above it, none of them reached
# through a link (TD-slice-6 §2).
root_only_chain() {
    local part="$1"
    while [ "$part" != / ]; do
        [ ! -L "$part" ] && root_only "$part" || return 1
        part="$(dirname "$part")"
    done
}

# Whether a path is a regular file that root alone can write, and every directory above it. A
# file a root job reads passes this before it is opened: opening anything else, such as a
# pipe, can wait for ever.
root_file() { root_only_chain "$1" && [ -f "$1" ]; }

# The same for a file that may not be there yet.
root_file_or_none() { [ ! -e "$1" ] && [ ! -L "$1" ] || root_file "$1"; }

SERIATIM_PF_ANCHOR="com.apple/000.seriatim"
SERIATIM_SIDECAR_PORT=11434

# seriatim_pf_rules PYTHON OLLAMA_PORT GATEWAY...: print the anchor's rules (TD-slice-6 §4).
# A gateway that is not one IP address fails, without printing it.
seriatim_pf_rules() {
    "$1" -I -S -c '
import ipaddress, sys

port, gateways = int(sys.argv[1]), sys.argv[2:]
try:
    # An IPv4-mapped gateway connects over IPv4, so it gets the IPv4 rule, as the sidecar reads it.
    parsed = [ipaddress.ip_address(g) for g in gateways]
    addresses = sorted({str(getattr(a, "ipv4_mapped", None) or a) for a in parsed})
except ValueError:
    sys.exit(1)
if not addresses or any("%" in a for a in addresses) or not 0 < port < 65536:
    sys.exit(1)
print("pass in quick on lo0 proto tcp to any port 11434")
for a in addresses:
    print("pass in quick proto tcp from %s to any port 11434" % a)
print("block return in quick proto tcp to any port 11434")
print("block return in quick on ! lo0 proto tcp to any port %d" % port)
' "${@:2}"
}

# Everything policy_holds reads from pf, each part after a "@@ <kind> <anchor>" line.
seriatim_pf_dump() {
    local expected="$1" anchors anchor
    echo "@@ info -"
    sys_pfctl -s info || return 1
    echo "@@ interfaces -"
    sys_pfctl -s Interfaces -vv || return 1
    echo "@@ expected -"
    printf '%s\n' "$expected" | sys_pfctl -a "$SERIATIM_PF_ANCHOR" -n -v -f - || return 1
    echo "@@ rules -"
    sys_pfctl -s rules || return 1
    echo "@@ nat -"
    sys_pfctl -s nat || return 1
    anchors="$(sys_pfctl -v -s Anchors)" || return 1
    while IFS= read -r anchor; do
        anchor="${anchor#"${anchor%%[![:space:]]*}"}"
        [ -n "$anchor" ] || continue
        echo "@@ rules $anchor"
        sys_pfctl -a "$anchor" -s rules || return 1
        echo "@@ nat $anchor"
        sys_pfctl -a "$anchor" -s nat || return 1
    done <<<"$anchors"
    echo "@@ end -"
}

# policy_holds PYTHON OLLAMA_PORT GATEWAY...: whether the effective pf policy is the one
# TD-slice-6 §4.1 asks for. Returns 0 if it holds. Else it prints why, with no address, and
# returns 1; a command that fails, or a line it can't parse, means it doesn't hold.
policy_holds() {
    local expected dump
    expected="$(seriatim_pf_rules "$@" 2>/dev/null)" || {
        echo "the gateway addresses or the port are not usable"
        return 1
    }
    dump="$(seriatim_pf_dump "$expected" 2>/dev/null)" || {
        echo "pf could not be read"
        return 1
    }
    printf '%s\n' "$dump" | "$1" -I -S -c '
import posixpath, re, socket, sys

ANCHOR, SIDECAR, OLLAMA = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
PORTS = {SIDECAR, OLLAMA}


class Broken(Exception):
    pass


parts = {}
current = None
for line in sys.stdin.read().splitlines():
    if line.startswith("@@ "):
        _, kind, name = line.split(" ", 2)
        current = parts.setdefault((kind, "" if name == "-" else name), [])
    elif line.strip() and current is not None:
        current.append(line.strip())


def number(text):
    if text.isdigit():
        return int(text)
    try:
        return socket.getservbyname(text, "tcp")
    except OSError:
        raise Broken("a pf rule could not be parsed")


def port_clause(tokens):
    """The ports a "port ..." clause admits, as a test."""
    if not tokens:
        raise Broken("a pf rule could not be parsed")
    first = tokens[0]
    if first in ("=", "!=", "<", "<=", ">", ">="):
        n = number(tokens[1])
        return {
            "=": lambda p: p == n,
            "!=": lambda p: p != n,
            "<": lambda p: p < n,
            "<=": lambda p: p <= n,
            ">": lambda p: p > n,
            ">=": lambda p: p >= n,
        }[first]
    if len(tokens) > 2 and tokens[1] in ("><", "<>"):
        low, high = number(first), number(tokens[2])
        if tokens[1] == "><":
            return lambda p: low < p < high
        return lambda p: p < low or p > high
    if ":" in first:
        low, high = (number(x) for x in first.split(":", 1))
        return lambda p: low <= p <= high
    n = number(first)
    return lambda p: p == n


def could_match(tokens, ports):
    """Whether a pass or block line could match inbound TCP to one of the ports."""
    if "out" in tokens[1:4]:
        return False
    if "proto" in tokens:
        proto = tokens[tokens.index("proto") + 1]
        if proto not in ("tcp", "6"):
            if proto == "{":
                raise Broken("a pf rule could not be parsed")
            return False
    if "all" in tokens:
        return True
    # Only the destination clause has a "to" once words() has dropped the log options.
    if tokens.count("to") != 1:
        raise Broken("a pf rule could not be parsed")
    rest = tokens[tokens.index("to") + 1 :]
    if "port" not in rest:
        return True
    test = port_clause(rest[rest.index("port") + 1 :])
    return any(test(p) for p in ports)


def anchor_of(line):
    found = re.match(r"(anchor|rdr-anchor|nat-anchor)\s+\"([^\"]*)\"(.*)$", line)
    if not found or "{" in found.group(3):
        raise Broken("a pf rule could not be parsed")
    return found.group(2), found.group(3).split()


def children(path):
    prefix = path + "/" if path else ""
    return sorted(
        name
        for kind, name in parts
        if kind == "rules" and name.startswith(prefix) and "/" not in name[len(prefix) :] and name
    )


def words(line):
    """The words of a rule; what a label or a tag quotes is not rule syntax, and the log
    options in parentheses can name an interface with "to"."""
    unquoted = re.sub(r"\"[^\"]*\"", "_", line)
    return re.sub(r"\blog\s*\([^()]*\)", "log", unquoted).split()


def check_line(line, parent, in_quick, depth):
    tokens = words(line)
    if tokens[0] in ("scrub", "scrub-anchor", "dummynet-anchor"):
        return
    if tokens[0] == "anchor":
        name, rest = anchor_of(line)
        walk_anchor(parent, name, in_quick or "quick" in rest, depth + 1)
        return
    if tokens[0] not in ("pass", "block"):
        raise Broken("a pf rule could not be parsed")
    quick = in_quick or "quick" in tokens
    if not quick:
        return
    if tokens[0] == "pass" and could_match(tokens, PORTS):
        raise Broken("an earlier quick rule passes one of the ports")
    if tokens[0] == "block" and could_match(tokens, {SIDECAR}):
        raise Broken("an earlier quick rule blocks the sidecar port")


def walk_anchor(parent, name, quick, depth):
    if depth > 16:
        raise Broken("pf anchors nest too deeply")
    joined = (parent + "/" + name) if parent and not name.startswith("/") else name
    path = posixpath.normpath(joined).lstrip("/")
    if path == "*" or path.endswith("/*"):
        paths = children(path[:-1].rstrip("/"))
    elif ("rules", path) in parts:
        paths = [path]
    else:
        raise Broken("a pf anchor could not be found")
    for child in paths:
        if child == ANCHOR:
            continue
        for line in parts.get(("rules", child), []):
            check_line(line, child, quick, depth)


def check():
    if ("end", "") not in parts:
        raise Broken("pf could not be read")
    if not any(line.startswith("Status: Enabled") for line in parts.get(("info", ""), [])):
        raise Broken("pf is not enabled")
    for line in parts.get(("interfaces", ""), []):
        if "(skip)" in line and line.split()[0] != "lo0":
            raise Broken("pf skips an interface other than lo0")

    main = parts.get(("rules", ""), [])
    ours = "anchor \"com.apple/*\" all"
    if ours not in main:
        raise Broken("the main ruleset does not include com.apple/* unqualified")
    for line in main[: main.index(ours)]:
        check_line(line, "", False, 0)
    for child in children("com.apple"):
        if child >= ANCHOR:
            break
        for line in parts[("rules", child)]:
            check_line(line, child, False, 1)

    for (kind, _), lines in parts.items():
        if kind != "nat":
            continue
        for line in lines:
            tokens = words(line)
            if tokens[0] in ("nat", "no", "nat-anchor", "rdr-anchor", "binat-anchor"):
                continue
            if tokens[0] == "binat":
                # Bidirectional, and it names no port: with "pass", any TCP one skips the
                # filter rules.
                if tokens[1] == "pass":
                    proto = tokens[tokens.index("proto") + 1] if "proto" in tokens else "tcp"
                    if proto in ("tcp", "6", "{"):
                        raise Broken("a binat pass rule could reach one of the ports")
                continue
            if tokens[0] != "rdr":
                raise Broken("a pf translation rule could not be parsed")
            if tokens[1] != "pass":
                continue
            if "->" not in tokens:
                raise Broken("a pf translation rule could not be parsed")
            arrow = tokens.index("->")
            target = tokens[arrow + 1 :]
            redirected = "port" in target and any(
                port_clause(target[target.index("port") + 1 :])(p) for p in PORTS
            )
            if redirected or could_match(tokens[:arrow], PORTS):
                raise Broken("an rdr pass rule could reach one of the ports")

    def filters(kind):
        return [x for x in parts.get((kind, name), []) if x.split()[0] in ("pass", "block")]

    name = ""
    expected = filters("expected")
    name = ANCHOR
    if not expected or filters("rules") != expected or len(parts.get(("rules", ANCHOR), [])) != len(
        expected
    ):
        raise Broken("our anchor does not hold exactly the expected rules")


try:
    check()
except Broken as e:
    print(e)
    sys.exit(1)
except Exception:
    print("pf could not be parsed")
    sys.exit(1)
' "$SERIATIM_PF_ANCHOR" "$SERIATIM_SIDECAR_PORT" "$2"
}
