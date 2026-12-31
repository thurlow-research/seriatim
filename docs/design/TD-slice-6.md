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
| `/usr/local/seriatim/held` (0700) | an archive of each moved `Ollama.app` | root | root |
| `/usr/local/etc/seriatim/node.toml` | the sidecar's config (key hashes only), 0600 | root | the node account, by ACL |
| `/usr/local/etc/seriatim/seriatim-deploy.json` | the scripts' config and admin key, 0600 | root | root |
| `/Library/Application Support/seriatim/{run,state}` | lock and admin state, 0700 | the node account | the same |
| `/Library/Application Support/seriatim/journal` | one journal per run, 0700 | root | root |
| `/Library/Application Support/seriatim/logs/<service>` | that service's logs | its account | all |
| `/Library/Application Support/seriatim/ollama-home` | the Ollama account's home, 0700 | `_seriatim-ollama` | the same |

- **Two accounts,** `_seriatim-ollama` and `_seriatim-node`: hidden, no shell, no password, a
  free id below 500, created with `dscl`. `ollama serve` writes its key pair under `$HOME` and
  won't start without one, so the Ollama account's home is `ollama-home`, and its plist sets
  `HOME` to it. **Decided:** they are created once and never removed,
  because the state and the model files they own outlive a rollback.
- **Nothing that anyone but root can write is ever run or trusted by root.** The programs,
  scripts, configs, journal and `held` paths above, the checkout and every parent of these must
  be owned by root, with no write bit for group or other, no ACL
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
- **`Ollama.app` itself is taken away** from `/Applications` and every user's `Applications`:
  archived with `tar` into `held` (owners, modes and extended attributes kept), then removed.
  A rollback unpacks it where it was. **Decided,** because the app registers its own login item,
  which a script can't reliably remove and which may follow a moved app, and an archive can't
  start.
- **macOS privacy controls (TCC) can refuse** to change another developer's app, even for root.
  Phase 1 proves it can before anything stops, by renaming each app and renaming it back,
  journalled; a refusal stops the install and names the permission to grant (App Management
  or Full Disk Access for the terminal or the SSH server). Phase 1 also writes and removes a
  test file in the model store as `_seriatim-ollama`.
- **Other auto-starts of Ollama** (a LaunchAgent or LaunchDaemon whose program is `ollama`,
  Homebrew's service included) are disabled with `launchctl`, and journalled.
- **Models stay where they are** (`--ollama-models <dir>`, or `--new-model-store`). The
  installer adds inherited ACL entries that give `_seriatim-ollama` read and write on the
  store, existing files included, and search on each parent; and give the store's owner the
  same. It journals each. A rollback that removes Seriatim first gives every file
  `_seriatim-ollama` owns in the store to the store's owner, then removes the entries, so the
  old app can still list and remove models pulled while Seriatim was installed.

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

```
pass in quick on lo0 proto tcp to any port 11434
pass in quick proto tcp from <gateway address> to any port 11434
block return in quick proto tcp to any port 11434
block return in quick on ! lo0 proto tcp to any port <ollama port>
```

The second line is repeated for each gateway address. Every rule is inbound, so the node's own
connections to other machines aren't touched.

The node's exposure check reaches its own addresses over `lo0`, so the last rule doesn't hide an
exposed Ollama from it. The installer also adds the application-firewall entry REQ-58 names
for the sidecar's Python, so a node with that firewall on isn't blocked.

**The guard** is the only thing that loads the sidecar outside an installer run. Each run, under the journal's lock:

1. If the install isn't committed (§5), never start the sidecar; if its job is loaded
   nonetheless (a rollback left a step pending), still do steps 2 and 4.
2. If `pf` is off, enable it (`pfctl -E`, keeping the token it returns for the rollback). If the anchor's rules differ from the expected ones,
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
2. Stop `Ollama.app` and any other Ollama server, archive and remove the app, disable other auto-starts.
3. Start `org.seriatim.ollama` and require `/api/version` on its loopback port.
4. **Require Metal** (§6).
5. Load the `pf` rules and read them back. Nothing listens on 11434 for the network yet.
6. Install and load the guard, which starts nothing while the journal is unfinished.
7. `bootstrap` the node job, run the local-only check, and only if it passes commit: mark the
   journal complete (one atomic replace), then install the maintenance plist.

**A half-done install leaves the node serving as before.** The journal is written before each
change, and any failure from the first one on undoes them in reverse, as TD-slice-5 §5: stop
the guard, then the sidecar, and confirm its processes are gone **before** the anchor is flushed; remove our
jobs, the application-firewall entry and our `pf` reference (`pfctl -X` with the kept token);
unpack `Ollama.app`; re-enable other auto-starts; remove our ACL entries; and start
the app again as its recorded user (`launchctl asuser <uid> sudo -u <user> open -a Ollama`),
never as root. A failed upgrade restores the previous version and keeps the guards.

**A reboot during an unfinished cut-over** leaves the sidecar off: the journal isn't complete,
so the guard, if it is installed yet, doesn't load it.
`--rollback` restores the node. `--rollback --all` and `--not-in-gateway` are as on Windows.

The installer sets no user's `launchctl setenv` or shell variable, so the old Ollama reads the
settings it did before.

## 6. Metal under a LaunchDaemon

REQ-58 asks S6 to find out. Two things can differ under a daemon, and each has its own test.

**Ollama's GPU.** At step 4 the installer loads one model with a one-token generation straight
to Ollama's port, before anything on the network can reach it, reads `/api/ps`, then unloads
it. The model is `--test-model <name>`, or else the smallest local model whose `/api/show`
capabilities include `completion` (never a cloud model, which would run elsewhere). The load is
bounded at 600 s. It passes when `size_vram` is above 0 and equals `size`. A `--test-model`
that isn't a local completion model fails. With no such model in the store (a new store, or
embedding models only), there is nothing to load: the installer says `Metal: not tested` and
goes on, and the manual run tests it after the first pull (§11 step 5).

