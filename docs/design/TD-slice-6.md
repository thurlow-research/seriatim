# TD — Slice 6: deploying the sidecar on a macOS node

**Status:** draft; Revision 1. **SPEC changes in the same PR:** REQ-58 (service accounts, the
packet-filter rule and its guard, the held Ollama.app, going back) and REQ-53 (what the firewall
item means on macOS). **Date:** 2026-12-31. The design for ADR-001 §10's S6 row (issue #42,
part of #31): SPEC REQ-53, REQ-54, REQ-55 and REQ-58, for macOS on Apple Silicon.

Enforced: no

(The `td-test-ids` check, SPEC REQ-63, reads this line. The last code PR in §10 sets it to
`yes`.)

**This TD says only what differs from TD-slice-5.** What it doesn't mention is as there: the
two phases and #195's order, the journal and its rules, the key files, the release and checkout
verification, `seriatim-node pull` and `show-config`, the check's line format, exit codes and
address redaction, the deploy config's keys, and the evidence rules of the manual run. Every
choice the SPEC and the ADR leave open is recorded as "Decided: X, because Y". The maintainer
can overrule any of them by replying on the PR.

## 0. Scope

**In S6:** the installer, the three LaunchDaemons and the weekly job, the packet-filter rule,
the local-only check, the model update, going back, the Metal result and the manual node run.

**Not in S6:** the release follower; installing or upgrading Ollama (REQ-56); installing or
changing `node_exporter` (REQ-67); any change on the gateway.

## 1. Files

| file | what it is |
|---|---|
| `deploy/macos/lib.sh` | logging, the deploy config, and one function for each system call |
| `deploy/macos/journal.sh` | the journal and going back |
| `deploy/macos/install.sh` | install, upgrade and `--rollback` |
| `deploy/macos/guard.sh` | keeps the packet-filter rule in place, and gates the sidecar on it (§4) |
| `deploy/macos/org.seriatim.{ollama,node,guard,maintenance}.plist` | launchd templates |
| `deploy/macos/pins.sha256` | version, URL and SHA-256 of the pinned Python and `gh` |
| `deploy/macos/requirements.txt` | the sidecar's dependencies with hashes, from `uv.lock` |
| `deploy/macos/check-local-only.sh` | REQ-53 |
| `deploy/macos/update-models.sh`, `maintenance.sh`, `measure-cancel.sh` | REQ-54, REQ-55, REQ-10 |
| `deploy/macos/README.md` | the operator's steps |
| `tests/deploy/macos/*.bats` | bats |

**Decided:** the scripts run on `/bin/bash` (3.2), because every Mac has it. They read and write
JSON and plists with the installed Python (`json`, `plistlib`), so no `jq` is needed.

## 2. What is installed where

| path | content | owner; who may write | who may read |
|---|---|---|---|
| `/usr/local/seriatim/{venv,python,gh,ollama}/<version>` | the programs | root | all |
| `/usr/local/seriatim/{scripts,staged,launchd}` | the scripts, the next run's files, the node plist | root | all |
| `/usr/local/seriatim/held` | the moved `Ollama.app` | root | all |
| `/usr/local/etc/seriatim/node.toml` | the sidecar's config (key hashes only), 0600 | root | the node account, by ACL |
| `/usr/local/etc/seriatim/seriatim-deploy.json` | the scripts' config and admin key, 0600 | root | root |
| `/Library/Application Support/seriatim/{run,state}` | lock and admin state, 0700 | the node account | the same |
| `/Library/Application Support/seriatim/journal` | one journal per run, 0700 | root | root |
| `/Library/Logs/seriatim/<service>` | that service's logs | its account | all |

- **Two accounts,** `_seriatim-ollama` and `_seriatim-node`: hidden, no shell, no password, a
  free id below 500, created with `dscl`. **Decided:** they are created once and never removed,
  because the state and the model files they own outlive a rollback.
