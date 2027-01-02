# TD — Slice 6: deploying the sidecar on a macOS node

**Status:** draft; Revision 4 (three review rounds on #713). **SPEC changes in the same PR:** REQ-15a (the
sidecar's own source check), REQ-58 (service accounts, the packet-filter rule and its guard,
the held Ollama.app, going back) and REQ-53 (what the firewall item means on macOS). **Date:** 2026-12-31. The design for ADR-001 §10's S6 row (issue #42,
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
the local-only check, the model update, going back, the Metal result, the manual node run, and
one sidecar change: the source check of §4.3.

**Not in S6:** the release follower; installing or upgrading Ollama (REQ-56); installing or
changing `node_exporter` (REQ-67); any change on the gateway.

## 1. Files

| file | what it is |
|---|---|
| `deploy/macos/lib.sh` | logging, the deploy config, and one function for each system call |
| `deploy/macos/journal.sh` | the journal and going back |
| `deploy/macos/install.sh` | install, upgrade and `--rollback` |
| `deploy/macos/guard.sh` | keeps the packet-filter rule in place, and gates the sidecar on it (§4) |
| `deploy/macos/logpipe.py` | runs a service and writes and rotates its log (§3) |
| `deploy/macos/root-job.sh` | runs the two root jobs, once their plists have checked the scripts: rotates and opens the job's log (§3) |
| `deploy/macos/org.seriatim.{ollama,node,guard,maintenance}.plist` | launchd templates |
| `deploy/macos/pins.sha256` | version, URL and SHA-256 of the pinned Python and `gh` |
| `deploy/macos/requirements.txt` | the sidecar's dependencies with hashes, from `uv.lock` |
| `deploy/macos/check-local-only.sh` | REQ-53 |
| `deploy/macos/update-models.sh`, `maintenance.sh`, `measure-cancel.sh` | REQ-54, REQ-55, REQ-10 |
| `deploy/macos/README.md` | the operator's steps |
| `tests/deploy/macos/*.bats`, `test_logpipe.py` | bats; pytest for `logpipe.py` |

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
- **The checkout** is a clone of the canonical repository under `/usr/local/seriatim-src/<tag>`,
  at the commit of `refs/tags/<tag>`, held to that rule. The installer's own checks come too late
  to protect its own start, so the operator checks the parents before the elevated clone, and the
  clone's files and commit before running anything from it (§11).
- **`git` is never `/usr/bin/git`.** That is a shim which runs whatever developer toolchain is
  selected, possibly one a user can write. Root runs only
  `/Library/Developer/CommandLineTools/usr/bin/git`, directly, under `env -i` with `HOME`, `PATH`,
  `GIT_CONFIG_GLOBAL=/dev/null` and `GIT_CONFIG_NOSYSTEM=1` set. Before that, `/Library`,
  `/Library/Developer`, `CommandLineTools` and everything under it must be owned by root, with no
  write bit for group or other, no ACL that lets anyone else write, and no symbolic link that
  leads out of the toolchain. A missing or writable toolchain refuses; Xcode's is not used.
- **Python and `gh` are pinned downloads,** checked against `pins.sha256`. **Decided:** macOS's
  own Python is too old, and a Homebrew Python or `gh` is writable by a user, which the rule
  above forbids for anything root runs.
