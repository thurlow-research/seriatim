# TD — Slice 5: deploying the sidecar on a Windows node

**Status:** draft; Revision 4. **SPEC changes in the same PR:** REQ-19a (how `init-state` runs on
Windows), REQ-53 (Ollama's port is the configured one; what the firewall must hold) and REQ-57
(residency settings, service accounts, the gateway-only rule, going back, upgrade). **Date:** 2026-12-31. The design for ADR-001 §10's S5 row
(issue #41, part of #31): SPEC REQ-53, REQ-54, REQ-54a, REQ-55 and REQ-57, for Windows.

Enforced: no

(The `td-test-ids` check, SPEC REQ-63, reads this line. The last code PR in §10 sets it to
`yes`.)

Every choice the SPEC and the ADR leave open is recorded as "Decided: X, because Y". The
maintainer can overrule any of them by replying on the PR. No host name or address appears
here: a node's own values live only in files on that node.

## 0. Scope

**In S5:** the installer, the two WinSW services, the local-only check, the model update
through the sidecar, the weekly task, going back, and the manual node run.

**Not in S5:** macOS (S6); the release follower; installing or upgrading Ollama (REQ-56);
installing or changing `windows_exporter` (REQ-67); any change on the gateway.

## 1. Files

| file | what it is |
|---|---|
| `node/seriatim_node/pull.py` | the one pull-and-verify implementation (REQ-54a), with `seriatim-node pull` |
| `node/seriatim_node/app.py` | `main` dispatches `pull` and `show-config`; it is the entry point of both the installed `seriatim-node` command and `python -m seriatim_node` |
| `deploy/windows/common.psm1` | logging, the deploy config, and one wrapper for each system call |
| `deploy/windows/install.ps1` | install, upgrade and `-Rollback` |
| `deploy/windows/seriatim-ollama.xml`, `seriatim-node.xml` | WinSW templates |
| `deploy/windows/start-service.ps1` | what each service launches: it records the files the service reads (§6) and runs the program |
| `deploy/windows/winsw.sha256` | the pinned WinSW version, URL and SHA-256 |
| `deploy/windows/requirements.txt` | the sidecar's dependencies with hashes, exported from `uv.lock` |
| `deploy/windows/check-local-only.ps1` | REQ-53 |
| `deploy/windows/task-probe.ps1` | writes a marker, so the installer can prove a SYSTEM task can run a script (§4) |
| `deploy/windows/update-models.ps1`, `maintenance.ps1` | REQ-54, REQ-55 |
| `deploy/windows/README.md` | the operator's steps |
| `tests/deploy/windows/*.Tests.ps1` | Pester |

**Details fixed by the code (S5-4a).** **Decided:** the pin is WinSW's self-contained x64
build, because it needs no .NET runtime on the node; `winsw.sha256` is one line, the SHA-256,
the version and the URL. WinSW v2.15.0 has no prestart hook (its configuration reference and
release notes name none), so §6's step can't be a hook. **Decided:** S5-4b's templates run each
service through a start script, which records the files, fails the start if it can't, and then
runs the program, because the only releases with a hook are 3.0 alphas. `task-probe.ps1` takes
the marker's path as `-Marker`.
**Decided:** each template's executable is Windows PowerShell running `start-service.ps1`, and
the program it runs is the XML's `SERIATIM_PROGRAM` variable, which `check-local-only.ps1` also
reads for `show-config`. A dependency change in `uv.lock` fails WI9 until `requirements.txt` is exported again:
`uv export --frozen --package seriatim-node --no-dev --no-emit-workspace --no-header
--format requirements-txt --output-file deploy/windows/requirements.txt`.

**Decided:** the scripts run on Windows PowerShell 5.1, because every Windows node has it and
nothing has to be installed to run them.

**Decided:** REQ-54a's module lives in `seriatim_node`, and the gateway will depend on that
package for it, because a third package for one module adds a release artifact and nothing
else.

## 2. What is installed where

| path | content | who may write | who may read |
|---|---|---|---|
| `%ProgramFiles%\seriatim\venv\<version>` | the sidecar | Administrators | users |
| `%ProgramFiles%\seriatim\ollama\<version>` | a copy of Ollama's program directory | Administrators | users |
| `%ProgramFiles%\seriatim\winsw` | the WinSW executables and XML | Administrators | users |
| `%ProgramFiles%\seriatim\scripts` | the scripts | Administrators | users |
| `%ProgramFiles%\seriatim\staged` | the next run's scripts, configs and XML; its copy of the deploy config is protected like the live one | Administrators | users |
| `%ProgramFiles%\seriatim\scripts\seriatim-deploy.json` | the scripts' config and admin key | Administrators, SYSTEM | Administrators, SYSTEM |
| `%ProgramData%\seriatim` | the root of the four rows below | Administrators | users |
| `%ProgramData%\seriatim\run` | the sidecar's singleton lock (REQ-12b) | the node service, Administrators | the same |
| `%ProgramData%\seriatim\node.toml` | the sidecar's config (key hashes only) | Administrators | the node service |
| `%ProgramData%\seriatim\state` | admin state (REQ-19a) | the node service, Administrators | the same |
| `%ProgramData%\seriatim\logs\<service>` | service and script logs | that service, Administrators | the same |
| `%ProgramData%\seriatim\journal\<n>.json` | one journal per run: what to undo (§5) | Administrators, SYSTEM | Administrators, SYSTEM |

- **The `%ProgramData%\seriatim` root is made safe first.** Any user can create folders in
  `%ProgramData%`, so the installer sets the owner to Administrators and replaces the
  inherited permissions. A root that doesn't exist is created with those permissions in one
  call, and a create that finds it already there counts as existing.
- **An existing root is checked before anything in it is read,** by an install and by
  `-Rollback`: the root, the journal directory and each journal must be ordinary objects (no
  reparse point), owned by Administrators or SYSTEM, with no one else allowed to write, delete
  or change permissions. Anything else, or a root with no journal of ours, is refused with
  nothing changed, because a planted journal would steer an elevated `-Rollback`.
- **`seriatim-deploy.json` holds a plaintext key,** so inheritance is off on it and the file is
  created with its ACL (never restricted afterwards, which would leave an earlier handle open):
  Administrators and SYSTEM only. `node.toml` is created the same way.
- **Nothing that anyone but an administrator can write is ever run by SYSTEM or an
  administrator.** The weekly task runs as SYSTEM, so its scripts, its Python and its config
  are writable by Administrators only.
- **So is the checkout the installer runs from.** The operator clones the tag, in an elevated
  session, under `%ProgramFiles%`. In every mode, `-Rollback` included, `install.ps1` refuses
  a checkout that is anywhere else, or in which anything (`.git` included) is a reparse point,
  is owned by anyone but Administrators, SYSTEM or TrustedInstaller, or can be written by
  anyone else. The same holds for every directory above it, up to `%ProgramFiles%`, so no one
  can swap the checkout. **Decided,** because an elevated script is only as trusted as the
  files it runs from.
- **The checkout is a self-contained clone,** so that Git takes no repository data or
  configuration from elsewhere. Before the first Git command, `install.ps1` refuses a `.git` that is not a repository
  directory (a linked worktree has a file), a `.git\commondir` or
  `.git\objects\info\alternates`, and a repository config that includes another file. It names
  `--git-dir` and `--work-tree` to every Git command, so Git can't find a repository above the
  checkout. Every Git command also sets `core.attributesFile` and `core.excludesFile` to `NUL`,
  because Git reads the user's own files for those even without a global config, and
  `core.fsmonitor` to `false`. Git's system config is still read: it belongs to the protected
  Git install.
- **And so are the programs.** `git`, `gh` and the base Python (which a venv still loads its
  libraries from) must be machine installs under `%ProgramFiles%` that pass the same checks,
  and are run by absolute path. The installer's `git` calls ignore the user's configuration
  (`GIT_CONFIG_GLOBAL=NUL`), which can name programs to run.
- **Services run as the virtual accounts** `NT SERVICE\seriatim-ollama` and
  `NT SERVICE\seriatim-node`, set with `sc.exe config` after WinSW installs them.
  **Decided,** because they need no password and hold no other access.
- **Ollama is copied.** Its usual install is inside one user's profile, which a service
  account can't run, and which that user can change. **Decided:** the installer copies that
  program directory to `%ProgramFiles%\seriatim\ollama\<version>` and runs the copy. An
  Ollama upgrade (REQ-56) is then a deliberate re-run of the installer, never the tray
  app's updater. Without `-OllamaDir` it is the directory of the running `ollama.exe`; the
  installer stops if there is none, or more than one.
- **Models stay where they are.** `-OllamaModels <dir>` names the existing directory, and the
  installer grants the Ollama service modify rights on it, inherited. It is required, unless
  `-NewModelStore` asks for an empty store at `%ProgramData%\seriatim\models`. **Decided,**
  because a silent default would leave a moved node with no models, and moving many gigabytes
  makes the install and going back slow and fragile.
- **Python** must be 3.12 or later, installed for all users and protected as above. If there
  is none, the installer stops and names the `winget install --scope machine` command; one that
  is writable by others is refused. **Decided:** the installer doesn't run `winget` itself,
  because `winget` is a per-user alias that the user can change, and nothing like that is run
  elevated.

## 3. The services

**`seriatim-ollama`** runs `ollama serve`. Its XML sets, explicitly (the note carried from
#277, so an Ollama upgrade can't change behaviour by changing a default):

| variable | value |
|---|---|
| `OLLAMA_HOST` | `127.0.0.1:<port>`, port 11435 unless `-OllamaPort` |
| `OLLAMA_NUM_PARALLEL` | `1` |
| `OLLAMA_MAX_LOADED_MODELS` | `3` |
| `OLLAMA_KEEP_ALIVE` | `5m` |
| `OLLAMA_MAX_QUEUE` | `4` |
| `OLLAMA_MODELS` | §2 |

**Decided:** 3 loaded models and 5 minutes are what Ollama does today on a one-GPU node, so
moving a node changes neither. 4 is small: the sidecar already sends one gated request at a
time. Each can be set in the deploy config.

`OLLAMA_CONTEXT_LENGTH`, `OLLAMA_KV_CACHE_TYPE`, `OLLAMA_FLASH_ATTENTION`,
`CUDA_VISIBLE_DEVICES` and `CUDA_DEVICE_ORDER` are written only when the deploy config gives
them, and then the sidecar's copy in `node.toml` is written from the same value.

**`seriatim-node`** depends on `seriatim-ollama`, runs the venv's Python with
`-m seriatim_node`, and sets `SERIATIM_NODE_CONFIG`. `node.toml` uses the loader's own keys,
which have no `SERIATIM_NODE_` prefix (it rejects any other key):

- `listen_host = "0.0.0.0"` (the default is loopback, which no gateway reaches) and
  `listen_port = 11434`;
- `ollama_url`, the loopback address at Ollama's port, and `ollama_service =
  "seriatim-ollama"`;
- `[[keys]]` and the copies of the Ollama settings (the metrics directory is set in the XML, §4):
  `ollama_context_length`, `ollama_kv_cache_type`, `ollama_flash_attention`,
  `cuda_visible_devices` and `cuda_device_order`;
- `capacity_probe = "cpu-only"` when the deploy config says so.

Both restart on failure, roll their logs by size in WinSW, and are not set to automatic until
the install's final check passes. **`seriatim-node` is also kept disabled until §6's firewall
item has passed** (§4, §5): Windows can't start a disabled service, not even by a recovery
restart that is already queued.

## 4. The installer

```
install.ps1 -Tag vX.Y.Z[-rc.N] -KeysFile <file> -GatewayAddress <address[,…]>
            -DirectUsersMoved (-OllamaModels <dir> | -NewModelStore)
            [-OllamaDir <dir>] [-OllamaPort <n>] [-DeployConfig <file>]
```

`-KeysFile` holds the key entries (id, scope, SHA-256) of the gateway and any other client, as
a JSON array of `{"id", "scope", "sha256"}`. **Decided:** JSON, because Windows PowerShell 5.1
reads no TOML. The id `node-scripts` is the installer's own.

`-DeployConfig <file>` gives the node's own settings (`models`, `ollama`, `maintenance`,
`capacity_probe`), as JSON; without it an installed node keeps what it has. **Decided:** a file,
because step 1 needs `cpu-only` before any installed config exists.
The installer also generates one `admin` key for the node's own scripts, puts its hash in
`node.toml`, and puts the key only in `seriatim-deploy.json`.

A module runs as soon as it is loaded. So before `install.ps1` loads `common.psm1` or
`journal.psm1`, its own inline code applies §2's rule to the two files, to itself, to its
directory and to each directory above it up to `%ProgramFiles%`, and refuses a script that
does not lie under `%ProgramFiles%`.

**Phase 1, prepare. Nothing that serves changes.** A failure here rolls back what was
journalled (§5), and the node serves as before.

One installer runs at a time: after step 1 it holds `%ProgramFiles%\seriatim-install.lock`
open until it ends. An existing `%ProgramFiles%\seriatim` must pass §2's checks, and on a node
with no completed install it must be empty, and `node.toml` absent. A new `%ProgramData%\seriatim`
is built beside its place with its first journal and renamed there.

1. Require an elevated session, `git` and `gh` (protected, §2), `gh` with a working login, and
   `nvidia-smi` or the deploy config's `cpu-only`. Refuse if Group Policy sets the execution policy to
   `Restricted` or `AllSigned`, which a command-line policy can't override. Check an existing
   root and journals (§2).
2. Require that this checkout is clean and its `HEAD` is the commit `-Tag` names on GitHub,
   so the scripts match the release.
3. Download the wheel and checksum list, and verify them as REQ-68a requires. Any failure
   stops the install.
4. Create the venv. Install `requirements.txt` with `--require-hashes --only-binary :all:`,
   then the wheel with `--no-deps`. **Decided:** wheels only, because the installer runs
   elevated, and building a source archive runs its build code and fetches a build backend
   that the hash list doesn't cover. A dependency with no wheel for the node's Python stops
   the install here. Neither `pip` call reads a configuration file (`PIP_CONFIG_FILE=nul`),
   which could install outside the venv, where the journal's undo doesn't reach.
5. Download WinSW and compare it with `winsw.sha256`. Write the scripts to `staged` from the
   Git objects of the commit step 2 verified (`git archive <commit>`), never by copying the
   working files (`requirements.txt` and `winsw.sha256` are read from that copy too, which is
   therefore made before step 3), and prove the unattended call from it: register a
   one-shot task as SYSTEM that runs `task-probe.ps1` as §7 runs a script, start it, require
   its marker within 60 s in a directory only administrators can write, and remove it.
6. Copy Ollama, write the XML files and configs, and register both services with WinSW,
   manual start (`seriatim-node` disabled), with their accounts and dependency. Then set the
   ACLs, run
   `seriatim-node init-state` (below), and set up metrics (below). **Decided:** registration
   comes first, because `NT SERVICE\<name>` doesn't resolve until the service exists.

   **On an installed node, step 6 changes no live file.** It writes the new scripts, configs and
   XML to `staged` only, registers nothing and skips `init-state`. After the services stop
   (step 8), the installer journals the full earlier content of each live file and then
   replaces it from `staged`. The journal's ACL covers the key the deploy config holds.
7. Require `-DirectUsersMoved` (#195: direct users move first). Also refuse, naming only a
   count, if a connection to 11434 is open, a half-closed one included, from an address that
   is neither this host nor the gateway. A link-local address is compared with its zone, and
   one without a zone counts as neither. And refuse if the firewall item (§6) could not pass after step 10, judged
   against the listeners the install will create (their program paths and service names are
   known now): a profile is off, allows inbound by default or excludes
   an interface; the Private profile doesn't say it applies local inbound allow rules (`True` or
   `NotConfigured`); the interface that routes to a
   gateway address is not on the Private profile; a Group Policy rule reaches either port; or
   a local rule reaches one and also admits something else (see step 10). Each is listed for
   the operator, and the script changes neither the profile nor such a rule. It also refuses a
   venv, new or kept, whose `pyvenv.cfg` names no `home` that holds `python.exe`.

**Phase 2, cut over (#195's order).** The installer never starts `seriatim-node` unless §6's
firewall item passes: on a first install, on an upgrade and on going back to an earlier
version.

8. On an installed node, first disable `seriatim-node`, set `seriatim-ollama` to manual start
   and disable the weekly task, and stop both services.
   Stop the Ollama tray app and its server. Remove its auto-start for every profile (Startup
   folder shortcut and `Run` value), keeping each in the journal.
9. Start `seriatim-ollama`. Require its `/api/version`, on its loopback port, to answer.
10. **Restrict the port before anything listens on it for the network.** Disable every
    existing inbound allow rule that reaches Ollama's port or 11434 (§6, WC8) and admits
    nothing else: its local ports are only those two, or its program is an `ollama.exe` or
    the venv's Python, or its service is one of ours. Then add one rule: TCP 11434, Private
    profile, remote address `-GatewayAddress` only. Then require §6's firewall item to pass
    against the listeners the install creates. **Decided:** the gateway's address is
    required, because #195 allows only the gateway.
11. Set `seriatim-node` to manual start, and start it. It takes port 11434.
12. Run the local-only check. Only if it passes, commit, in this order: register the weekly
    task disabled; mark the journal complete (one atomic replace of the file); set both
    services to automatic and enable the task.

The operator adds the node to the gateway only after step 12 passed.

**Interrupted commit.** Before the journal is complete, nothing of ours starts at boot: no
service is automatic and the task is disabled. After it, the install has passed its check, and
an interruption can only leave a service manual or the task disabled. Re-running the same
command finishes the last step. `maintenance.ps1` does nothing but exit non-zero while any
journal is unfinished.

**`init-state`.** The installer runs it from its own elevated session, with
`SERIATIM_NODE_CONFIG` naming `node.toml` in that child process only, after the ACLs are set.
**Decided,** because no session can enter a virtual account, and on Windows `init-state`
writes a file that inherits the directory's ACL, which gives the node service modify rights, so
the service can replace it. §11 proves that with an `offline` and `online` through the sidecar.

**Metrics.** If the `windows_exporter` service is running, names `textfile` in
`--collectors.enabled` and has `--collector.textfile.directories` (§6's condition), the
installer takes the first directory, sets `SERIATIM_NODE_METRICS_TEXTFILE_DIR`, and grants
the node service inherited modify rights there. Otherwise it leaves the setting unset and
says so. That includes a directory that doesn't exist, isn't a full path (`D:` alone is the
current directory on D:), or is reached through a junction or other link (§5). It never
changes the exporter.

**Upgrade.** The one upgrade entry point is the same command on an installed node, with a
newer tag, a newer `-OllamaDir` (REQ-56 step 3), or both, from a clone at that tag. Phase 1
builds only what changes, beside the old one. With the installed tag, the running venv is
reused untouched (steps 3 and 4 are skipped). Without `-OllamaDir`, the current Ollama copy is
kept. Then
the services stop; the tray app and any auto-start entry that the Ollama installer added are
removed (step 8); the staged files replace the live ones, so their XML points at the new
directories; the firewall is restricted and checked (step 10); the services start; and the
check runs. A failure goes back to the previous version (§5), which restores each replaced
file's earlier content (the XML, `node.toml`, the deploy config and the scripts, so the old
sidecar never reads a key it doesn't know). Each run has its own journal, and the first
install's is kept.

## 5. Going back

- **The journal is written before each change,** with what was there: whether the tray app
  and server were running, and for each its path, arguments, user SID and session; the start
  type of the services and the task; the auto-start
  entries, firewall rules disabled or added, ACL entries added, services registered, the
  weekly task, files and directories created, and the previous venv and Ollama copy.
- **Any failure, from the first journalled change on, rolls back** in reverse order,
  automatically. When that removes Seriatim (a first install), it removes the weekly task,
  stops and removes the services, removes the added rule, re-enables the disabled rules,
  restores the auto-start entries, removes the added ACL entries, and starts the tray app
  again (below). The node then serves as it did before, on 11434, directly.
- **The sidecar is disabled before the firewall widens.** A rollback that changes a live
  service, file or rule first disables `seriatim-node`, sets `seriatim-ollama` to manual start
  and disables the task, then stops `seriatim-node`. It reads back that the service is
  disabled and stopped, and that none of its processes is left: WinSW, the launcher
  (`start-service.ps1`) and the Python that runs the module. A PowerShell or Python process
  whose command line can't be read counts as one of them. Disabled, and not only manual,
  because a recovery restart that Windows has already queued would otherwise start it again. A
  rollback that removes Seriatim then also removes the service, and confirms that it is gone.
  Only after all of this does it remove or change a rule, or re-enable one. If any of it fails,
  the firewall is left as it is, the tray app isn't started, and everything but the weekly
  task's entry stays pending: a sidecar that may still run keeps its files, its service, its
  account's rights and its Ollama.
  An interruption at any point therefore leaves the sidecar unable to start, or behind the
  restriction, and not starting at boot.
- **Going back to an earlier version keeps the guards.** When the node stays deployed (a
  failed upgrade, or `-Rollback` of an upgrade's journal), the rollback restores the previous
  Seriatim files, configs, services and installer rule. It does not restore auto-start
  entries, re-enable the rules that run disabled, or start the tray app, even one the Ollama
  installer had added again: a second Ollama outside the sidecar would break the local-only
  check. The journal marks those entries `kept`, which is not pending. `seriatim-node` stays
  disabled, `seriatim-ollama` on manual start and the task disabled until §6's firewall item
  passes; only then does the rollback restore their earlier start types and the task, and
  start the services. If the item fails, those entries stay pending, `seriatim-node` stays
  disabled and stopped, and the script exits non-zero. Only a rollback that removes Seriatim restores `kept` entries, from every journal,
  and it starts the tray app only if the first install found it running.
- **The tray app is never started from the elevated session,** which would give it, and the
  Ollama it starts, more rights than before. If it was running, the script starts it once
  through a one-shot task for the recorded user, with limited rights, that runs only while
  that user is logged on. This works from any administrator's session, also after a reboot.
- **`install.ps1 -Rollback`** undoes the latest journal, later or after an interrupted run:
  after an upgrade, that is the previous version. `-Rollback -All` undoes every journal, back
  to the node before Seriatim. A new install refuses to start while an unfinished journal
  exists.
- **Going back to the node without Seriatim** (`-All`, or the first install's journal) leaves
  plain Ollama on 11434, with no gate and no key check, so the operator removes the node from
  the gateway first. `-Rollback` says so and requires `-NotInGateway` for that case.
- **The installer never changes a user or machine environment variable,** so the old Ollama
  reads the same settings it did before.
- **A rollback step that fails** doesn't stop the others, except that all but the weekly
  task waits for the sidecar to stop (above). Each entry is marked undone, `kept` or
  pending, the script lists the pending ones and exits non-zero, and a later `-Rollback`
  retries only those. A journal with a pending entry is unfinished.
- **A service is stopped before it is removed.** Windows only marks a running service for
  deletion. The undo stops it, reads back that it stopped, and counts it as removed only once
  it is gone.
- **An undo keeps what a pending one still needs:** a service's files while the service is
  still registered, and a service while an access rule for its account is still to be removed.
- **Access rules go back to what they were.** Before adding an account's rule, the journal
  records the account's earlier explicit rules, and before replacing a directory's rules, all
  of them. A model store that was there before `-NewModelStore` gets only the second record.
- **Rules go back only to the directory they came from.** Each such entry keeps the directory's
  file ID. A path through a junction or other link is refused before anything changes
  (`-OllamaModels`), and at undo a path that is gone, goes through a link or names another
  directory leaves the entry pending. **Decided:** refuse links rather than follow them,
  because a link can be repointed; give the real path. The file ID is unique only within a volume, so a disk
  swapped under the same drive letter is not detected.
- **If the recorded user has no session,** the tray start stays pending: the script names the
  user, whose restored auto-start runs Ollama at their next logon.
- **A reboot during an unfinished cut-over** leaves the node not serving (no automatic
  service, no auto-start). `-Rollback` restores it.
- State, logs and models are never deleted once a node has cut over. A run that never did
  removes the `run`, `state` and `logs` directories it made itself, and never models.

## 6. The local-only check

`check-local-only.ps1` runs every item, prints one line each as `PASS|FAIL|N/A <id> <text>`,
and exits 1 if any failed. An item it can't read is a `FAIL`. It never prints a non-loopback
address, so its output can be pasted: it writes `<gateway>` or `<other>`.

| item | passes when |
|---|---|
| bind | Ollama's port has a listener, every one is on a loopback address, one is on the address in the sidecar's `ollama_url`, and every one on that address belongs to the `seriatim-ollama` service's process tree |
| owner | every listener on 11434 belongs to the `seriatim-node` service's process tree, and one is not on loopback |
| single | exactly one sidecar runs. The venv's `python.exe` starts a second process on Windows, so a parent and its child count as one |
| autostart | no profile has a tray auto-start entry, and no `ollama app.exe` runs |
| environment | the service sets `OLLAMA_HOST` (loopback) and `OLLAMA_NUM_PARALLEL=1`, and started after its XML last changed |
| copies | each of the five settings in §3 is unset on both sides or equal, and what was compared is what the running services loaded |
| order | numeric `CUDA_VISIBLE_DEVICES` comes with `CUDA_DEVICE_ORDER=PCI_BUS_ID` |
| service | `SERIATIM_NODE_OLLAMA_SERVICE` names the installed Ollama service |
| firewall | every profile is on, blocks inbound by default and excludes no interface but loopback; the Private profile says it applies local inbound allow rules; the interface that routes to each gateway address is on Private; no allow rule reaches Ollama's port; the only one that reaches 11434 is the installer's, unaltered |
| metrics | a set metrics directory is one a running exporter reads with its textfile collector enabled; `N/A` when unset |
| exposure | `/seriatim/status` reports exposure `local_only` (#195) |

- **Effective environment.** A service gets the machine's variables as well as its XML's. The
  check reads both, XML winning.
- **The sidecar's settings** come from `seriatim-node show-config`, run with the node
  service's effective environment. It prints the resolved non-secret settings as JSON, so
  PowerShell never re-implements the precedence.
- **A rule "reaches" a port** when it is enabled, inbound, allow, TCP or any protocol, and
  every filter admits that listener: its local ports include the port (a number, a list, a
  range or any); its program is any, an `ollama.exe`, or the listener's program (for the
  sidecar, the venv's or the base `python.exe`, which Windows' "allow this app" prompt
  commonly admits); and its service is any, or the listener's own service. A rule scoped to
  another service or to an app package doesn't reach. Rules and their filters are read from
  the active policy store, so Group Policy's are included.
- **An excluded interface** is one a profile's `DisabledInterfaceAliases`, in the active
  policy store, names. The firewall filters nothing there, and the sidecar listens on every
  interface. **Decided:** any such name that isn't a loopback interface fails the item, also
  for an adapter that is down now, because it can come up later. The line gives their count,
  not their names.
- **The installer's rule is unaltered** when its effective filters are: enabled, inbound,
  allow, TCP, local port 11434, profile Private, remote addresses equal to the deploy
  config's gateway addresses, and no program or service restriction.
- **The metrics item** is the native form of REQ-53's mount check. A native Windows node has
  no container; a containerised one is not a supported install.

**Details fixed by the code (S5-3).**

- The check reads `gateway_addresses` (single addresses) and `admin_key` from
  `scripts\seriatim-deploy.json`, which S5-4b writes. The service XML is read from
  `winsw\seriatim-ollama.xml` and `winsw\seriatim-node.xml` beside `scripts`.
- The installer's rule is the one named `seriatim-node-gateway` (`common.psm1` holds the name).
- **Decided:** a failed line names no rule, path or interface, only a count, because the output
  is meant to be pasted.
- A serving sidecar is a `python.exe` or `seriatim-node.exe` whose command line ends at
  `-m seriatim_node` or the console script. A parent and child count as one only when the
  parent is no newer and only launched the child: the console script starting the venv's
  Python, or the venv's Python starting the base one with the same arguments.
- **Loaded settings.** Each service must have started after its XML, and the sidecar also
  after its `SERIATIM_NODE_CONFIG` file, last changed (the later of the modification time and
  the NTFS change time). Times alone can't show this: copying a file over another on Windows
  can keep the source's old times. **Decided:** each service also records what it starts with.
  Its prestart step calls `Write-SeriatimLoadedRecord` (`common.psm1`), which writes each of
  those files' SHA-256 and full path to `%ProgramData%\seriatim\logs\<service>\loaded`, which
  the service's account can write; S5-4b runs the step from a start script that the XML templates
  launch, and a failed step stops the start (§1). A missing record, one older than the service's process, or a file whose
  content isn't in it, fails the item. A file changed between WinSW reading its XML and the
  step running isn't seen.
  A service gets the machine's variables as `services.exe` read them when it started, so
  **Decided:** any later write to them, also to `PATH`, fails `copies` until Windows restarts.
  An installer (S5-4b) that writes one restarts Windows before this check.
- **Decided:** the running exporter's command line, not the service's saved one, must name
  `textfile` in `--collectors.enabled`, which is not a default collector. A collector enabled only in a `--config.file` fails.
- A profile's Startup folder is the one its `User Shell Folders` key names. One that can't be
  resolved from the profile's own directory, or a redirected one that can't be read, fails
  `autostart`.
- A gateway address is a single address with no prefix. The installer's rule may write one
  with its own family's host length, and has no dynamic keyword address.
- The lines are followed by one timestamped summary line.
- `exposure` asks the sidecar only when the `owner` item's test passes. It then opens the
  connection, checks that the process at the far end is in the sidecar service's tree, and only
  then writes the admin key to that connection. It reads `ollama.exposure` from the status document.
- To read the `Run` key of a user who is logged off, the check loads that hive and unloads it,
  retrying for a few seconds. It changes no setting.

## 7. Model update and weekly maintenance

**`seriatim-node pull --url <sidecar> --model <name>`** does REQ-54a's five steps. The key
comes from the environment variable `SERIATIM_PULL_KEY`, never the command line. It prints
progress records as they arrive and one result line, and exits 0 only on success. Total
timeout 3600 s and stall timeout 300 s, both options.

**Details fixed by the code (S5-1).** The options are `--total-timeout` and `--stall-timeout`,
in seconds. Exit 1 is a failed pull and 2 is bad usage, including a missing key. The result
line is `pulled <model>`, or `failed <model>: <step>: <reason>`, where the step is `pull`,
`stream` or `verify`. The stall clock restarts at each complete record (blank lines don't
restart it), and the listing as a whole gets one stall timeout. A run that ends after the total
timeout fails, whether or not anything had to wait. The command writes its output from a thread
of its own: a reader that falls behind loses progress records, and output that can't be written
exits 1. So does a success whose result line isn't written within the total timeout. A record over 64 KiB, or with `NaN` or `Infinity` in it, fails the pull. A listed name matches as
`num_ctx` matches names (TD-slice-3): case, the default registry and a missing `:latest` don't
matter. Proxy settings from the environment are ignored and redirects aren't followed, so the
key goes to `--url` only. `show-config` leaves the `keys` table out whole and exits 2 for an
invalid configuration.

**Execution policy.** Every script is run as `powershell.exe -NoProfile -ExecutionPolicy
Bypass -File <script>`, by the operator, by another script and by the weekly task.
**Decided,** because the default policy on a Windows client refuses all scripts, this changes
no machine setting, and the scripts come from a verified checkout into a directory only
administrators can write.

**`update-models.ps1`** pulls each model listed in `seriatim-deploy.json`, one at a time,
prints one line per model, runs the local-only check, and exits non-zero if either failed.
**Decided:** only listed models are pulled, because a model built on the node has no registry
to pull from. An empty list pulls nothing and says so.

**`maintenance.ps1`** runs the update (which runs the check, so the check also runs when a
pull failed), deletes script logs older than 30 days, and writes `last-maintenance.json`
(time, each model's result, each check's result). WinSW rolls the service logs. The task is
`seriatim-maintenance`: weekly, as SYSTEM, Sunday 03:00 local unless configured, and it runs
at the next start if the node was off.

## 8. What S6 shares

- `seriatim-node pull` and `show-config`.
- The check's item names, line format, exit codes and address redaction.
- The deploy config's keys: `models`, `ollama` (§3's settings), `maintenance`.
- The two phases, the journal, and `--rollback`.
- §3's residency values and #195's order.

## 9. Test plan

Pester stubs every system call through `common.psm1`'s wrappers, so no test changes a
machine. **Decided:** Pester runs in the `test (windows-latest)` job, on Windows PowerShell
5.1, because that is where the scripts run. A test's name starts with its ID in brackets;
Only the `It` name declares it. Pester's JUnit writer joins block and test names with dots, so
`tools/ci/run_pester.ps1` writes each test's name and result, `tools/ci/pester_td.py` writes
them as JUnit with the `td` property, and `td-test-ids` reads that file too.

**The report's contract.** The `test (windows-latest)` job uploads it as the artifact
`junit-pester`, also when a test fails. `td-test-ids` downloads that artifact from the same run
and treats it as it treats the other two: missing, empty or malformed fails, and only a case
with no failure, error or skip discharges an ID. It is a third report, so S5-2 updates
REQ-63 (which names exactly two, and calls the Windows reports timing-only), §7.9's settings
rows for the gate, and `docs/CI-CD.md`.

| id | asserts |
|---|---|
| PV1 | a good stream and a listed model succeed, and the key is sent only to the sidecar |
| PV2 | a 200 stream with an `error` record, a non-200, and an invalid record each fail |
| PV3 | a stream without `success`, or with `success` not last, fails |
| PV4 | a stall and an overrun each fail |
| PV5 | a model missing from `/api/tags`, or an unreadable listing, fails |
| PV6 | each progress record reaches the caller as it arrives; every failure names its step; the key never appears in output |
| SC1 | `show-config` prints the resolved settings, environment over file, and no key or hash; `pull` and `show-config` dispatch from both `seriatim-node` and `python -m seriatim_node` |
| PT1 | a missing, empty or malformed Pester report fails `td-test-ids`, and a failing or skipped Pester test discharges no ID |
| WC1 | every item passes on a stubbed good node, exit 0 |
| WC2 | bind: a non-loopback or missing listener, or one outside the Ollama service's process tree, fails; the service's child passes |
| WC3 | owner and single: a foreign or loopback-only listener, or a second sidecar, fails; the venv's parent and child pass |
| WC4 | autostart: each kind of entry and a running tray app fail |
| WC5 | environment: each missing or wrong value, a machine variable that the XML doesn't override, and a stale service fail |
| WC6 | copies and order: unequal, one-sided and index-without-order cases fail, as does a settings file changed after its service started, also one that keeps an older modification time, or one its service did not record as it started |
| WC7 | service and metrics: a wrong service name or directory, a stopped exporter, a textfile collector not enabled, and running arguments that are unreadable or lack what the saved ones have fail; unset metrics is `N/A` |
| WC8 | firewall: a port rule, an any-port rule, an `ollama.exe` rule, a `python.exe` rule, a port range, a rule scoped to our service, a policy rule, a profile that is off or allows by default, an excluded secondary adapter or an exclusion list that can't be read, a gateway interface that isn't Private, and an altered installer rule each fail; a rule for an unrelated program or service doesn't |
| WC9 | exposure: anything but `local_only`, and no answer, fail |
| WC10 | an item that can't be read fails, the rest still run, and no address is printed |
| WI1 | a good install does §4's steps in order; `init-state` gets the config and runs after the ACLs; automatic start and the enabled task come only after the check and the completed journal |
| WI2 | a failure in phase 1 changes nothing that serves, and undoes what was journalled |
| WI3 | a failure at each phase 2 step of a first install restores auto-start, rules, ACLs, services and the task, and never starts the tray app elevated; the sidecar is started only after the firewall item passes, and no rule is removed or re-enabled until its processes are gone; a stop that can't be confirmed leaves the firewall entries pending; an interruption after any write of the cut-over or the rollback leaves the sidecar unable to start or restricted, and not starting at boot; with a recovery restart queued and the service removal failing, the sidecar doesn't start and the firewall entries stay pending; a running service is stopped before it is removed, and one that won't stop or stays registered keeps its entry and files pending |
| WI4 | a script directory, a directory above it or a module that a non-administrator can write is refused before any module is loaded; a failed release verification, checkout mismatch or WinSW hash stops before phase 2; a dependency with no compatible wheel stops phase 1 and nothing is built from source; a checkout outside `%ProgramFiles%`, or one that a non-administrator can write, is refused in every mode, as are a writable or reparse-point directory above it and a `git`, `gh` or base Python that a non-administrator can write; a checkout whose Git metadata or configuration reaches outside it (a `.git` file, `commondir`, an alternate object store, an included file) is refused before the first Git command, and every Git command names the repository; a user's Git configuration isn't read, and no `pip` configuration file is; a working file changed after step 2 doesn't change the staged task scripts |
| WI5 | an unfinished journal refuses a new install; `-Rollback` from another session completes it; one failed step doesn't stop the others and stays pending for a retry; the tray starts for the recorded user with limited rights, or stays pending; going back to the node without Seriatim refuses without `-NotInGateway` |
| WI6 | the XML and `node.toml` set §3's values, the ACLs are §2's (the `run` directory, the effective access to the deploy config, and a root that already exists included), registration precedes them, the settings loader accepts the generated `node.toml`, an untrusted root or journal is refused unread, and the node's key is only in the deploy config |
| WI7 | a missing `-DirectUsersMoved`, an open direct connection, or a firewall that can't pass (an excluded secondary adapter included) refuses before the cut-over, as does a venv with no usable `home`; a policy with no enabled inbound allow rule reads as empty |
| WI8 | a failed upgrade changes no live file before the services stop, and restores each replaced file's earlier content; with a tray entry that the vendor installer added again, the failed upgrade leaves no auto-start entry and no tray app, and the autostart item passes; disabled rules stay disabled and the sidecar starts only behind the firewall item; `-Rollback` undoes one journal, and `-Rollback -All` every one, `kept` entries included; a rollback whose firewall item fails leaves `seriatim-node` disabled and stopped, the task disabled and those entries pending |
| WI9 | `requirements.txt` matches `uv.lock` |
| WI10 | a Group Policy that blocks scripts, or a task probe with no marker, stops the install before phase 2; the probe runs from `staged`, not the checkout |
| WI11 | an interruption before and after each of step 12's writes leaves nothing starting at boot, or a checked install that a re-run finishes; in an upgrade no service is automatic until its commit; maintenance refuses an unfinished journal |
| WU1 | each listed model is pulled once through the sidecar; the key is not on a command line |
| WU2 | a failed pull still runs the others and the check, and exits non-zero |
| WU3 | maintenance writes the summary, rotates only old logs, and exits non-zero on any failure |

## 10. PR split

Each is filed as its own issue when this TD merges.

**Decided (S5-4b):** step 7 moves to S5-4c, because its firewall test is WI7, which S5-4c
accepts. **Decided:** S5-4c is split, and step 7 (with WI7) is its first part. Until phase 2 is
there, `install.ps1` runs steps 1 to 7 and then undoes them and fails, so no node is left half
installed. The next part is the journal's undo of firewall rules, which runs only behind a
sidecar that is disabled, stopped and, on a first install, removed (§5). The weekly task joins
that hold with step 12, which registers it.

| PR | content | acceptance |
|---|---|---|
| S5-1 | `pull.py`, `seriatim-node pull` and `show-config` | PV1–PV6, SC1 |
| S5-2 | Pester in CI, `pester_td.py`, `td-test-ids` reading it (a gate change: the maintainer approves), `common.psm1`, REQ-63, §7.9 and `docs/CI-CD.md` | PT1, and a deliberately failing Pester test turns `test` red |
| S5-3 | `check-local-only.ps1` | WC1–WC10 |
| S5-4a | `task-probe.ps1`, the WinSW pin, `requirements.txt` | WI9 |
| S5-4b | the WinSW templates and start script; then, in a second PR, `install.ps1` phase 1 and the journal | WI2, WI4, WI10 (second PR) |
| S5-4c | `install.ps1` step 7 and phase 2, upgrade and `-Rollback` | WI1, WI3, WI5–WI8, WI11 |
| S5-5 | `update-models.ps1`, `maintenance.ps1`, the task, `measure-cancel.ps1`, the operator README; `Enforced: yes` | WU1–WU3 |

## 11. The manual node run

The maintainer, or the maintainer's session, runs this. The worker never touches a real node.

**Before:** the maintainer tags a release that contains S5-5 (only they can create a `v*`
tag; the one existing pre-release predates the sidecar). The node's direct users have moved
to the gateway (#195). The node is idle.

On the node, in an elevated Windows PowerShell. First clone the tag into a new directory
under `%ProgramFiles%` (set `$env:GIT_CONFIG_GLOBAL = 'NUL'`, then `git clone --branch <tag> <repository> "$env:ProgramFiles\seriatim-src\<tag>"`)
and run the steps from it (§2):

Below, `ps` stands for `powershell.exe -NoProfile -ExecutionPolicy Bypass -File`, and `scripts`
for `"$env:ProgramFiles\seriatim\scripts`.

1. `ps .\deploy\windows\install.ps1 -Tag <tag> -KeysFile <file> -GatewayAddress <address> -DirectUsersMoved -OllamaModels <dir>`
2. `ps scripts\check-local-only.ps1"`
3. **Probe from the gateway's host,** before the node is added: send one short generation to
   this node's own address, port 11434, with the gateway's key. Record the response and the
   request's line in this node's sidecar log. While the model is loaded, read
   `/seriatim/status`: `capacity` shows Ollama's memory on the GPU, not an error. This proves
   the service accounts can use and see the GPU. Then, with the node's admin key, set the node
   `offline` and `online` (REQ-19a): both answer 200, so the service can update its state.
4. **Enable the node:** add it to the gateway's configuration. Send one request through the
   gateway that only this node can serve (on the Seriatim gateway, name it in
   `X-Seriatim-Node`), and record the response and the matching line in this node's log. The
   node is in service only when that line exists.
5. `ps scripts\maintenance.ps1"`
6. From a machine that is not the gateway, try both ports. Both connections must fail.
7. Reboot, then repeat step 2.
8. Remove the node from the gateway's configuration. Then
   `ps .\deploy\windows\install.ps1 -Rollback -NotInGateway`, confirm Ollama answers as before,
   and repeat steps 1 to 4.
9. `ps scripts\measure-cancel.ps1"`. It starts a long generation through the sidecar, closes
   the connection, and prints how long Ollama took to stop (SPEC REQ-10 asks S5 to measure
   this, to check `SERIATIM_NODE_DRAIN_S`).

**Evidence of a request** (steps 3 and 4, the `offline` and `online` calls, and the busy
`429`) is exactly these fields, written out by hand or by a script that picks them: the UTC
time, the method and path, the HTTP status, the latency, the response's `X-Request-Id`, and
from the sidecar's log line with that `request_id` only its `request_id`, `status` and
`outcome`. **Never post** a captured request or response, a header dump, a whole log line or a
verbose client trace: they can carry the bearer key.

**Paste on #41:** the output of steps 1, 2, 5, 7, 8 and 9; step 3's `capacity` object; the
evidence of each request above; step 6's two results. Of `capacity`, post only `source`,
`basis` and the memory figures, never a device's `uuid` (ADR-001 T12); any address the
exposure check's log says it couldn't probe (TD-slice-4a Q5), by interface kind only; and
#195's metrics checks.
The issue is public, so first read what you are about to paste and remove every
`Authorization` header, key, key hash and key id, host name, address, user name, user SID and
path under a user profile.
