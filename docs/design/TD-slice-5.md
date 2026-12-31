# TD — Slice 5: deploying the sidecar on a Windows node

**Status:** draft; Revision 1. **SPEC changes in the same PR:** REQ-53 (Ollama's port is the
configured one; no firewall rule admits it) and REQ-57 (residency settings, service
accounts, the gateway-only rule, going back). **Date:** 2026-12-31. The design for ADR-001 §10's S5 row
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
| `node/seriatim_node/__main__.py` | adds `pull` and `show-config` |
| `deploy/windows/common.psm1` | logging, the deploy config, and one wrapper for each system call |
| `deploy/windows/install.ps1` | install, upgrade and `-Rollback` |
| `deploy/windows/seriatim-ollama.xml`, `seriatim-node.xml` | WinSW templates |
| `deploy/windows/winsw.sha256` | the pinned WinSW version, URL and SHA-256 |
| `deploy/windows/requirements.txt` | the sidecar's dependencies with hashes, exported from `uv.lock` |
| `deploy/windows/check-local-only.ps1` | REQ-53 |
| `deploy/windows/update-models.ps1`, `maintenance.ps1` | REQ-54, REQ-55 |
| `deploy/windows/README.md` | the operator's steps |
| `tests/deploy/windows/*.Tests.ps1` | Pester |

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
| `%ProgramFiles%\seriatim\scripts\seriatim-deploy.json` | the scripts' config and admin key | Administrators, SYSTEM | Administrators, SYSTEM |
| `%ProgramData%\seriatim` | the root of the four rows below | Administrators | users |
| `%ProgramData%\seriatim\run` | the sidecar's singleton lock (REQ-12b) | the node service, Administrators | the same |
| `%ProgramData%\seriatim\node.toml` | the sidecar's config (key hashes only) | Administrators | the node service |
| `%ProgramData%\seriatim\state` | admin state (REQ-19a) | the node service, Administrators | the same |
| `%ProgramData%\seriatim\logs\<service>` | service and script logs | that service, Administrators | the same |
| `%ProgramData%\seriatim\install-journal.json` | what to undo (§5) | Administrators | Administrators |

- **The `%ProgramData%\seriatim` root is made safe first.** Any user can create folders in
  `%ProgramData%`, so the installer sets the owner to Administrators and replaces the
  inherited permissions. If the root exists and no journal of ours does, it stops and says so,
  because a planted journal would steer an elevated `-Rollback`.
- **Nothing a service account can write is ever run by SYSTEM or an administrator.** The
  weekly task runs as SYSTEM, so its scripts, its Python and its config are writable by
  Administrators only.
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
- **Python** must be 3.12 or later, installed for all users. If there is none, the installer
  installs it with `winget --scope machine`, and stops if that fails.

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
them, and then the sidecar's `SERIATIM_NODE_*` copy is written from the same value.

**`seriatim-node`** depends on `seriatim-ollama`, runs the venv's Python with
`-m seriatim_node`, and sets `SERIATIM_NODE_CONFIG`. `node.toml` sets:

- `SERIATIM_NODE_LISTEN_HOST` `0.0.0.0` (the default is loopback, which no gateway reaches)
  and `SERIATIM_NODE_LISTEN_PORT` 11434;
- `SERIATIM_NODE_OLLAMA_URL`, the loopback address at Ollama's port;
- the keys, the metrics directory (§4), and the copies of the Ollama settings.

Both restart on failure, roll their logs by size in WinSW, and stay on **manual** start until
the install's final check passes. Then they are set to automatic.

## 4. The installer

```
install.ps1 -Tag vX.Y.Z[-rc.N] -KeysFile <file> -GatewayAddress <address[,…]>
            -DirectUsersMoved (-OllamaModels <dir> | -NewModelStore)
            [-OllamaDir <dir>] [-OllamaPort <n>]
```

`-KeysFile` holds the key entries (id, scope, SHA-256) of the gateway and any other client.
The installer also generates one `admin` key for the node's own scripts, puts its hash in
`node.toml`, and puts the key only in `seriatim-deploy.json`.