- **If it fails,** the installer stops and rolls back. A node is never cut over to a CPU-only
  Ollama. The result goes on #42 for the maintainer. **Decided:** no fallback is built now. The
  known one, a LaunchAgent under an account that logs in by itself, puts an unlocked session on
  the node, which is a risk only the maintainer can accept.

**The sidecar's Metal read.** `capacity` in `/seriatim/status` shows `basis`:
`recommended_working_set` means Metal is readable; `wired_limit` or `unavailable` with the limit
unset means it isn't (REQ-16). This is information only, so it never fails the install. If it
isn't readable, the README says to raise the wired limit for a budget.

**With nobody logged in.** The installer runs while its operator is logged in, so it can't show
that Metal works on a node that has just restarted and has no one at its console. The manual run
tests that (§11 step 9). If Metal works only with a user logged in, the node can't serve
unattended: it is taken off the gateway and the result goes on #42 for the maintainer.

**The result** (all three, with the macOS version) is recorded in this section by a docs PR
after the manual run.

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
| MJ1 | the journal is written before each change and undone in reverse; a failed entry stays pending, the others still run, and a retry does only the pending ones; two writers can't run at once |
| MG1 | the guard loads the rules before the node job; a failed load or read-back boots the node out; an uncommitted install never starts the sidecar, and keeps the rules while its job is loaded; every rule is inbound |
| MG2 | log rotation runs as the directory's owner and keeps five |
| MI1 | a good install does §5's steps in order; `init-state` runs as the node account; the node job starts only after the rules read back; the guard is loaded before the check, and maintenance installed only after the check and the completed journal |
| MI2 | a failure in phase 1 changes nothing that serves |
| MI3 | a failure at each phase 2 step of a first install restores the app, auto-starts, ACLs, store file owners, jobs, the firewall entry and the `pf` reference; the anchor is not flushed while a sidecar process is left; the app never starts as root |
| MI4 | an unsafe path (owner, mode, ACL or link), a failed verification, a checkout mismatch or a wrong pin stops before phase 2; the token is in no command line, file or log |
| MI5 | `--rollback` completes an unfinished journal; a failed step stays pending; `--all` restores the node; without `--not-in-gateway` it refuses |
| MI6 | the plists (`HOME` included), `node.toml`, modes and ACLs are §2's and §3's, and the settings loader accepts `node.toml` |
| MI7 | no `--direct-users-moved`, an open direct connection, a refused app rename or an unwritable store, a port held by another program or an Ollama without GPU memory (the test model chosen as §6 says) refuses or rolls back before the sidecar starts |
| MI8 | a failed upgrade changes no live file before the jobs stop, restores each one, and leaves the guards |
| MI9 | `requirements.txt` matches `uv.lock` |
| MU1 | each listed model is pulled once through the sidecar; the key is not on a command line |
| MU2 | a failed pull still runs the others and the check, and exits non-zero |
| MU3 | maintenance writes the summary, rotates only old logs, and exits non-zero on any failure |