- **Nothing that anyone but root can write is ever run by root.** Each path above, the checkout
  and every parent of both must be owned by root, with no write bit for group or other, no ACL
  that lets anyone else write, and no symbolic link. The installer refuses otherwise, so a
  `/usr/local` that a package manager made user-owned stops the install.
- **The checkout** is a clone of the tag under `/usr/local/seriatim-src/<tag>`, held to that
  rule. `git` is `/usr/bin/git`, run with `GIT_CONFIG_GLOBAL=/dev/null` and
  `GIT_CONFIG_NOSYSTEM=1`.
- **Python and `gh` are pinned downloads,** checked against `pins.sha256`. **Decided:** macOS's
  own Python is too old, and a Homebrew Python or `gh` is writable by a user, which the rule
  above forbids for anything root runs.
- **`gh`'s login** is a token read from standard input (`gh auth token | sudo ./install.sh …
  --gh-token-stdin`), passed to `gh` in its environment and never stored. **Decided,** because
  `sudo` logs command lines and root has no login of its own.
- **Ollama is copied,** as on Windows: the whole `Ollama.app` bundle, so its signature still
  verifies, or the directory `--ollama-dir` names, to `ollama/<version>`.
- **`Ollama.app` itself is moved** from `/Applications` and every user's `Applications` to
  `held`, and moved back by a rollback. **Decided,** because the app registers its own login
  item, which a script can't reliably remove, and an app that isn't there can't start.
- **Other auto-starts of Ollama** (a LaunchAgent or LaunchDaemon whose program is `ollama`,
  Homebrew's service included) are disabled with `launchctl`, and journalled.
- **Models stay where they are** (`--ollama-models <dir>`, or `--new-model-store`). The
  installer adds inherited ACL entries that give `_seriatim-ollama` read and write on the
  store, existing files included, and search on each parent; and give the store's owner the
  same, so the old app can manage what the service wrote after a rollback. It journals each.

## 3. The services

The values of TD-slice-5 §3 go in the plists' `EnvironmentVariables`, `OLLAMA_HOST` and
`OLLAMA_NUM_PARALLEL=1` included. `CUDA_*` don't apply.

| plist | runs | as | loaded by |
|---|---|---|---|
| `/Library/LaunchDaemons/org.seriatim.ollama` | `ollama serve` | `_seriatim-ollama` | launchd, at boot |
| `/usr/local/seriatim/launchd/org.seriatim.node` | `python -m seriatim_node` | `_seriatim-node` | the guard, and the installer during a run |
| `/Library/LaunchDaemons/org.seriatim.guard` | `guard.sh`, every 60 s and at boot | root | launchd |
| `/Library/LaunchDaemons/org.seriatim.maintenance` | `maintenance.sh`, `StartCalendarInterval`, Sunday 03:00 | root | launchd |

The first two set `KeepAlive`. The node's plist is outside `LaunchDaemons`, so launchd can't
start the sidecar by itself. `node.toml` is as on Windows, with `ollama_service =
"org.seriatim.ollama"` and no capacity override.

**Logs.** launchd doesn't rotate. The guard rotates any service log over 10 MB, keeping five,
by copy and truncate, run as the account that owns the directory, so a planted link can't
steer root.

## 4. The firewall and the guard

The application firewall filters by program, not by port or source address, so it can't do
#195's rule. **Decided:** the packet filter (`pf`) does it, in the anchor
`com.apple/250.seriatim`, which the stock `/etc/pf.conf` already includes, so that file is
never edited. The rules, in this order, all `quick`:

1. pass TCP to 11434 on `lo0`;
2. pass TCP to 11434 from each gateway address;
3. block TCP to 11434;
4. block TCP to Ollama's port on any interface but `lo0`.

The node's exposure check reaches its own addresses over `lo0`, so rule 4 doesn't hide an
exposed Ollama from it. The installer also adds the application-firewall entry REQ-58 names
for the sidecar's Python, so a node with that firewall on isn't blocked.

**The guard** is the only thing that loads the sidecar outside an installer run. Each run, under the journal's lock:

1. If the install isn't committed (§5), do nothing.
2. If `pf` is off, enable it (`pfctl -E`). If the anchor's rules differ from the expected ones,
   load them. Read both back.
3. Only if the read-back matches, and the node job isn't loaded, `bootstrap` it.
4. If the read-back fails, `bootout` the node job and log at error. It fails closed.

So the sidecar never listens before the restriction holds, after a boot included. A flush of
the anchor by other software is repaired within 60 s; that gap is the risk this design accepts.

## 5. The installer and going back

```
install.sh --tag vX.Y.Z[-rc.N] --keys-file <file> --gateway-address <address[,…]>
           --direct-users-moved (--ollama-models <dir> | --new-model-store)
           [--ollama-dir <dir>] [--ollama-port <n>] --gh-token-stdin
