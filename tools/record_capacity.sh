#!/bin/sh
# Records this node's capacity probe calls, sanitised (TD-slice-4b section 2.7, "Recording on
# the nodes"; S4b-1r). macOS and Linux; tools/record_capacity.ps1 is the Windows script. Pasted
# as one line, with <sha> a commit pushed to main:
#
#   curl --proto '=https' --tlsv1.2 -LsSf https://raw.githubusercontent.com/thurlow-research/seriatim/<sha>/tools/record_capacity.sh | sh -s -- <sha>
#
# It fetches a pinned uv release, checked against the SHA-256 below for this platform, and
# the repository's archive at <sha>; installs seriatim-node's dependencies from uv.lock with
# their hashes and no build backend (--no-build); runs the capture tool, which writes
# capacity-<platform>-<UTC time>-<process id>.json in the current directory only if its
# sanitising check passes; and removes everything else it made. uv's cache and managed
# Pythons go into its temporary directory, unless UV_CACHE_DIR or UV_PYTHON_INSTALL_DIR is
# already set: then uv uses, and leaves, those. It changes no service, setting, shell profile
# or PATH, and needs no administrator.
#
# For CP9 only (tests/tools/test_record_capacity.py), never in a pasted line:
#   --source <dir>                          a source tree in place of the archive
#   --uv-archive <file> --uv-sha256 <hex>   a uv archive and its checksum in place of the download
set -eu

uv_version=0.11.19 # uv's published .sha256 files; record-capacity.yml checks them

refuse() {
    printf 'record_capacity: %s\n' "$1" >&2
    exit 1
}