- **`gh`'s login** is a token read from standard input (`gh auth token | sudo ./install.sh …
  --gh-token-stdin`), passed to `gh` in its environment and never stored. **Decided,** because
  `sudo` logs command lines and root has no login of its own.
- **Ollama is copied,** as on Windows: the whole `Ollama.app` bundle, or the directory
  `--ollama-dir` names, to `ollama/<version>`.
- **The copy is verified before anything can start it.** Every executable and library in the
  root-only copy (not the source, which a user can still change) must pass
  `codesign --verify --strict` with a requirement naming Apple's anchor and Ollama's publisher
  Team ID; the bundle also passes `--deep`. The Team ID is pinned in `pins.sha256`: S6-5 reads
  it from the official release, and it is approved in that PR. An unsigned, altered or
  differently signed file refuses the install. **Decided** over a digest pin, because REQ-56
  leaves the Ollama version to the operator.
- **`Ollama.app` itself is taken away** from `/Applications` and every user's `Applications`:
  archived with `tar` into `held` (owners, modes and extended attributes kept), then removed.
  **The original is removed only after the archive is proven:** written under a temporary name
  and flushed to disk (`F_FULLFSYNC`); unpacked into a root-only scratch directory and compared
  with the original, file by file (content, owner, mode, extended attributes, links); renamed
  into place and the directory flushed; and the journal entry, with its path and SHA-256, and the path, device, inode and
  owner of the directory that held the app, written and flushed. Any failure keeps the original.
  **Decided,** because the app registers its own login item,
  which a script can't reliably remove and which may follow a moved app, and an archive can't
  start.
- **No remove or restore trusts a path a user can change.** This covers the app and every plist
  moved into `held`. Root first checks that the directory is still the journalled one (same
  device, inode and owner, no symbolic link in its path); if not, nothing is published, and the
  held copy and journal entry stay, as pending.
  - **In a user's own folders,** every remove, move and write there is done **as that user**
    (root feeds the held copy on standard input, and reads it out the same way), so a swapped
    link reaches nothing that user couldn't already change.
  - **In `/Applications`,** which any administrator's process can write without `sudo`, root
    never unpacks there. It unpacks and compares in a root-only directory under `held`, then
    makes one exclusive rename (`renamex_np`, `RENAME_EXCL`) into place. Phase 1 refuses if
    `held` and `/Applications` are on different volumes.
  - A remnant of an interrupted removal is renamed aside first, never unpacked over.
- **macOS privacy controls (TCC) can refuse** to change another developer's app, even for root.
  Phase 1 changes no app: it only reads. The proof is the first step of the journalled cut-over
  (§5, phase 2 step 2), before anything stops: each app is renamed and renamed back, with the
  journal entry written first, so an interrupted run renames it back. A refusal stops the
  install, with nothing stopped, and names the permission to grant (App Management or Full Disk
  Access for the terminal or the SSH server). Phase 1 writes and removes a test file in the
  model store as `_seriatim-ollama`.
- **Other auto-starts of Ollama** are found **on disk,** not only among loaded jobs, because a
  logged-out user has no login domain yet. Every plist in `/Library/LaunchDaemons`,
  `/Library/LaunchAgents` and each user's `Library/LaunchAgents` whose program or arguments
  name `ollama` (Homebrew's service included) must be dealt with, and journalled. One in
  `/Library/LaunchAgents` is moved into `held`, since disabling it per user would miss an
  account created later. One in `/Library/LaunchDaemons` is disabled in `system`, and one in a
  user's folder in that user's `gui/<uid>` and `user/<uid>`, as `launchctl print-disabled`
  reports it; where `launchctl` refuses (no such domain), it is moved into `held` too. A plist
  the installer can't read or parse refuses the install.
- **A running Ollama the installer can't start again refuses the install,** before anything
  stops. Each running server must be a child of a running `Ollama.app`'s main process, or be the
  process of a launchd job found above. The executable's path proves nothing: a hand-run
  `ollama serve` often uses the app's own binary. One started by hand, or by anything else, is refused by name of its process id. The operator
  stops it, or runs it under one of the two. The journal records, for each, how it was started,
  its user and the address and port it listened on. **Decided** over recording its command line
  and environment, which a script can't replay faithfully.
- **On an installed node, Seriatim's own server is not a legacy one.** Its job's process is
  `logpipe.py` (§3), and `ollama serve` is that process's child. It passes only if the loaded job
  `system/org.seriatim.ollama` comes from the root-owned plist in `/Library/LaunchDaemons` (§2),
  that plist's SHA-256 is the one the last committed run's journal records for it, and the
  server's parent is the process id `launchctl print` gives for the job. It isn't journalled as an old server: a failed
  upgrade starts it again by restoring the previous version (§5). Nor is that plist an "other
  auto-start" above. Any other server, a hand-run one on an installed node included, is held to
  the rule above.
- **Models stay where they are** (`--ollama-models <dir>`, or `--new-model-store`). The
  installer adds inherited ACL entries that give `_seriatim-ollama` read and write on the
  store, existing files included, and give the store's owner the same. It journals each. **It
  adds nothing outside the store.** Every parent of the store must already be searchable by
  `_seriatim-ollama`, or the install is refused, naming the parent. A store under a private
  home directory is moved by the operator first, to a dedicated directory such as
  `/Users/Shared/ollama-models`, with the old Ollama pointed at it and working from it.
  **Decided,** because search on a private directory would also open every file under it whose
  own mode allows reading. The store's path is resolved once; a store that holds a symbolic
  link, a regular file with more than one link, or another file system is refused, and no ACL
  or owner change, on the way in or back, follows a link. A rollback that removes Seriatim first gives every file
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

**Logs.** launchd doesn't rotate, and copy-and-truncate loses what is written between the two
steps. So each service's plist runs `logpipe.py` (with the installed Python, as the job's account), which
starts the service as its child with stdout and stderr on a pipe, and is the only writer of the
log. Between two writes, when the log passes 10 MB, it renames it and opens a new one, keeping
five files in all: the log and four older ones. It rotates between whole lines, so a record is in
one file; a line longer than twice the limit doesn't stop rotation. It forwards `SIGTERM` to the child and exits with the child's status, so `KeepAlive`
behaves as without it. **Decided,** because the writer is then the rotator, and nothing runs
as root in a directory a service account owns. The sidecar's listener is a child of the node
job's process, which the owner item accepts.

The guard's and maintenance's plists run as root, so no installed file is read before it passes
§2's rule. Each plist holds the same startup step, run by `/bin/bash -c`, which uses only the
system's tools: `/usr`, `/usr/local`, `/usr/local/seriatim` and everything under `scripts` must
pass the rule, and the scripts the two jobs run (`root-job.sh`, `lib.sh`, `guard.sh`,
`check-local-only.sh`, `journal.sh`, `maintenance.sh`, `update-models.sh`) must each be a file
that isn't empty. Only then does it run
`root-job.sh`. If not, it runs nothing
installed, unloads the node job, says so in the system log and exits. **Decided** to keep this
step in the plist, because launchd loads a root plist only if root alone can write it, and an
installed script can't vouch for itself.

`root-job.sh` starts the job's script under the system's bash, with no installed program before
it and no `logpipe.py`. It uses the job's log only if root alone can write the log and every
directory above it, and the log is a regular file or not there yet. It then rotates a log that
has passed 10 MB, keeping five files, and appends the script's output to it. Otherwise it says so
in the system log and runs the script without the log. **Decided,** because each root job runs
once at a time and ends, so it needs no long-running writer, and then neither a log nor an
interpreter can keep the guard from checking the sidecar. `logpipe.py` itself, which the services
use, writes only a regular file and drops the data for anything else.

## 4. The firewall and the guard

The application firewall filters by program, not by port or source address, so it can't do
#195's rule. **Decided:** the packet filter (`pf`) does it, in the anchor
`com.apple/000.seriatim`, which the stock `/etc/pf.conf` already includes, so that file is
never edited. **Decided:** `000`, so it is evaluated before the system's own anchors. The
rules, in this order, all `quick`:

```
pass in quick on lo0 proto tcp to any port 11434
pass in quick proto tcp from <gateway address> to any port 11434
block return in quick proto tcp to any port 11434
block return in quick on ! lo0 proto tcp to any port <ollama port>
```

The second line is repeated for each gateway address; an IPv4-mapped one is written as its IPv4
address, as the sidecar reads it (§4.3). Every rule is inbound, so the node's own connections to
other machines aren't touched.

The node's exposure check reaches its own addresses over `lo0`, so the last rule doesn't hide an
exposed Ollama from it. The installer also adds the application-firewall entry REQ-58 names
for the sidecar's Python, so a node with that firewall on isn't blocked.

### 4.1 The effective policy

Rules that are loaded aren't necessarily rules that apply. One function in `lib.sh`,
`policy_holds`, decides it, and the guard, the installer and the local-only check all call that
one function, from the same root-only copy (§2). It holds only if all of these do:

1. `pf` is enabled;
2. the main ruleset has the line `anchor "com.apple/*" all`, exactly: no direction,
   interface, protocol, address family, source, destination or other qualifier;
3. no interface but `lo0` is skipped (`pfctl -s Interfaces -vv`);
4. nothing evaluated before our anchor (the main ruleset above that line, with its anchors, and
   the anchors under `com.apple` that sort before ours, with theirs) has a `quick` `pass` that
   could match inbound TCP to either port. A rule could match unless it is `out` only, names
   another protocol, or names destination ports without either. A `pass` in an anchor that is
   itself called `quick` counts as `quick`. No translation rule (`pfctl -s nat`, anchors
   included) has an `rdr pass` that could reach either port, or a `binat pass` for TCP (it names
   no port), since both skip the filter rules. Ports are read from the destination clause only.
   Nor may anything evaluated before our anchor have a `quick` `block` that could match inbound
   TCP to the sidecar's port, by the same test: it would shut the gateway out;
5. our anchor holds exactly the expected rules.

A command that fails, or a line it can't parse, means it doesn't hold.

### 4.2 The guard

**The guard** is the only thing that loads the sidecar outside an installer run. Each run, under
the journal's lock:

1. If the install isn't committed (§5), never start the sidecar; if its job is loaded
   nonetheless (a rollback left a step pending), still do steps 2 and 3, and never step 4.
2. **Hold our own `pf` reference,** whether or not `pf` was already on: if the token in
   `/usr/local/etc/seriatim/pf.token` (root, 0600) isn't listed by `pfctl -s References`, run
   `pfctl -E` and store the new token. Another program releasing its reference then can't turn
   `pf` off. A run that finds its token listed takes no second one.
   A run that can't hold it stops the node job and leaves it off.
3. If `policy_holds` fails, first `bootout` the node job and confirm its processes are gone, so
   no listener or open connection outlives the policy; log at error; then load the anchor's
   rules and check again.
4. Only if `policy_holds`, and the node job isn't loaded, `bootstrap` it.

So the sidecar never listens before the restriction holds, after a boot included, and stops
when a run finds that it no longer does. A fault the guard can't repair (a skipped interface, an
earlier rule) leaves the sidecar off.

A sidecar process that outlived its job counts as a loaded job for steps 1 to 3. A job is gone only
when `launchctl` says it has no such service, not when the query fails. The guard reads Ollama's
port only from `127.0.0.1:<port>`, the form the installer writes, and stops the sidecar for
any other. While the Ollama job runs, its process must have the same `OLLAMA_HOST`: launchd keeps
the definition it loaded, so an edited plist can name a port nothing serves. If they differ, or
the process's environment can't be read, the guard stops the sidecar and leaves the anchor as it
is. A loaded Ollama job with no process can't be asked: an anchor that already holds the policy
stands, but the guard loads no new one until the job runs.

**Every doubt ends at the stop.** Each file a run reads (the node plist, the deploy config,
Ollama's plist, the `pf` token, the journals and their lock, the maintenance summary) is opened
only if it is a regular file that root alone can write, as is every directory above it, and for
the journals as §2 already asks. Anything else, a pipe or a directory included, is a file that
can't be read: nothing waits on it, and each such failure takes the path its read error takes.
A token path that is neither such a file nor absent takes no new reference, so none goes
unrecorded, and the sidecar stops. Stopping it reads no file.

A run stops the sidecar at most once, whatever it finds wrong. Once the job is gone, the guard
sends `SIGTERM` to each sidecar left that is its own, and `SIGKILL` if one is still there after
70 s, as launchd would. **Decided:** the account says whose a process is, not
a file it has open or maps: only the sidecar runs under `_seriatim-node` while the guard holds
the lock. So the guard signals each sidecar left as that account, never as root, and the kernel
refuses its signal to any other account's process. A lookalike of another account is left alone,
the processes count as not confirmed gone, and nothing is loaded. The guard repairs the policy either way.

### 4.3 The sidecar's own source check

Between a flush and the guard's next run, up to 60 s, `pf` restricts nothing. So the sidecar
checks too (REQ-15a). `SERIATIM_NODE_ALLOWED_PEERS` (`allowed_peers` in `node.toml`) is set by
the installer to the gateway addresses. When it is set, a connection whose socket peer is
neither loopback nor listed is refused before authentication or any body read, with 403
`PEER_NOT_ALLOWED` and a `peer_refused` log event that carries no address, and uvicorn's
proxy headers are off so a header can't name the peer. S6-8 adds `PEER_NOT_ALLOWED` (403, not
retryable, replay safe) to ADR-001 §5.4, the contract and the code together. So the sidecar serves no one else, with
or without `pf`. **Decided** over a shorter guard interval, which only narrows the gap. Unset,
nothing changes (Windows, the PPE).

## 5. The installer and going back

```
install.sh --tag vX.Y.Z[-rc.N] --keys-file <file> --gateway-address <address[,…]>
           --direct-users-moved (--ollama-models <dir> | --new-model-store)
           [--ollama-dir <dir>] [--ollama-port <n>] --gh-token-stdin
