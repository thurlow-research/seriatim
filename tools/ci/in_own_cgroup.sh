#!/usr/bin/env bash
# Run a command in a delegated cgroup of its own, with bwrap able to build a sandbox, so the
# real-sandbox tests of experiments/mutkill run instead of skipping (#335).  For a throwaway CI
# runner only: it installs bwrap, needs sudo, and lets bwrap alone make user namespaces.
#
#     bash tools/ci/in_own_cgroup.sh <command> [args...]
set -euo pipefail

if ! command -v bwrap >/dev/null; then
  # The lists lock has no timeout option: retry while boot-time apt holds it.
  for try in 1 2 3 4 5 6; do
    if sudo apt-get update --error-on=any; then break; fi
    [ "$try" -lt 6 ] || { echo "apt-get update failed $try times" >&2; exit 1; }
    sleep 20
  done
  sudo apt-get -o DPkg::Lock::Timeout=120 install -y --no-install-recommends bubblewrap
fi
# Ubuntu's AppArmor rule against unprivileged user namespaces stops bwrap.  The rule stays on;
# a profile lets bwrap, and nothing else, past it.
trial() { bwrap --unshare-all --unshare-user --disable-userns --ro-bind / / true; }
if ! trial; then
  printf '%s\n' 'abi <abi/4.0>,' 'include <tunables/global>' \
    'profile mutkill-bwrap /usr/bin/bwrap flags=(unconfined) {' '  userns,' '}' |
    sudo tee /etc/apparmor.d/mutkill-bwrap >/dev/null
  sudo apparmor_parser --replace /etc/apparmor.d/mutkill-bwrap
  trial
fi

# Root makes the scope and hands its cgroup to this user, who then runs the command.
# sudo-rs (Ubuntu 26.04) ignores a bare --preserve-env, so every variable is named.  sudo replaces
# PATH and HOME all the same, so both are passed on by hand.
names=$(compgen -e | paste -sd, -)
# shellcheck disable=SC2016  # the inner shell expands these
exec sudo --preserve-env="$names" systemd-run --scope --quiet --collect -p Delegate=yes -- \
  sh -c 'group=/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)
    chown -R "$SUDO_UID:$SUDO_GID" "$group"
    path=$1 home=$2
    shift 2
    exec setpriv --reuid="$SUDO_UID" --regid="$SUDO_GID" --init-groups \
      env PATH="$path" HOME="$home" MUTKILL_CI_CGROUP=1 "$@"' \
  sh "$PATH" "$HOME" "$@"