**Phase 1, prepare. Nothing that serves changes.** A failure here rolls back what was
journalled (§5), and the node serves as before.

1. Require an elevated session, `git`, `gh` with a working login, and `nvidia-smi` or the
   deploy config's `cpu-only`.
2. Require that this checkout is clean and its `HEAD` is the commit `-Tag` names on GitHub,
   so the scripts match the release.
3. Download the wheel and checksum list, and verify them as REQ-68a requires. Any failure
   stops the install.
4. Create the venv. Install `requirements.txt` with `--require-hashes`, then the wheel with
   `--no-deps`.
5. Download WinSW and compare it with `winsw.sha256`.
6. Copy Ollama, write the XML files and configs, and register both services with WinSW,
   manual start, with their accounts and dependency. Then set the ACLs, run
   `seriatim-node init-state`, and set up metrics (below). **Decided:** registration comes
   first, because `NT SERVICE\<name>` doesn't resolve until the service exists.
7. Require `-DirectUsersMoved` (#195: direct users move first). Also refuse, naming only a
   count, if a connection to 11434 is open from an address that is neither this host nor
   the gateway. And refuse if the firewall item (§6) could not pass after step 11: a profile
   is off or allows inbound by default; a Group Policy rule reaches either port; or an
   any-port, any-program rule does. The last is listed for the operator, never disabled by
   the script, because it may carry their remote session.

**Phase 2, cut over (#195's order).**

8. Stop the Ollama tray app and its server. Remove its auto-start for every profile (Startup
   folder shortcut and `Run` value), keeping each in the journal.
9. Start `seriatim-ollama`. Require its `/api/version`, on its loopback port, to answer.
10. Start `seriatim-node`, which takes port 11434.
11. Disable every existing inbound allow rule that reaches Ollama's port or 11434 (§6,
    WC8), and add one rule: TCP 11434, Private profile, remote address `-GatewayAddress`
    only. **Decided:** the gateway's address is required, because #195 allows only the
    gateway.
12. Run the local-only check. Only if it passes: set the services to automatic, register
    the weekly task, and mark the journal complete.

The operator adds the node to the gateway only after step 12 passed.

**Metrics.** If the `windows_exporter` service has `--collector.textfile.directories`, the
installer takes the first directory, sets `SERIATIM_NODE_METRICS_TEXTFILE_DIR`, and grants
the node service inherited modify rights there. Otherwise it leaves the setting unset and
says so. It never changes the exporter.

**Upgrade.** The same command on an installed node, with a newer tag, a newer `-OllamaDir`
(REQ-56 step 3), or both. Phase 1 builds the new venv or Ollama copy beside the old one. Then
the services stop, their XML points at the new directories, they start, any tray auto-start
that the Ollama installer added is removed (step 8), and the check runs. A failure points the
XML back at the old directories. Each run has its own journal, and the first install's is
kept.

## 5. Going back

- **The journal is written before each change,** with what was there: the auto-start
  entries, firewall rules disabled or added, ACL entries added, services registered, the
  weekly task, files and directories created, and the previous venv and Ollama copy.
- **Any failure, from the first journalled change on, rolls back** in reverse order,
  automatically: remove the weekly task, stop and remove the services, remove the added rule,
  re-enable the disabled rules, restore the auto-start entries, remove the added ACL entries,
  and start the tray app again (below). The node then serves as it did before, on 11434,
  directly.
- **The tray app is never started from the elevated session,** which would give it, and the
  Ollama it starts, more rights than before. The script runs it once, with limited rights, in
  the session of the user who had it running.
- **`install.ps1 -Rollback`** undoes the latest journal, later or after an interrupted run:
  after an upgrade, that is the previous version. `-Rollback -All` undoes every journal, back
  to the node before Seriatim. A new install refuses to start while an unfinished journal
  exists.
- **The installer never changes a user or machine environment variable,** so the old Ollama
  reads the same settings it did before.
- **A rollback step that fails** doesn't stop the others. The script lists each one left
  undone and exits non-zero.
- **If that user has no session,** the script says that they must start Ollama again.
- **A reboot during an unfinished cut-over** leaves the node not serving (manual start, no
  auto-start). `-Rollback` restores it.
- State, logs and models are never deleted.

## 6. The local-only check

`check-local-only.ps1` runs every item, prints one line each as `PASS|FAIL|N/A <id> <text>`,
and exits 1 if any failed. An item it can't read is a `FAIL`. It never prints a non-loopback
address, so its output can be pasted: it writes `<gateway>` or `<other>`.

| item | passes when |
|---|---|
| bind | Ollama's port has a listener, and every one is on a loopback address |
| owner | every listener on 11434 belongs to the `seriatim-node` service's process tree, and one is not on loopback |
| single | exactly one sidecar runs. The venv's `python.exe` starts a second process on Windows, so a parent and its child count as one |
| autostart | no profile has a tray auto-start entry, and no `ollama app.exe` runs |
| environment | the service sets `OLLAMA_HOST` (loopback) and `OLLAMA_NUM_PARALLEL=1`, and started after its XML last changed |
| copies | each of the five settings in §3 is unset on both sides or equal |
| order | numeric `CUDA_VISIBLE_DEVICES` comes with `CUDA_DEVICE_ORDER=PCI_BUS_ID` |
| service | `SERIATIM_NODE_OLLAMA_SERVICE` names the installed Ollama service |
| firewall | every profile is on and blocks inbound by default; no allow rule reaches Ollama's port; only the installer's rule reaches 11434 |
| metrics | a set metrics directory is one the exporter reads; `N/A` when unset |
| exposure | `/seriatim/status` reports exposure `local_only` (#195) |

- **Effective environment.** A service gets the machine's variables as well as its XML's. The
  check reads both, XML winning.
- **The sidecar's settings** come from `seriatim-node show-config`, run with the node
  service's effective environment. It prints the resolved non-secret settings as JSON, so
  PowerShell never re-implements the precedence.
- **A rule "reaches" a port** when it is enabled, inbound, allow, TCP or any protocol, its
  port is that one or any, it names no service or package, and its program is any, an
  `ollama.exe`, or the program of a process listening on that port (for the sidecar, the
  venv's or the base `python.exe`, which Windows' "allow this app" prompt commonly admits).
  Rules are read from the active policy store, so Group Policy's are included.
- **The metrics item** is the native form of REQ-53's mount check. A native Windows node has
  no container; a containerised one is not a supported install.

## 7. Model update and weekly maintenance

**`seriatim-node pull --url <sidecar> --model <name>`** does REQ-54a's five steps. The key
comes from the environment variable `SERIATIM_PULL_KEY`, never the command line. It prints
progress records as they arrive and one result line, and exits 0 only on success. Total
timeout 3600 s and stall timeout 300 s, both options.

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
`tools/ci/pester_td.py` adds the `td` property to Pester's JUnit, and `td-test-ids` reads
that file too.

| id | asserts |
|---|---|
| PV1 | a good stream and a listed model succeed, and the key is sent only to the sidecar |
| PV2 | a 200 stream with an `error` record, a non-200, and an invalid record each fail |
| PV3 | a stream without `success`, or with `success` not last, fails |
| PV4 | a stall and an overrun each fail |
| PV5 | a model missing from `/api/tags`, or an unreadable listing, fails |
| PV6 | each progress record reaches the caller as it arrives; every failure names its step; the key never appears in output |
| SC1 | `show-config` prints the resolved settings, environment over file, and no key or hash |
| WC1 | every item passes on a stubbed good node, exit 0 |
| WC2 | bind: a non-loopback or missing listener fails |
| WC3 | owner and single: a foreign or loopback-only listener, or a second sidecar, fails; the venv's parent and child pass |
| WC4 | autostart: each kind of entry and a running tray app fail |
| WC5 | environment: each missing or wrong value, a machine variable that the XML doesn't override, and a stale service fail |
| WC6 | copies and order: unequal, one-sided and index-without-order cases fail |
| WC7 | service and metrics: a wrong service name or directory fails; unset metrics is `N/A` |
| WC8 | firewall: a port rule, an any-port rule, an `ollama.exe` rule, a `python.exe` rule, a policy rule, a profile that is off or allows by default, each fail; a service-scoped rule doesn't |
| WC9 | exposure: anything but `local_only`, and no answer, fail |
| WC10 | an item that can't be read fails, the rest still run, and no address is printed |
| WI1 | a good install does §4's steps in order and sets automatic start only after the check |
| WI2 | a failure in phase 1 changes nothing that serves, and undoes what was journalled |
| WI3 | a failure at each phase 2 step restores auto-start, rules, ACLs, services and the task, and never starts the tray app elevated |
| WI4 | a failed release verification, checkout mismatch or WinSW hash stops before phase 2 |
| WI5 | an unfinished journal refuses a new install; `-Rollback` completes it, and one failed step doesn't stop the others |
| WI6 | the XML and `node.toml` set §3's values, the ACLs are §2's (the `run` directory and a root that already exists included), registration precedes them, and the node's key is only in the deploy config |
| WI7 | a missing `-DirectUsersMoved`, an open direct connection, or a firewall that can't pass refuses before the cut-over |
| WI8 | a failed upgrade points both services back; `-Rollback` undoes one journal and `-Rollback -All` every one |
| WI9 | `requirements.txt` matches `uv.lock` |
| WU1 | each listed model is pulled once through the sidecar; the key is not on a command line |
| WU2 | a failed pull still runs the others and the check, and exits non-zero |
| WU3 | maintenance writes the summary, rotates only old logs, and exits non-zero on any failure |

## 10. PR split

Each is filed as its own issue when this TD merges.

| PR | content | acceptance |
|---|---|---|
| S5-1 | `pull.py`, `seriatim-node pull` and `show-config` | PV1–PV6, SC1 |
| S5-2 | Pester in CI, `pester_td.py`, `td-test-ids` reading it (a gate change: the maintainer approves), `common.psm1` | a deliberately failing Pester test turns `test` red, and a missing report turns `td-test-ids` red |
| S5-3 | `check-local-only.ps1` | WC1–WC10 |
| S5-4 | `install.ps1`, templates, pins, going back | WI1–WI9 |
| S5-5 | `update-models.ps1`, `maintenance.ps1`, the task, `measure-cancel.ps1`, the operator README; `Enforced: yes` | WU1–WU3 |

## 11. The manual node run

The maintainer, or the maintainer's session, runs this. The worker never touches a real node.

**Before:** the maintainer tags a release that contains S5-5 (only they can create a `v*`
tag; the one existing pre-release predates the sidecar). The node's direct users have moved
to the gateway (#195). The node is idle.

On the node, in an elevated Windows PowerShell, in a clone checked out at the tag:

1. `.\deploy\windows\install.ps1 -Tag <tag> -KeysFile <file> -GatewayAddress <address> -DirectUsersMoved -OllamaModels <dir>`
2. `& "$env:ProgramFiles\seriatim\scripts\check-local-only.ps1"`
3. Send one short generation through the gateway. While the model is loaded, read
   `/seriatim/status`: `capacity` shows Ollama's memory on the GPU, not an error. This proves
   the service accounts can use and see the GPU.
4. `& "$env:ProgramFiles\seriatim\scripts\maintenance.ps1"`
5. From a machine that is not the gateway, try both ports. Both connections must fail.
6. Reboot, then repeat step 2.
7. `.\deploy\windows\install.ps1 -Rollback`, confirm Ollama answers as before, then repeat
   steps 1 and 2.

8. `& "$env:ProgramFiles\seriatim\scripts\measure-cancel.ps1"`. It starts a long generation
   through the sidecar, closes the connection, and prints how long Ollama took to stop
   (SPEC REQ-10 asks S5 to measure this, to check `SERIATIM_NODE_DRAIN_S`).

**Paste on #41:** the output of steps 1, 2, 4, 6, 7 and 8; step 3's `capacity` object; step 5's
two results; the latency of a busy `429` (SPEC REQ-3); any address the exposure check's log
says it couldn't probe (TD-slice-4a Q5), by interface kind only; and #195's metrics checks.
Remove host names and addresses first.