## 10. PR split

Each is filed as its own issue when this TD merges. Each leaves `main` releasable: no script
is a complete installer until S6-6, and until then `install.sh` exits non-zero after phase 1.
A PR that turns out over 15 files or 150 KB is split again.

| PR | content | acceptance | files, diff (estimate) |
|---|---|---|---|
| S6-1 | bats in CI, `bats_td.py`, `td-test-ids` reading it (a gate change: the maintainer approves), `lib.sh`, REQ-63, §7.9, `docs/CI-CD.md` | BT1, and a deliberately failing bats test turns `test` red | 10, 40 KB |
| S6-2 | `check-local-only.sh` | MC1–MC7 | 4, 60 KB |
| S6-3 | `journal.sh`: entries, lock, undo in reverse, pending entries | MJ1 | 3, 30 KB |
| S6-4 | `guard.sh`, the `pf` rules, the plists, the pins | MG1, MG2 | 9, 40 KB |
| S6-5 | `install.sh` phase 1, `requirements.txt`, ADR-001 T14's row for the pinned downloads | MI2, MI4, MI9 | 5, 70 KB |
| S6-6 | `install.sh` phase 2, upgrade and `--rollback` | MI1, MI3, MI5–MI8 | 4, 120 KB |
| S6-7 | `update-models.sh`, `maintenance.sh`, `measure-cancel.sh`, the README; `Enforced: yes` | MU1–MU3 | 7, 50 KB |

## 11. The manual node run

The maintainer, or the maintainer's session, runs this. The worker never touches a real node.

**Before:** a tag that contains S6-7; the node's direct users have moved to the gateway
(#195); the node is idle.

Clone the tag, then run from the checkout:

```
sudo /usr/bin/env GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 /usr/bin/git clone --branch <tag> <repository> /usr/local/seriatim-src/<tag>
cd /usr/local/seriatim-src/<tag>
```

`S` stands for `/usr/local/seriatim/scripts`.

1. `gh auth token | sudo ./deploy/macos/install.sh --tag <tag> --keys-file <file> --gateway-address <address> --direct-users-moved --ollama-models <dir> --gh-token-stdin`.
   Its output includes the Metal line (§6).
2. `sudo $S/check-local-only.sh`
3. **Probe from the gateway's host** as TD-slice-5 §11 step 3, `offline` and `online` included.
   Record `capacity`'s `basis`, and that `ollama ps` shows `100% GPU` while the model is loaded.
4. **Enable the node** in the gateway, as TD-slice-5 §11 step 4.
5. `sudo $S/maintenance.sh`. If step 1 said `Metal: not tested`, the deploy config lists a
   model for it to pull; then repeat step 3's generation and `100% GPU` reading.
6. From a machine that is not the gateway, try both ports. Both connections must fail.
7. Flush the anchor (`sudo pfctl -a com.apple/250.seriatim -F rules`), wait 90 s, and repeat
   step 2.
8. Reboot, log in, and repeat steps 2 and 3. Confirm no `Ollama.app` started.
9. **With no one logged in:** reboot and don't log in at the console. (With FileVault on,
   unlocking logs a user in: log out to the login window, then
   `sudo launchctl kickstart -k system/org.seriatim.ollama`.) Send one generation from the
   gateway's host, and over SSH record `who` (no console user) and, while the model is loaded,
   `size` and `size_vram` from `/api/ps` on Ollama's port.
10. Pull one more model, so that the service has written to the store. Remove the node from the
    gateway. Run `sudo ./deploy/macos/install.sh --rollback --all --not-in-gateway`, confirm
    Ollama answers as before and its app can list and remove that model, then repeat steps 1 to 4.
11. `sudo $S/measure-cancel.sh`

**Paste on #42:** the output of steps 1, 2, 5, 7, 8, 10 and 11; step 9's four readings; `capacity`'s `source`, `basis`
and memory figures; the evidence of each request; step 6's two results; the macOS version; and
#195's metrics checks. Remove every header, key, key hash and id, host name, address, user
name and path under a user's directory first.

**Not verified until this run:** Metal under a daemon; that removing the app stops its login
item, and which TCC permission it needs; that launchd's log files stay in append mode, which rotation needs; and that the stock
`pf.conf`'s `com.apple/*` anchor survives the macOS version in use.