```

Phase 1 is TD-slice-5 §4's, with these changes:

- Phase 1 changes nothing that serves and no app. Require root, Apple Silicon
  (`hw.optional.arm64` is 1), the toolchain's `git` (§2), and every path of §2 to pass its rule. Refuse if `pf.conf` doesn't include `com.apple/*`, or if the chosen Ollama
  port is held by a process that isn't Ollama (one node already runs a proxy on 11435).
- Create the accounts and directories, then run `seriatim-node init-state` as
  `_seriatim-node` (REQ-12b, REQ-19a).
- On an installed node, only `staged` is written.

Phase 2 (#195's order):

1. Refuse a running Ollama that couldn't be started again (§2). On an installed node, `bootout`
   the guard first, then the node, Ollama and maintenance jobs.
2. Rename each `Ollama.app` and rename it back (§2). Then stop it and any other Ollama server,
   archive and remove the app, and disable other auto-starts.
3. Start `org.seriatim.ollama` and require `/api/version` on its loopback port.
4. **Require Metal** (§6).
5. Take our `pf` reference, load the rules and require `policy_holds` (§4). Nothing listens on
   11434 for the network yet.
6. Install and load the guard, which starts nothing while the journal is unfinished. Install
   the maintenance plist **disabled** (`launchctl disable`).
7. Require `policy_holds` again, `bootstrap` the node job, run the local-only check, and only
   if it passes commit: mark the journal complete, with the time (one atomic replace). Then
   enable and load the maintenance job.

A run interrupted between the commit and that last step is finished by the guard: on a
committed install it enables and loads the maintenance job if it isn't loaded.

**The journal** is `journal.sh`: one `<n>.json` per run, each entry pending, undone or kept.

- **Decided:** its lock is an `flock` on a file in the journal directory, held by the shell's
  file descriptor, so a run that dies or a reboot releases it. macOS has no `flock` command, so
  the installed Python takes it.
- **Decided:** a rollback marks the journal unfinished before its first undo, so one that has
  begun to go back is never read as committed. It records that it is going back, and from then
  on takes no new entry and cannot be committed. The install is committed only while no
  journal is unfinished and one is complete.
- **Decided:** a journal whose status, entry states and rollback mark no run could have written
  (a complete one that is going back, a rolled-back one with a pending entry) is refused as
  unreadable, so it is never read as committed.

**The policy outlives the sidecar.** The anchor flush, the release of our reference and the
guard's removal happen only once the sidecar's processes are confirmed gone. If they aren't,
those three stay pending, and the guard is loaded again to keep the policy.

**A half-done install leaves the node serving as before.** The journal is written before each
change, and any failure from the first one on undoes them in reverse, as TD-slice-5 §5: stop
the guard, then the sidecar, and confirm its processes are gone **before** the anchor is flushed; remove our
jobs, the application-firewall entry and our `pf` reference (`pfctl -X` with the token in
`pf.token`, and no other);
restore `Ollama.app` (§2); re-enable other auto-starts; remove our ACL entries; and start
each old server again as recorded: the app as its user
(`launchctl asuser <uid> sudo -u <user> open <restored app's full path>`), never as root, and a
launchd job by `bootstrap` in its own domain, then `kickstart`. Each must answer `/api/version` at its recorded address and port,
or the entry stays pending. A failed upgrade restores the previous version and keeps the guards.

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
bounded at 600 s, and the request sets `keep_alive` to 5 minutes, so the model is still
resident when `/api/ps` is read, whatever the node's setting. It passes when the model is
listed and `size_vram` is above 0: Ollama uses the GPU. A partial placement (`size_vram` below
`size`) passes with a warning that gives both figures. **Decided,** because this step proves
that Metal works under a daemon, not that a model fits. A `--test-model`
that isn't a local completion model fails. With no such model in the store (a new store, or
embedding models only), there is nothing to load: the installer says `Metal: not tested` and
goes on. The node is still outside the gateway (§11), and isn't added until Metal is proved
(§11 steps 3 and 4).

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
tests that (§11 step 4), before the node is added to the gateway. If Metal works only with a user logged in, the node can't serve
unattended: it is rolled back, never enabled, and the result goes on #42 for the maintainer.

**The result** (all three, with the macOS version) is recorded in this section by a docs PR
after the manual run.

## 7. The local-only check

The item ids and line format are TD-slice-5 §6's. What each means here:

| item | passes when |
|---|---|
| bind | as there, read with `lsof` |
| owner | every listener on 11434 is the `org.seriatim.node` job's process or its child, and one is not on loopback |
| single | exactly one sidecar runs |
| autostart | no `Ollama.app` in any `Applications`, none running, no enabled launchd job but ours runs `ollama`, and no plist on disk (§2's scan, over the users present now) would start it |
| environment | the Ollama plist sets `OLLAMA_HOST` (loopback) and `OLLAMA_NUM_PARALLEL=1`, and the job started after the plist last changed |
| copies | as there |
| order | `N/A` |
| service | `SERIATIM_NODE_OLLAMA_SERVICE` is `org.seriatim.ollama` |
| firewall | `policy_holds` (§4.1) for the deploy config's gateway addresses; our `pf` reference is listed; the guard is loaded; the running sidecar's allowed peers are those addresses (below) |
| metrics | as there; `node_exporter`'s directory is read from its process arguments |
| exposure | as there |

**The running sidecar's allowed peers** are judged from what it started with, not only from the
file on disk, since a variable wins over the file and settings are read once. All of these:
`node.toml`'s `allowed_peers` is the gateway addresses; neither the node plist nor the running
process's environment sets `SERIATIM_NODE_ALLOWED_PEERS`; that environment's
`SERIATIM_NODE_CONFIG` names that `node.toml`; and the process started strictly later than both
the modification time and the change time (`ctime`) of `node.toml` and of its plist, so a file
moved or copied into place with an old time still counts as a change.

Anything a command can't answer is a `FAIL`.

**Details fixed by the code (S6-2).**

- The check reads `gateway_addresses` and `admin_key` from
  `/usr/local/etc/seriatim/seriatim-deploy.json`.
- **Decided:** the sidecar's Python is the venv's, named by the node plist's program arguments just before
  `-m seriatim_node`, read with `/usr/libexec/PlistBuddy`. So it never picks between installed
  versions. It is run only if it is under `/usr/local/seriatim`, and it, every parent and what a
  link leads to meet §2's rule for what root may run. Only the program may be a link.
- **Decided:** the launcher is not enough, because isolated mode still runs the installation's
  own start-up files. So before it runs any Python, everything under
  `/usr/local/seriatim/venv` and `/usr/local/seriatim/python` must be owned by root, with no
  write bit for group or other and no ACL that lets anyone else write, and every link there must
  lead to a path under one of the two. The node plist, which names that Python and its
  environment, and every directory above it must be root's alone too, none of them a link.
- **Decided:** root never runs the venv's Python. It runs the pinned Python under
  `/usr/local/seriatim/python` that the venv's launcher links to, with `-I -S`, so no venv,
  site or `.pth` file is read. That Python must have its library beside it
  (`lib/python3.N/os.py` and `lib-dynload`), and no `._pth`, `pyvenv.cfg` or `pybuilddir.txt`
  in its directory or one level down, so CPython can't take its library from elsewhere. CPython
  also prefers a zipped library, `lib/python3N.zip`, beside the program or in any directory
  above it, so none may exist, and each such `lib` that exists must be root's alone. The
  script unsets `PYTHONEXECUTABLE` and `__PYVENV_LAUNCHER__`, which isolated mode honours.
  `show-config` needs the venv's packages, so it runs as `_seriatim-node`. A launcher that is
  a copy rather than a link is refused. The libraries the pinned binary itself links to rest
  on its pinned checksum.
- `policy_holds PYTHON OLLAMA_PORT GATEWAY...` prints why it fails, with no address.
  **Decided:** it compares the anchor's rules with what `pfctl -n -v -f -` prints for the
  expected ones, so the comparison doesn't depend on how `pfctl` writes a rule. The main
  ruleset and anchor lines it skips as not filtering are `scrub`, `scrub-anchor` and
  `dummynet-anchor`; any other line but `pass`, `block` or `anchor` can't be parsed.
- A serving sidecar is a process whose command ends in `-m seriatim_node` or `seriatim-node`;
  `logpipe.py`, which carries its child's command line, is not one.
- The job started after a file changed when its `ps` start time, read in UTC and to the second,
  is later than both the file's modification and change times.
- A running process's environment is read from the kernel's record of it (`sysctl
  KERN_PROCARGS2`), **not** from `ps eww`, which joins the arguments and the entries into one
  line. A record with no environment fails the item.
- `lsof`'s listener list is used only if it finished: exit 0, or 1 with no records.
- `pf`'s reference is held when the token column of `pfctl -s References` has our token. A row
  the check can't read fails the item.
- The users scanned are every account in the account database, wherever its home is, plus each
  directory in `/Users`.
- **Decided:** `exposure` opens its own connection, finds with `lsof` that the process at the
  far end is in the sidecar job's tree, and only then writes the admin key to it, as on Windows.
  The key is on no command line.
- launchd keeps the definition it loaded at `bootstrap`, so `environment` and `copies` also
  require the running job's environment to be its plist's: every value of the plist,
  and no `SERIATIM_NODE_*`, `OLLAMA_*` or `CUDA_*` variable that the plist lacks. `service`
  requires the same of the sidecar, and that it started after its settings files changed.
- `autostart` reads the loaded jobs too, with `launchctl print`, in the system domain and each
  user's `gui` and `user` domains. Only `system/org.seriatim.ollama` is ours. A user domain that
  `launchctl` says doesn't exist (exit 112, 113 or 125) is skipped, as is a job gone since it
  was listed (113); any other failed read fails the item. So does a domain listing with no whole
  `services` block, and a job that shows no program or arguments. These codes and this output
  are confirmed on a real Mac only in the manual run (§11).
- `metrics` reads the exporter from the process whose executable is `node_exporter`, and needs
  its textfile collector on: not turned off, and turned on again if all defaults are off.
- An anchor that a rule calls and that can't be found means the policy doesn't hold.
- The script sets `PATH` to the system's directories.

## 8. Model update and weekly maintenance

As TD-slice-5 §7. `maintenance.sh` also verifies that the guard and node jobs are loaded, which
the check's firewall and owner items do. A node that slept through the calendar time runs the
job on waking (`StartCalendarInterval`); one that was off doesn't, so the guard starts it when
`last-maintenance.json` is over eight days old, or, if there is none yet, when the commit time
in the journal is. The guard starts overdue maintenance at most once a day, so a run that can't
write its summary isn't restarted every minute.

Both write under `/Library/Application Support/seriatim/logs/maintenance`, which only root may
be able to change, up to every parent. `maintenance.sh` keeps one `maintenance-<time>.log` for
each run and deletes those last written more than 30 days ago (the service logs are
`logpipe.py`'s to rotate). It checks the directory's existing ancestors before it creates what
is missing. It then replaces `last-maintenance.json` in one step, from a staging file of that
run's own, so of two runs at once the one that finishes last is published. It flushes that file
before the rename and the directory after it (`F_FULLFSYNC`, as the journal does), so a power
loss keeps a published summary. The file holds
`time` (UTC), `ok`, `models` (each `model` and its `result`) and `checks` (each `id` and its
`result`). The guard reads it from that path.

`update-models.sh` pulls as the node account. It passes the admin key on standard input, because
`sudo` logs its command line and any variable it keeps. Before each pull it checks that the
sidecar job, and nothing else, listens on 11434. The listener can change after that check, so
it also runs `seriatim-node pull --own-account-peer`: before a byte is written to a new
connection, `/usr/sbin/lsof` must show its other end as a socket of the node account, or the
pull fails. The key then goes to no other account's program. The check is a hook of the HTTP
client's own transport, so a pull that asks for it and brings its own transport is refused
before any request. It walks the model list in memory, with no file or pipe to feed the loop,
so a full disk can't make it skip the pulls and report success.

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
| MC3 | autostart: an app in either `Applications`, a running app and another job that runs `ollama` each fail, as does an enabled plist of a logged-out user |
| MC4 | environment, copies and service: each wrong or missing value and a stale job fail |
| MC5 | firewall: `pf` off, no `com.apple/*` or a qualified one, a skipped interface, a missing, extra, reordered or altered rule, an earlier `quick` pass (main ruleset or anchor), an unparsed line, an `rdr pass` to either port, a `pass` in a `quick` anchor, a `com.apple/*` line limited by address family, source or destination, an earlier `quick` block of the sidecar's port, a missing reference, an unloaded guard, a wrong `allowed_peers`, an overriding variable in the plist or the running process, a process older than `node.toml`, and a `node.toml` replaced after the start with an old modification time each fail |
| MC6 | metrics and exposure: a wrong directory fails, unset is `N/A`; anything but `local_only`, and no answer, fail |
| MC7 | an item that can't be read fails, the rest still run, and no address is printed |
| MJ1 | the journal is written before each change and undone in reverse; a failed entry stays pending, the others still run, and a retry does only the pending ones; two writers can't run at once |
| MG1 | the guard loads the rules before the node job; an uncommitted install never starts the sidecar, and keeps the rules while its job is loaded; every rule is inbound |
| MG2 | `logpipe.py` keeps five logs, loses no record written at rotation, forwards `SIGTERM` and exits with the child's status |
| MG3 | a failed `policy_holds` (each case of MC5's `pf` faults) boots the node out before any repair and starts it only once it holds; a fault the guard can't repair leaves it off |
| MG4 | with `pf` already enabled by another program the guard takes one reference; later runs take none; a stale token is replaced |
| MG5 | a committed install with no maintenance job gets it enabled and loaded; with no summary, it runs once the commit is over eight days old |
| NP1 | with `allowed_peers` set, an unlisted peer (IPv4, IPv6 and IPv4-mapped forms) is refused before authentication and body, whatever `X-Forwarded-For` says; loopback and listed peers are served; a refusal is 403 `PEER_NOT_ALLOWED` and logs `peer_refused` with no address; unset changes nothing; a bad entry exits 2 |
| MI1 | a good install does §5's steps in order; every file an installed plist names exists; `init-state` runs as the node account; the node job starts only after `policy_holds`, and not when it fails; the guard is loaded before the check; maintenance is installed disabled before the commit and enabled after it |
| MI2 | a failure in phase 1 changes nothing that serves |
| MI3 | a failure at each phase 2 step of a first install restores the app, auto-starts, ACLs, store file owners, jobs, the firewall entry and the `pf` reference; the anchor is not flushed, the reference not released and the guard not removed while a sidecar process is left; the app never starts as root; a logged-out user's auto-start is disabled or held, a `/Library/LaunchAgents` one is held, and each is restored; an archive that is short, unreadable or different keeps the original app; a standalone server run by a launchd job (no app) is started again and answers at its old address and port |
| MI4 | an unsafe path (owner, mode, ACL or link), a writable checkout parent included, a writable or missing toolchain, a failed verification, a checkout mismatch or a wrong pin stops before phase 2; the token is in no command line, file or log |
| MI5 | `--rollback` completes an unfinished journal; a failed step stays pending; `--all` restores the node; without `--not-in-gateway` it refuses |
| MI6 | the plists (`HOME` included), `node.toml`, modes and ACLs are §2's and §3's, with no ACL entry outside the store, and the settings loader accepts `node.toml` |
| MI7 | no `--direct-users-moved`, an open direct connection, a refused app rename or an unwritable store, a store with a parent the Ollama account can't search, or one holding a symbolic or hard link or another file system (no ACL is added anywhere), a port held by another program, a hand-started Ollama, the app's own binary included (nothing is stopped) or an Ollama without GPU memory (the test model chosen as §6 says; none listed or `size_vram` 0 fails, partial and full placement pass) refuses or rolls back before the sidecar starts |
| MI10 | an interruption after the first app rename, or between the archive and the removal, is undone by a rerun or `--rollback`; a destination directory replaced or turned into a link publishes nothing and stays pending, and a user's app and held plist are removed and restored as that user; `/Applications` is published by one exclusive rename; an Ollama copy that is unsigned, altered or signed by another team is refused before it starts |
| MI11 | the README gives §11's toolchain check, parent check, clone, full-ref checkout, file check and commit check, in that order, before its first `sudo` of a checkout script; its commit check, run with a stubbed `git` that reports another commit or fails, prints `STOP` and not `commit matches` |
| MI8 | an upgrade from a running managed install (`ollama serve` a child of `logpipe.py` under `org.seriatim.ollama`) passes §2's running-server check, neither journals nor disables that job as a legacy one, and succeeds; a hand-started server on the same node, or a job whose plist differs from the recorded one, is refused with nothing stopped; a failed upgrade changes no live file before the jobs stop, restores each one, and leaves the guards |
| MI9 | `requirements.txt` matches `uv.lock` |
| MU1 | each listed model is pulled once through the sidecar; the key is not on a command line |
| MU2 | a failed pull still runs the others and the check, and exits non-zero |
| MU3 | maintenance writes the summary, rotates only old logs, and exits non-zero on any failure |

## 10. PR split

Each is filed as its own issue when this TD merges. Each leaves `main` releasable: no script
is a complete installer until S6-6, and until then `install.sh` exits non-zero after phase 1.
A PR that turns out over 15 files or 150 KB is split again. `maintenance.sh` and
`update-models.sh` land before cut-over (S6-7 before S6-6), so no release can register a job
whose script it doesn't ship; phase 1 also refuses a checkout that lacks any file a plist
names.

| PR | content | acceptance | files, diff (estimate) |
|---|---|---|---|
| S6-1 | bats in CI, `bats_td.py`, `td-test-ids` reading it (a gate change: the maintainer approves), `lib.sh`, REQ-63, §7.9, `docs/CI-CD.md` | BT1, and a deliberately failing bats test turns `test` red | 10, 40 KB |
| S6-2 | `check-local-only.sh`, `policy_holds` in `lib.sh` | MC1–MC7 | 4, 60 KB |
| S6-3 | `journal.sh`: entries, lock, undo in reverse, pending entries | MJ1 | 3, 30 KB |
| S6-4 | `guard.sh`, `root-job.sh`, `logpipe.py`, the `pf` rules, the plists, the pins | MG1–MG5 | 14, 80 KB |
| S6-8 | the sidecar's source check (REQ-15a), `PEER_NOT_ALLOWED` in ADR-001 and the contract; before S6-6 | NP1 | 8, 35 KB |
| S6-5 | `install.sh` phase 1, `requirements.txt`, ADR-001 T14's row for the pinned downloads | MI2, MI4, MI9 | 5, 70 KB |
| S6-6 | `install.sh` phase 2, upgrade and `--rollback` | MI1, MI3, MI5–MI8, MI10 | 4, 120 KB |
| S6-7 | `update-models.sh`, `maintenance.sh`; before S6-6 | MU1–MU3 | 3, 30 KB |
| S6-9 | `measure-cancel.sh`, the README; `Enforced: yes`; after S6-6 | MI11 and the PR's own gates | 4, 25 KB |

## 11. The manual node run

The maintainer, or the maintainer's session, runs this. The worker never touches a real node.

**Before:** a tag that contains S6-9; the node's direct users have moved to the gateway
(#195); the node is **removed from the gateway's configuration**, and stays out until step 8;
the node is idle.

Check the toolchain that will clone (§2). The first command must show `root` as owner and no
group or other write, and no ACL entry, on each, and the second must print nothing:

```
ls -lde /Library /Library/Developer /Library/Developer/CommandLineTools
sudo /usr/bin/find /Library/Developer/CommandLineTools ! -type l \( ! -user root -o -perm -020 -o -perm -002 -o -acl \) -print
sudo /usr/bin/find /Library/Developer/CommandLineTools -type l -exec /bin/ls -l {} +
```

The third command lists the toolchain's links: each target must stay inside `CommandLineTools`.

Check where the checkout will go, **before anything is cloned there**. Every line must show a
directory (`d`, not a link `l`) owned by `root`, with no group or other write and no ACL entry:

```
ls -lde / /usr /usr/local
sudo /bin/mkdir -p -m 755 /usr/local/seriatim-src
ls -lde /usr/local/seriatim-src
```

If the first command fails that test, stop: don't run the other two. If the last one fails it,
stop: don't clone.

Clone the canonical repository, then check out the tag by its full name. `git clone --branch
<tag>` isn't used: it takes a branch of that name before the tag.

```
sudo /usr/bin/env -i HOME=/var/root PATH=/usr/bin:/bin GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 /Library/Developer/CommandLineTools/usr/bin/git -C / clone --no-checkout https://github.com/thurlow-research/seriatim.git /usr/local/seriatim-src/<tag>
sudo /usr/bin/env -i HOME=/var/root PATH=/usr/bin:/bin GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 /Library/Developer/CommandLineTools/usr/bin/git -C /usr/local/seriatim-src/<tag> checkout --detach 'refs/tags/<tag>^{commit}'
```

**Before running anything from it,** both commands must have succeeded, and this must print
nothing (the repository holds no symbolic link):

```
sudo /usr/bin/find /usr/local/seriatim-src/<tag> \( ! -user root -o -perm -020 -o -perm -002 -o -acl -o -type l \) -print
```

If a command failed, or anything is printed, stop: run no script from that directory.

Then check the commit. Ask the canonical repository, not the checkout, what the tag points to:

```
/usr/bin/env -i PATH=/usr/bin:/bin GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 /Library/Developer/CommandLineTools/usr/bin/git -C / ls-remote https://github.com/thurlow-research/seriatim.git 'refs/tags/<tag>' 'refs/tags/<tag>^{}'
```

`<commit>` is the 40 characters on the line ending `^{}`, or on the only line if there is none.
This must print `commit matches`:

```
test "$(sudo /usr/bin/env -i HOME=/var/root PATH=/usr/bin:/bin GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 /Library/Developer/CommandLineTools/usr/bin/git -C /usr/local/seriatim-src/<tag> rev-parse HEAD)" = <commit> && echo 'commit matches' || echo STOP
```

On `STOP`, or if `ls-remote` printed nothing, run no script from that directory. Otherwise run
from the checkout. The README repeats all of §11's checks before the installer.

```
cd /usr/local/seriatim-src/<tag>
```

`S` stands for `/usr/local/seriatim/scripts`.

1. `gh auth token | sudo ./deploy/macos/install.sh --tag <tag> --keys-file <file> --gateway-address <address> --direct-users-moved --ollama-models <dir> --gh-token-stdin`.
   Its output includes the Metal line (§6).
2. `sudo $S/check-local-only.sh`
3. If step 1 said `Metal: not tested`: the deploy config lists a model; `sudo $S/maintenance.sh`
   pulls it.
4. **Metal with no one logged in:** reboot and don't log in at the console. (With FileVault on,
   unlocking logs a user in: log out to the login window, then
   `sudo launchctl kickstart -k system/org.seriatim.ollama`.) Over SSH, send one generation to
   the sidecar on loopback, and record `who` (no console user) and, while the model is loaded,
   `size` and `size_vram` from `/api/ps` on Ollama's port; `size_vram` must be above 0. **If it
   fails, run step 11's rollback and stop: the node is not enabled.** Then log in and repeat
   step 2.
5. **Probe from the gateway's host** as TD-slice-5 §11 step 3, `offline` and `online` included.
   Record `capacity`'s `basis`, and what `ollama ps` shows while the model is loaded.
6. From a machine that is not the gateway, try both ports. Both connections must fail.
7. **Fault injection, still outside the gateway:** flush the anchor
   (`sudo pfctl -a com.apple/000.seriatim -F rules`) and at once send a request with no key to
   the sidecar from a machine that is not the gateway. It passes only on 403
   `PEER_NOT_ALLOWED`, with the sidecar's `peer_refused` event earlier than the guard's log of
   reloading the rules. A refused connection or a later time means the check wasn't exercised:
   repeat the step. Any other answer, a 401 included, is a failure: the request got past the
   source check. Then wait 90 s and repeat steps 2 and 6.
8. **Enable the node** in the gateway, as TD-slice-5 §11 step 4.
9. `sudo $S/maintenance.sh`
10. **Take the node out and drain it:**
    1. Remove it from the configuration of the gateway in service, and confirm there that the
       new configuration is active (a rejected file keeps the old routes; a Seriatim gateway
       with `/seriatim/nodes` shows both).
    2. Switch the sidecar offline (`POST /seriatim/admin/offline`, with the admin key), so a
       request routed late is refused at the node.
    3. Wait until every slot in its `/seriatim/status` is `free`, and no pull or other ungated
       request of yours is still running.

    Then reboot and log in. The switch survives a restart: switch the node online
    (`POST /seriatim/admin/online`), and repeat step 2 and step 5's generation. Confirm no
    `Ollama.app` started.
11. Pull one more model, so that the service has written to the store. The node is still out of
    the gateway; after the pull, do step 10's parts 2 and 3 again. Run `sudo ./deploy/macos/install.sh --rollback --all --not-in-gateway`, confirm
    Ollama answers as before and its app can list and remove that model, then repeat steps 1 to 8.
12. `sudo $S/measure-cancel.sh`

**Paste on #42:** the output of steps 1, 2, 3, 7, 9, 10, 11 and 12; step 4's four readings;
`capacity`'s `source`, `basis` and memory figures; the evidence of each request; step 6's two
results and step 7's; the macOS version; and #195's metrics checks. Remove every header, key,
key hash and id, host name, address, user name and path under a user's directory first.

**Not verified until this run:** Metal under a daemon; that removing the app stops its login
item, and which TCC permission it needs; Ollama's Team ID and signing of each file; how `pfctl` prints
and evaluates anchors, translation rules, skipped interfaces and references on the macOS version in use; and that the stock `pf.conf`'s
`com.apple/*` anchor survives it.