```

Phase 1 is TD-slice-5 §4's, with these changes:

- Require root, Apple Silicon (`hw.optional.arm64` is 1), `/usr/bin/git`, and every path of §2
  to pass its rule. Refuse if `pf.conf` doesn't include `com.apple/*`, or if the chosen Ollama
  port is held by a process that isn't Ollama (one node already runs a proxy on 11435).
- Create the accounts and directories, then run `seriatim-node init-state` as
  `_seriatim-node` (REQ-12b, REQ-19a).
- On an installed node, only `staged` is written.

Phase 2 (#195's order):

1. On an installed node, `bootout` the guard first, then the node, Ollama and maintenance jobs.
2. Stop `Ollama.app` and any other Ollama server, move the app, disable other auto-starts.
3. Start `org.seriatim.ollama` and require `/api/version` on its loopback port.
4. **Require Metal** (§6).
5. Load the `pf` rules and read them back. Nothing listens on 11434 for the network yet.
6. Install and load the guard, which does nothing while the journal is unfinished.
7. `bootstrap` the node job, run the local-only check, and only if it passes commit: mark the
   journal complete (one atomic replace), then install the maintenance plist.

**A half-done install leaves the node serving as before.** The journal is written before each
change, and any failure from the first one on undoes them in reverse, as TD-slice-5 §5: stop
the guard, then the sidecar, and confirm its processes are gone **before** the anchor is flushed; remove our
jobs; move `Ollama.app` back; re-enable other auto-starts; remove our ACL entries; and start
the app again as its recorded user (`launchctl asuser <uid> sudo -u <user> open -a Ollama`),
never as root. A failed upgrade restores the previous version and keeps the guards.

**A reboot during an unfinished cut-over** leaves the sidecar off: the journal isn't complete,
so the guard, if it is installed yet, doesn't load it.
`--rollback` restores the node. `--rollback --all` and `--not-in-gateway` are as on Windows.

The installer sets no user's `launchctl setenv` or shell variable, so the old Ollama reads the
settings it did before.

## 6. Metal under a LaunchDaemon

REQ-58 asks S6 to find out. Two things can differ under a daemon, and each has its own test.

**Ollama's GPU.** At step 4 the installer loads the smallest model in the store with a one-token
generation straight to Ollama's port, before anything on the network can reach it, reads
`/api/ps`, then unloads it. It passes when `size_vram` equals `size`. With `--new-model-store`
there is nothing to load: the check moves to the manual run, and the line says so.

- **If it fails,** the installer stops and rolls back. A node is never cut over to a CPU-only
  Ollama. The result goes on #42 for the maintainer. **Decided:** no fallback is built now. The
  known one, a LaunchAgent under an account that logs in by itself, puts an unlocked session on
  the node, which is a risk only the maintainer can accept.

**The sidecar's Metal read.** `capacity` in `/seriatim/status` shows `basis`:
`recommended_working_set` means Metal is readable; `wired_limit` or `unavailable` with the limit
unset means it isn't (REQ-16). This is information only, so it never fails the install. If it
isn't readable, the README says to raise the wired limit for a budget.

**The result** (both, with the macOS version) is recorded in this section by a docs PR after
the manual run.

## 7. The local-only check

The item ids and line format are TD-slice-5 §6's. What each means here:

| item | passes when |
|---|---|
| bind | as there, read with `lsof` |
| owner | every listener on 11434 is the `org.seriatim.node` job's process or its child, and one is not on loopback |
| single | exactly one sidecar runs |
| autostart | no `Ollama.app` in any `Applications`, none running, and no enabled launchd job but ours runs `ollama` |
| environment | the Ollama plist sets `OLLAMA_HOST` (loopback) and `OLLAMA_NUM_PARALLEL=1`, and the job started after the plist last changed |
| copies | as there |
| order | `N/A` |
| service | `SERIATIM_NODE_OLLAMA_SERVICE` is `org.seriatim.ollama` |
| firewall | `pf` is enabled; the main ruleset includes `com.apple/*`; the anchor holds exactly §4's rules for the deploy config's gateway addresses; no `quick` rule that would pass either port comes before the anchor; the guard is loaded |
| metrics | as there; `node_exporter`'s directory is read from its process arguments |
| exposure | as there |

Anything a command can't answer is a `FAIL`.

## 8. Model update and weekly maintenance

As TD-slice-5 §7. `maintenance.sh` also verifies that the guard and node jobs are loaded, which
the check's firewall and owner items do. A node that slept through the calendar time runs the
job on waking (`StartCalendarInterval`); one that was off doesn't, so the guard starts it when
`last-maintenance.json` is over eight days old.

**Operator notes** for the README: with FileVault on, no daemon runs after a reboot until
someone unlocks the disk; and the installer changes no sleep setting.

## 9. Test plan

bats puts stubs for `lsof`, `launchctl`, `curl`, `pfctl`, `dscl` and every other system command
behind `lib.sh`'s functions, so no test changes a machine. **Decided:** bats runs in the
`test (macos-latest)` job with `/bin/bash`, pinned by commit SHA. A test's name starts with its
ID in brackets. `tools/ci/bats_td.py` adds the `td` property to bats' JUnit report, the job
uploads it as `junit-bats`, and `td-test-ids` reads it under the same rules as the other three
(missing, empty or malformed fails). That PR updates REQ-63, §7.9 and `docs/CI-CD.md`.

| id | asserts |
|---|---|
| BT1 | a missing, empty or malformed bats report fails `td-test-ids`, and a failing or skipped bats test discharges no ID |
| MC1 | every item passes on a stubbed good node, exit 0, with `order` `N/A` |
| MC2 | bind, owner and single: a non-loopback, missing or foreign listener, or a second sidecar, fails |
| MC3 | autostart: an app in either `Applications`, a running app and another job that runs `ollama` each fail |
| MC4 | environment, copies and service: each wrong or missing value and a stale job fail |
| MC5 | firewall: `pf` off, no `com.apple/*`, a missing, extra, reordered or altered rule, an earlier `quick` pass and an unloaded guard each fail |
| MC6 | metrics and exposure: a wrong directory fails, unset is `N/A`; anything but `local_only`, and no answer, fail |
| MC7 | an item that can't be read fails, the rest still run, and no address is printed |
| MG1 | the guard loads the rules before the node job; a failed load or read-back boots the node out; an uncommitted install loads nothing |
| MG2 | log rotation runs as the directory's owner and keeps five |
| MI1 | a good install does §5's steps in order; `init-state` runs as the node account; the node job starts only after the rules read back; the guard is loaded before the check, and maintenance installed only after the check and the completed journal |
| MI2 | a failure in phase 1 changes nothing that serves |
| MI3 | a failure at each phase 2 step of a first install restores the app, auto-starts, ACLs and jobs; the anchor is not flushed while a sidecar process is left; the app never starts as root |
| MI4 | an unsafe path (owner, mode, ACL or link), a failed verification, a checkout mismatch or a wrong pin stops before phase 2; the token is in no command line, file or log |
| MI5 | `--rollback` completes an unfinished journal; a failed step stays pending; `--all` restores the node; without `--not-in-gateway` it refuses |
| MI6 | the plists, `node.toml`, modes and ACLs are §2's and §3's, and the settings loader accepts `node.toml` |
| MI7 | no `--direct-users-moved`, an open direct connection, a port held by another program or an Ollama without GPU memory refuses or rolls back before the sidecar starts |
| MI8 | a failed upgrade changes no live file before the jobs stop, restores each one, and leaves the guards |
| MI9 | `requirements.txt` matches `uv.lock` |
| MU1 | each listed model is pulled once through the sidecar; the key is not on a command line |
| MU2 | a failed pull still runs the others and the check, and exits non-zero |
| MU3 | maintenance writes the summary, rotates only old logs, and exits non-zero on any failure |

## 10. PR split

Each is filed as its own issue when this TD merges. Each leaves `main` releasable: no script
is an installer until S6-5.

| PR | content | acceptance |
|---|---|---|
| S6-1 | bats in CI, `bats_td.py`, `td-test-ids` reading it (a gate change: the maintainer approves), `lib.sh`, REQ-63, §7.9, `docs/CI-CD.md` | BT1, and a deliberately failing bats test turns `test` red |
| S6-2 | `check-local-only.sh` | MC1–MC7 |
| S6-3 | `guard.sh`, the `pf` rules, the plists, the pins | MG1, MG2 |
| S6-4 | `journal.sh` and going back | MI3, MI5 |
| S6-5 | `install.sh`, `requirements.txt`, ADR-001 T14's row for the pinned downloads | MI1, MI2, MI4, MI6–MI9 |
| S6-6 | `update-models.sh`, `maintenance.sh`, `measure-cancel.sh`, the README; `Enforced: yes` | MU1–MU3 |

## 11. The manual node run

The maintainer, or the maintainer's session, runs this. The worker never touches a real node.

**Before:** a tag that contains S6-6; the node's direct users have moved to the gateway
(#195); the node is idle.

Clone the tag, then run from the checkout:

```
sudo env GIT_CONFIG_GLOBAL=/dev/null git clone --branch <tag> <repository> /usr/local/seriatim-src/<tag>
cd /usr/local/seriatim-src/<tag>
```

`S` stands for `/usr/local/seriatim/scripts`.

1. `gh auth token | sudo ./deploy/macos/install.sh --tag <tag> --keys-file <file> --gateway-address <address> --direct-users-moved --ollama-models <dir> --gh-token-stdin`.
   Its output includes the Metal line (§6).
2. `sudo $S/check-local-only.sh`
3. **Probe from the gateway's host** as TD-slice-5 §11 step 3, `offline` and `online` included.
   Record `capacity`'s `basis`, and that `ollama ps` shows `100% GPU` while the model is loaded.
4. **Enable the node** in the gateway, as TD-slice-5 §11 step 4.
5. `sudo $S/maintenance.sh`
6. From a machine that is not the gateway, try both ports. Both connections must fail.
7. Flush the anchor (`sudo pfctl -a com.apple/250.seriatim -F rules`), wait 90 s, and repeat
   step 2.
8. Reboot, log in, and repeat steps 2 and 3. Confirm no `Ollama.app` started.
9. Remove the node from the gateway. Run `sudo ./deploy/macos/install.sh --rollback --all
   --not-in-gateway`, confirm Ollama answers as before and can list and remove a model, then
   repeat steps 1 to 4.
10. `sudo $S/measure-cancel.sh`

**Paste on #42:** the output of steps 1, 2, 5, 7, 8, 9 and 10; `capacity`'s `source`, `basis`
and memory figures; the evidence of each request; step 6's two results; the macOS version; and
#195's metrics checks. Remove every header, key, key hash and id, host name, address, user
name and path under a user's directory first.

**Not verified until this run:** Metal under a daemon; that moving the app stops its login
item; that launchd's log files stay in append mode, which rotation needs; and that the stock
`pf.conf`'s `com.apple/*` anchor survives the macOS version in use.