main() {
    sha=${1-}
    case $sha in
        *[!0-9a-f]* | "") sha_ok=no ;;
        *) if [ "${#sha}" -eq 40 ]; then sha_ok=yes; else sha_ok=no; fi ;;
    esac
    [ "$sha_ok" = yes ] || refuse "give the commit's hash, 40 lower-case hex digits, as the first argument; nothing was run."
    shift

    source_dir=
    uv_archive=
    uv_archive_sha256=
    while [ "$#" -gt 0 ]; do
        case $1 in
            --source | --uv-archive | --uv-sha256)
                [ "$#" -ge 2 ] || refuse "$1 needs a value; nothing was run."
                [ -n "$2" ] || refuse "$1 needs a value; nothing was run."
                case $1 in
                    --source) source_dir=$2 ;;
                    --uv-archive) uv_archive=$2 ;;
                    --uv-sha256) uv_archive_sha256=$2 ;;
                esac
                shift 2
                ;;
            *) refuse "unknown argument $1; nothing was run." ;;
        esac
    done
    if [ -n "$uv_archive" ] || [ -n "$uv_archive_sha256" ]; then
        if [ -z "$uv_archive" ] || [ -z "$uv_archive_sha256" ]; then
            refuse "--uv-archive and --uv-sha256 go together; nothing was run."
        fi
    fi
    if [ -n "$source_dir" ] && [ ! -d "$source_dir" ]; then
        refuse "--source is not a directory; nothing was run."
    fi

    os=$(uname -s)
    arch=$(uname -m)
    case "$os-$arch" in
        Linux-x86_64) target=x86_64-unknown-linux-gnu uv_sha256=7035608168e106375b36d0c818d537a889c51a8625fe7f8f7cad5e62b947c368 platform=linux ;;
        Linux-aarch64 | Linux-arm64) target=aarch64-unknown-linux-gnu uv_sha256=83b13ab184a45b7d9a3b0e4b10eaebd50ad41e66cb16dcce8e60aa7be13ae399 platform=linux ;;
        Darwin-arm64) target=aarch64-apple-darwin uv_sha256=d8f59c38e8c4168ee468d423cd63184be12fa6995a4283d41ee1a14d003c9453 platform=darwin ;;
        *) refuse "this platform ($os $arch) has no pinned uv; nothing was run." ;;
    esac
    if [ -n "$uv_archive" ]; then
        uv_sha256=$uv_archive_sha256
    fi

    if command -v sha256sum >/dev/null 2>&1; then
        sha256_of() { sha256sum "$1" | cut -d ' ' -f 1; }
    elif command -v shasum >/dev/null 2>&1; then
        sha256_of() { shasum -a 256 "$1" | cut -d ' ' -f 1; }
    else
        refuse "neither sha256sum nor shasum is installed, so uv can't be checked; nothing was run."
    fi

    fetch() { # url, file
        curl --proto '=https' --tlsv1.2 -fsSL -o "$2" "$1"
    }

    tmp=$(mktemp -d "${TMPDIR:-/tmp}/record-capacity.XXXXXXXX" 2>/dev/null) ||
        refuse "no temporary directory could be made; nothing was run."
    # Removed on every exit; a directory that can't be removed is one sentence and exit 1.
    trap on_exit EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
    : "${UV_CACHE_DIR:=$tmp/uv-cache}"
    : "${UV_PYTHON_INSTALL_DIR:=$tmp/uv-python}"
    export UV_CACHE_DIR UV_PYTHON_INSTALL_DIR
    # The machine's uv settings don't apply: no configuration file (--no-config below), and no
    # UV_ variable but these four, so the environment is the source tree's own .venv.
    for name in $(env | sed -n 's/^\(UV_[A-Za-z0-9_]*\)=.*/\1/p'); do
        case $name in
            UV_CACHE_DIR | UV_PYTHON_INSTALL_DIR | UV_PYTHON | UV_OFFLINE) ;;
            *) unset "$name" ;;
        esac
    done

    # 1. uv, pinned and checked; never an installer script, never a uv already on PATH.
    archive=$tmp/uv-$target.tar.gz
    if [ -n "$uv_archive" ]; then
        cp "$uv_archive" "$archive" || refuse "can't read --uv-archive; nothing was run."
    else
        fetch "https://github.com/astral-sh/uv/releases/download/$uv_version/uv-$target.tar.gz" "$archive" ||
            refuse "uv $uv_version could not be downloaded; nothing was recorded."
    fi
    [ "$(sha256_of "$archive")" = "$uv_sha256" ] ||
        refuse "the uv archive's SHA-256 is not the one expected for $target; nothing was run."
    mkdir "$tmp/uv"
    tar -xzf "$archive" -C "$tmp/uv" || refuse "the uv archive could not be unpacked; nothing was run."
    uv=$tmp/uv/uv-$target/uv
    [ -x "$uv" ] || refuse "the uv archive holds no uv-$target/uv; nothing was run."

    # 2. The source at <sha>, so git is not needed.
    if [ -n "$source_dir" ]; then
        src=$source_dir
    else
        fetch "https://github.com/thurlow-research/seriatim/archive/$sha.tar.gz" "$tmp/source.tar.gz" ||
            refuse "the repository's archive at $sha could not be downloaded; nothing was recorded."
        mkdir "$tmp/source"
        tar -xzf "$tmp/source.tar.gz" -C "$tmp/source" ||
            refuse "the repository's archive could not be unpacked; nothing was recorded."
        src=$tmp/source/seriatim-$sha
    fi

    # 3. seriatim-node's dependencies from uv.lock, with their hashes; the package itself is not
    # built, and a dependency with no wheel is refused, so no build backend runs.
    "$uv" sync --no-config --locked --no-build --no-dev --package seriatim-node \
        --no-install-workspace --project "$src" ||
        refuse "uv could not install the dependencies from uv.lock; nothing was recorded."

    # 4. The capture tool, from the source tree, never from the current directory (-P); it
    # writes the file only if its check passes.
    out=$(pwd -P)/capacity-$platform-$(date -u +%Y%m%dT%H%M%SZ)-$$.json
    if [ -e "$out" ] || [ -L "$out" ]; then
        refuse "$out already exists; nothing was recorded."
    fi
    if ! PYTHONPATH=$src/node "$uv" run --no-config --no-sync --project "$src" \
        python -P -m seriatim_node.capture --out "$out"; then
        [ -e "$out" ] || refuse "the capture tool stopped (its message is above); no file was written."
        rm -f "$out" ||
            refuse "the capture tool stopped (its message is above) after writing $out, which could not be removed; don't use it."
        refuse "the capture tool stopped (its message is above); the file it wrote was removed, so nothing was recorded."
    fi
    [ -f "$out" ] || refuse "the capture tool wrote no file; nothing was recorded."

    # The success lines come last, once the temporary directory is gone.
    remove_tmp || exit 1
    printf '\nRecorded: %s\nGive this file to the dev session.\n' "$out"
}

# The EXIT trap: keeps the run's exit status, or fails it when the directory can't be removed.
on_exit() {
    status=$?
    remove_tmp || status=1
    exit "$status"
}

# Removes the temporary directory, once; if it can't, says so in one sentence and fails.
remove_tmp() {
    [ -n "${tmp-}" ] || return 0
    dir=$tmp
    tmp=
    if rm -rf "$dir" 2>/dev/null && [ ! -e "$dir" ]; then
        return 0
    fi
    printf 'record_capacity: the temporary directory %s could not be removed; remove it by hand.\n' "$dir" >&2
    return 1
}

# The whole script is read before it runs, and nothing it runs reads the pipe it came from.
main "$@" </dev/null
