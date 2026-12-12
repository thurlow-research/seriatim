"""CI fails on a uv.lock that no longer matches the manifests (#252; SPEC REQ-63, ADR-001 T14).

`uv sync --frozen` installs whatever the lock says without checking it against the
pyproject manifests, so a PR that changed a pin and left uv.lock alone was tested and
audited on the old dependency set. The workflows sync with `--locked`, which refuses a
stale lock, and the release checks the lock before it builds.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
TIMEOUT_S = 120

_MEMBER = (
    '[project]\nname = "b"\nversion = "0.1.0"\nrequires-python = ">=3.10"\ndependencies = []\n'
)
_ROOT_TOML = (
    '[project]\nname = "a"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n'
    "dependencies = [{deps}]\n\n"
    "[tool.uv.sources]\nb = {{ workspace = true }}\n\n"
    '[tool.uv.workspace]\nmembers = ["b"]\n'
)


def _uv(ws: Path, *args: str) -> subprocess.CompletedProcess[str]:
    uv = shutil.which("uv")
    assert uv is not None, "the job's uv is not on PATH"
    env = {k: v for k, v in os.environ.items() if not k.startswith("UV_")}
    env["UV_CACHE_DIR"] = str(ws.parent / "uv-cache")
    return subprocess.run(
        [uv, *args, "--offline", "--no-config", "--python", sys.executable],
        cwd=ws,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_S,
    )


@pytest.fixture
def stale(tmp_path: Path) -> Path:
    """A workspace locked, then given a new dependency pin with uv.lock left as it was."""
    ws = tmp_path / "ws"
    (ws / "b").mkdir(parents=True)
    (ws / "b" / "pyproject.toml").write_text(_MEMBER)
    (ws / "pyproject.toml").write_text(_ROOT_TOML.format(deps=""))
    done = _uv(ws, "lock")
    assert done.returncode == 0, done.stderr
    lock = (ws / "uv.lock").read_bytes()
    (ws / "pyproject.toml").write_text(_ROOT_TOML.format(deps='"b==0.1.0"'))
    assert (ws / "uv.lock").read_bytes() == lock
    return ws


def test_frozen_sync_accepts_a_stale_lock(stale: Path) -> None:
    """The finding: --frozen goes ahead on the old lock and exits 0."""
    done = _uv(stale, "sync", "--frozen", "--no-install-workspace")
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(
    "args", [("sync", "--locked", "--no-install-workspace"), ("lock", "--check")]
)
def test_locked_sync_and_lock_check_refuse_a_stale_lock(stale: Path, args: tuple[str, ...]) -> None:
    lock = (stale / "uv.lock").read_bytes()
    done = _uv(stale, *args)
    assert done.returncode != 0
    assert "needs to be updated" in done.stderr
    assert (stale / "uv.lock").read_bytes() == lock  # the check never rewrites the lock


@pytest.mark.parametrize(
    "args",
    [
        ("sync", "--locked", "--no-install-workspace", "--show-settings"),
        ("lock", "--check", "--show-settings"),
    ],
)
def test_settings_display_exits_0_on_a_stale_lock(stale: Path, args: tuple[str, ...]) -> None:
    """Why the scans give `--show-settings` no credit (overseer F11, #274): uv prints its
    settings and exits 0 without checking, leaving the stale lock as it was."""
    lock = (stale / "uv.lock").read_bytes()
    done = _uv(stale, *args)
    assert done.returncode == 0, done.stderr
    assert (stale / "uv.lock").read_bytes() == lock


def test_locked_sync_accepts_a_current_lock(stale: Path) -> None:
    assert _uv(stale, "lock").returncode == 0
    done = _uv(stale, "sync", "--locked", "--no-install-workspace")
    assert done.returncode == 0, done.stderr


# --- The workflows: every job checks the lock before it uses it -------------------------

_SUBCOMMANDS = {
    "sync",
    "run",
    "export",
    "lock",
    "pip",
    "build",
    "tool",
    "venv",
    "tree",
    "add",
    "remove",
    "version",
    "audit",  # self-review (#274): these two lock the project too
    "check",
}
# Project commands that resolve the project and may rewrite uv.lock unless told not to.
_RESOLVES = {"sync", "run", "export", "tree", "add", "remove", "version", "audit", "check"}
# A word naming the lock file: a non-uv command that may replace it (`git checkout`, `cp`).
_NAMES_LOCK = re.compile(r"(?<![\w.-])uv\.lock\b", re.IGNORECASE)
# Command boundaries: `&&`, `||`, `;`, a pipe, a newline, and a lone `&` that sends a
# command to the background (overseer F15, #274). The `&` of a `2>&1` or `>&2` redirect
# isn't one; `&>f` is split there, since dash (`sh`) reads it as `&` then `>f`
# (self-review, #274), and splitting only adds findings.
_SEPARATORS = re.compile(r"&&|\|\||(?<![<>])&|[;|\n]")
# A shell comment starts at an unquoted `#` that begins a word; `a#b` and `${#x}` don't.
_WORD_START = " \t\n;&|()"
# Options and environment that point uv away from the checked root project, or skip the check.
_NOT_A_CHECK = {"--no-sync", "--no-project", "--script", "--project", "--directory"}
_SKIPS_CHECK_ENV = (
    "UV_FROZEN",
    "UV_NO_SYNC",
    "UV_NO_PROJECT",
    "UV_PROJECT",
    "UV_WORKING_DIRECTORY",
    "UV_WORKING_DIR",  # uv's alias for UV_WORKING_DIRECTORY (overseer F5, #274)
)
# Options that make uv print and exit without checking anything (overseer F4, F11, #274).
_PRINTS_ONLY = {"--help", "-h", "--version", "-V", "--show-settings"}
_PRINTS_BUNDLED = re.compile(r"-[A-Za-z]*[hV][A-Za-z]*")  # `-qh`: uv reads it as `-q -h`
# uv's global options before the subcommand, from `uv help` at the pinned uv (0.11.19),
# hidden ones included: those that take a value, and flags (overseer F9, #274).
_GLOBAL_VALUE = {
    "--cache-dir",
    "--color",
    "--allow-insecure-host",
    "--directory",
    "--project",
    "--config-file",
    "--preview-features",
    "--python-preference",
    "--python-fetch",
    "--trusted-host",
}
_GLOBAL_FLAGS = {
    "--quiet",
    "--verbose",
    "--no-cache",
    "--managed-python",
    "--no-managed-python",
    "--no-python-downloads",
    "--system-certs",
    "--native-tls",
    "--offline",
    "--no-progress",
    "--no-config",
    "--preview",
    "--no-preview",
    "--isolated",
    "--show-settings",
    "--no-offline",
    "--allow-python-downloads",
    "--no-native-tls",
    "--no-system-certs",
    "--no-installer-metadata",
    "--no-color",  # hidden (overseer F13, #274)
    "--help",
    "--version",
}
_GLOBAL_BUNDLED = re.compile(r"-[qvnhV]+")  # `-q`, `-qq`, `-qV`
# The subcommand of a uv command the scan can't read: it's never credited as a check.
_UNREAD = "<unread>"
# Shells whose `&&` list stops at the first failure and returns its status.
_SHELLS = {None, "bash", "sh", "pwsh"}
# Grouping, subshells, command substitution and quotes, read through to find a `uv` inside.
_GROUPING = re.compile(r"[$(){}`\"']")
# A word with nothing the shell would expand, redirect or treat as an operator.
_PLAIN = re.compile(r"[\w./=:,@%+-]+")
# A status-check function in a step condition replaces GitHub's implicit success() guard.
_STATUS_FN = re.compile(r"\b(always|failure|cancelled|success)\s*\(", re.IGNORECASE)
_EXPR = re.compile(r"^\$\{\{(.*)\}\}$", re.DOTALL)


def _after_failure(condition: object) -> bool:
    """The step may run after an earlier step failed: its condition uses a status function
    and isn't exactly `success()`. Any other use (`always()`, `!success()`, #274 F6) is
    treated as running after a failure, since the scan doesn't evaluate expressions."""
    text = str(condition or "").strip()
    if not _STATUS_FN.search(text):
        return False
    m = _EXPR.fullmatch(text)
    inner = m.group(1) if m else text
    return "".join(inner.split()).lower() != "success()"


def _strip_comments(script: str) -> str:
    """The script without its comments, reading single and double quotes and backslashes.

    A backslash-newline outside single quotes is removed, as the shell removes it, so a
    word split across lines (`sy\\` then `nc`) stays one word (overseer F16, #274).

    From an unquoted `$'` on, the rest of the script is kept whole, comments included
    (overseer F12, #274): bash reads it as an ANSI-C quote, where `\\'` doesn't end it,
    while dash and `$$'` read an ordinary quote, so the scan can't tell where it ends. Kept
    text can only add a finding, never hide a command. Where a backslash-newline is in that
    tail, the scan can't tell a continuation from the end of a comment or quoted text, so it
    reads the tail both ways, joined and as written, on separate lines (self-review, #274):
    a command either reading shows is checked, and the newline denies the step credit.
    """
    out: list[str] = []
    quote: str | None = None
    comment = False
    prev = "\n"
    i = 0
    while i < len(script):
        c = script[i]
        if comment:
            if c == "\n":
                comment = False
                out.append(c)
        elif quote:
            out.append(c)
            if c == "\\" and quote == '"' and script[i + 1 : i + 2] == "\n":
                out.pop()  # a continuation inside double quotes is removed as well
                i += 1
            elif c == "\\" and quote == '"' and i + 1 < len(script):
                i += 1
                out.append(script[i])
            elif c == quote:
                quote = None
        elif c == "'" and prev == "$":
            tail = script[i:]
            if "\\\n" in tail:
                tail = tail.replace("\\\n", "") + "\n" + tail
            out.append(tail)
            break
        elif c == "\\" and script[i + 1 : i + 2] == "\n":
            i += 2  # a line continuation: the shell joins the lines with nothing between
            continue
        elif c == "\\" and i + 1 < len(script):
            i += 1
            out += [c, script[i]]
            prev = "\\"  # an escaped character is part of the word, never its start
            i += 1
            continue
        elif c in "'\"":
            quote = c
            out.append(c)
        elif c == "#" and prev in _WORD_START:
            comment = True
        else:
            out.append(c)
        prev = script[i]
        i += 1
    return "".join(out)


def _code(script: str) -> str:
    """The script with comments dropped and backslash continuations joined."""
    return "\n".join(line.rstrip() for line in _strip_comments(script).splitlines())


def _is_uv(word: str) -> bool:
    """The word invokes uv: its last path component is `uv` or `uv.exe`, in any case."""
    return re.split(r"[\\/]", word)[-1].lower() in {"uv", "uv.exe"}


def uv_commands(script: str) -> list[list[str]]:
    """Each `uv` command in a step's script, as its words from the subcommand on.

    Comments are dropped, backslash continuations joined, and global options before the
    subcommand (`uv --project x sync`) moved after it. Grouping, subshells, command substitution and
    quotes are read through (`$(uv run --frozen x)` is seen), so a `uv` in a quoted string
    counts as a command too. uv is seen by its name, `uv` or `uv.exe` in any case, bare or
    at the end of a path (`/opt/bin/uv`, `C:\\tools\\uv.exe`; overseer F7, #274).
    """
    found = []
    for segment in _SEPARATORS.split(_code(script)):
        words = _GROUPING.sub(" ", segment).split()
        for i, word in enumerate(words):
            if not _is_uv(word):
                continue
            sub = _subcommand(words, i + 1)
            if sub is not None and words[sub] in _SUBCOMMANDS:  # options move after it
                found.append([words[sub], *words[i + 1 : sub], *words[sub + 1 :]])
            elif any(w in _SUBCOMMANDS for w in words[(i if sub is None else sub) + 1 :]):
                # The scan can't tell which word is the command (an unknown option, or a
                # value the word split broke up), but a subcommand name follows: no credit.
                found.append([_UNREAD, *words[i + 1 :]])
    return found


def _subcommand(words: list[str], start: int) -> int | None:
    """The index of uv's subcommand in `words`, read from `start` past uv's global options.

    A global option that takes a value (`--cache-dir sync`) skips its value, so a value
    named like a subcommand isn't taken for one (overseer F9, #274). None means the words
    run out, or an option the scan doesn't know comes first, so the command can't be read.
    """
    j = start
    while j < len(words):
        word = words[j]
        if not word.startswith("-") or word == "-":
            return j
        name = word.split("=")[0]
        if name in _GLOBAL_VALUE and "=" not in word:
            j += 2
        elif name in _GLOBAL_VALUE or name in _GLOBAL_FLAGS or _GLOBAL_BUNDLED.fullmatch(word):
            j += 1
        else:
            return None
    return None


def _uv_options(cmd: list[str]) -> list[str]:
    """uv's own words in a command: for `uv run`, those before the program it launches.

    The program starts at the first word that isn't an option (or after `--`). An option's
    value (`--with x`) also ends the scan, so a check written after one isn't credited.
    """
    if cmd[0] != "run":
        return cmd[1:]
    opts = []
    for word in cmd[1:]:
        if word == "--" or not word.startswith("-"):
            break
        opts.append(word)
    return opts


def _is_check(cmd: list[str]) -> bool:
    """uv itself is told to check the root project's lock (not a program `uv run` launches).

    `--no-sync` and `--no-project` make uv skip the check; `--project`, `--directory` and
    `--script` aim it at another project, which the scan doesn't resolve; help and version
    options, alone or bundled (`-qh`), and `--show-settings` make uv print and exit 0
    without checking. These are looked for in every word up to `--`, since for `uv run` the
    scan can't tell an option's value from the program (`--with x --show-settings y`); so
    `uv run --locked pytest -h` gets no credit either, the safe direction.
    """
    sub, opts = cmd[0], _uv_options(cmd)
    words = cmd[1 : cmd.index("--")] if "--" in cmd else cmd[1:]
    names = {w.split("=")[0] for w in words}
    if sub not in {"sync", "run", "export", "lock"} or _NOT_A_CHECK.intersection(names):
        return False
    if names & _PRINTS_ONLY or any(_PRINTS_BUNDLED.fullmatch(w) for w in words):
        return False
    return "--locked" in opts or (sub == "lock" and "--check" in opts)


def _refreshes(cmd: list[str]) -> bool:
    """uv may rewrite uv.lock: a `uv lock` that isn't a check, or a project command run
    without `--locked` or `--frozen` (overseer F8, #274). After such a command a lock check
    passes on the regenerated lock, not on the one the commit brought.
    """
    sub, opts = cmd[0], _uv_options(cmd)
    if _is_check(cmd) or any(
        o.split("=")[0] in _PRINTS_ONLY or _PRINTS_BUNDLED.fullmatch(o) for o in opts
    ):
        return False
    if sub == "lock":
        return not {"--check", "--locked", "--dry-run"}.intersection(opts)
    return sub in _RESOLVES and not {"--locked", "--frozen"}.intersection(opts)


def _names_lock(step: dict) -> bool:
    """The step's script names uv.lock, in any case and outside a comment, before its first
    lock check, so it may replace the file. A naming after that check (`uv lock --check &&
    git diff --exit-code uv.lock`) comes after the committed lock was checked."""
    for segment in _SEPARATORS.split(_code(str(step.get("run") or ""))):
        if any(_is_check(c) for c in uv_commands(segment)):
            return False
        if _NAMES_LOCK.search(segment):
            return True
    return False


def _completes(step: dict, defaults: dict) -> bool:
    """The step's script is one `&&` list of plain `uv` commands, on one line, in a known shell.

    Then every command in it runs only if the ones before it succeeded, and the step fails
    if any of them fails, whatever the shell's `-e` or `pipefail` settings: so a check in
    it is reached before the commands after it and its failure stops them and fails the
    step. Any other form (a newline, `;`, `||`, a pipe, `&`, `!`, a redirect, quotes, `$`,
    grouping, or a non-`uv` command) gets no credit, because the scan can't establish that,
    nor does a step with a custom `shell:` or its own `working-directory`.
    """
    shell = step.get("shell", defaults.get("shell"))
    if shell not in _SHELLS or "working-directory" in step or "working-directory" in defaults:
        return False
    code = _code(str(step.get("run") or "")).strip()
    if not code or "\n" in code:
        return False
    for part in code.split("&&"):
        words = part.split()
        if not words or words[0] != "uv" or not all(_PLAIN.fullmatch(w) for w in words):
            return False
    return True


def _always_reached(step: dict, defaults: dict) -> bool:
    """A step that runs whenever the job gets to it, and whose failed check fails the job.

    A step with any `if:` may be skipped, so it completes no lock check for the steps after it.
    """
    return "if" not in step and not step.get("continue-on-error") and _completes(step, defaults)


def _run_defaults(workflow: dict, job: dict) -> dict:
    """The `defaults.run` settings a job's steps inherit, the job's over the workflow's."""
    return {
        **((workflow.get("defaults") or {}).get("run") or {}),
        **((job.get("defaults") or {}).get("run") or {}),
    }


def _env_problems(env: dict | None, where: str) -> list[str]:
    # Windows reads environment names without regard to case (overseer F5, #274).
    names = {str(k).upper(): k for k in (env or {})}
    return [f"{where}: env sets {names[k]}" for k in _SKIPS_CHECK_ENV if k in names]


def _job_env_problems(job: dict, where: str) -> list[str]:
    """The job's `env`, and its container's, which every step run in it inherits (overseer
    F10, #274). `container:` may be just an image name, with no environment."""
    container = job.get("container")
    return _env_problems(job.get("env"), where) + _env_problems(
        container.get("env") if isinstance(container, dict) else None, f"{where} container"
    )


_UNREAD_WHY = "the scan can't read this uv command (an unknown option before the subcommand)"


_REWRITES = "may rewrite uv.lock before a completed lock check"
_TOUCHES = "names uv.lock before a completed lock check, so it may replace it"


def lock_problems(workflow: dict, name: str) -> list[str]:
    """Each place a job uses uv.lock without a completed check before it.

    A check completes for later steps only in a step that always runs and fails the job
    (`_always_reached`), in a job without `continue-on-error`. Within one step, a check in a
    `_completes` script covers the commands after it. A step that can run after a failure
    (`_after_failure`: any status function but exactly `success()`) must check the lock
    itself. A `uv run --locked`
    or `uv export --locked` checks the lock itself before it uses it. Nothing before the
    first completed check may rewrite the lock (`_refreshes`) or name the file
    (`_names_lock`), so each check is made on the lock the commit brought (overseer F8).
    Such a command is reported when a check follows it: in a job that never checks the
    lock, a `uv` in a quoted string is not taken for a rewrite.
    """
    bad = _env_problems(workflow.get("env"), f"{name}: workflow")
    for job_id, job in (workflow.get("jobs") or {}).items():
        bad += _job_env_problems(job, f"{name}:{job_id}: job")
        defaults = _run_defaults(workflow, job)
        steps = job.get("steps") or []
        if job.get("continue-on-error") and any(
            uv_commands(str(s.get("run") or "")) for s in steps
        ):
            bad.append(f"{name}:{job_id}: a job that uses uv sets continue-on-error")
        checked = False
        uncredited = False  # an earlier check the scan can't establish
        rewrites: list[str] = []  # before the first completed check, reported at a check
        for n, step in enumerate(steps, 1):
            bad += _env_problems(step.get("env"), f"{name}:{job_id} step {n}:")
            after_failure = _after_failure(step.get("if"))
            here = False  # an established check earlier in this step
            if not checked and _names_lock(step):
                rewrites.append(f"{name}:{job_id} step {n}: {_TOUCHES}")
            for cmd in uv_commands(str(step.get("run") or "")):
                sub, opts = cmd[0], cmd[1:]
                where = f"{name}:{job_id} step {n}: uv {' '.join(cmd)}"
                if sub == _UNREAD:
                    bad.append(f"{where}: {_UNREAD_WHY}")
                    continue
                if _refreshes(cmd) and not checked and not here:
                    rewrites.append(f"{where}: {_REWRITES}")
                if sub == "sync" and ("--locked" not in opts or "--frozen" in opts):
                    bad.append(f"{where}: a sync without --locked")
                elif _is_check(cmd):
                    bad += rewrites
                    rewrites = []
                    here = here or _completes(step, defaults)
                    checked = checked or _always_reached(step, defaults)
                    uncredited = uncredited or not _always_reached(step, defaults)
                elif (sub in {"run", "export"} or "--frozen" in opts) and not here:
                    if not checked:
                        why = " (an earlier check can be skipped or its failure ignored)"
                        bad.append(
                            f"{where}: uses uv.lock before a completed lock check"
                            + (why if uncredited else "")
                        )
                    elif after_failure:
                        bad.append(f"{where}: uses uv.lock even after the lock check failed")
    return bad


def _workflows() -> list[Path]:
    return sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])


def test_every_workflow_job_checks_the_lock_before_it_uses_it() -> None:
    bad = []
    syncs = 0
    for path in _workflows():
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        bad += lock_problems(workflow, path.name)
        for job in (workflow.get("jobs") or {}).values():
            for step in job.get("steps") or []:
                syncs += sum(c[0] == "sync" for c in uv_commands(str(step.get("run") or "")))
    assert syncs >= 10, (
        f"only {syncs} `uv sync` steps found: the scan is looking in the wrong place"
    )
    assert bad == []


@pytest.mark.parametrize(
    ("script", "code"),
    [
        ("uv sync --locked  # note", "uv sync --locked"),
        ('echo "a #b" # c', 'echo "a #b"'),
        ("echo 'a #b' # c", "echo 'a #b'"),
        ('echo "q\\" #b" # c', 'echo "q\\" #b"'),
        ("echo a\\ #b # c", "echo a\\ #b"),
        ("echo a#b ${#x}", "echo a#b ${#x}"),
        ("# all\nuv run x", "\nuv run x"),
        # Overseer F12 (#274): from an unquoted `$'` on, nothing is dropped as a comment.
        ("echo $'it\\'s #1' # c", "echo $'it\\'s #1' # c"),
        ("echo $$'\\' ; echo ' # x'; uv run y", "echo $$'\\' ; echo ' # x'; uv run y"),
        ("a # b\necho $'x' # c\n# d", "a\necho $'x' # c\n# d"),
        ("echo \\$'a' # c", "echo \\$'a'"),
        ("echo \"$\"'a' # c", "echo \"$\"'a'"),
        # Overseer F16 (#274): a continuation is removed, not replaced by a space, except
        # inside single quotes.
        ("uv sy\\\nnc --frozen", "uv sync --frozen"),
        ('echo "a\\\nb"', 'echo "ab"'),
        ("echo 'a\\\nb'", "echo 'a\\\nb'"),
        ("a\\\n#b # c", "a#b"),
        ("echo $'x' uv lo\\\nck", "echo $'x' uv lock\n'x' uv lo\\\nck"),
    ],
)
def test_comments_are_dropped_outside_quotes_only(script: str, code: str) -> None:
    assert _code(script) == code


@pytest.mark.parametrize(
    ("script", "commands"),
    [
        # Overseer F15 (#274): a background `&` separates; a redirect's `&` doesn't.
        ("uv sync & uv run --locked x", [["sync"], ["run", "--locked", "x"]]),
        ("uv sync --locked 2>&1", [["sync", "--locked", "2>&1"]]),
        ("uv sync &> s.log --locked", [["sync"]]),
        ("uv sync --locked >&2", [["sync", "--locked", ">&2"]]),
        ("uv lock |& tee l.log", [["lock"]]),
    ],
)
def test_uv_commands_split_at_command_boundaries(script: str, commands: list) -> None:
    assert uv_commands(script) == commands


def _steps(*steps: dict) -> dict:
    return {"jobs": {"j": {"steps": list(steps)}}}


def _job(*runs: str, env: dict[str, str] | None = None) -> dict:
    job: dict = {"steps": [{"run": r} for r in runs]}
    if env:
        job["env"] = env
    return {"jobs": {"j": job}}


@pytest.mark.parametrize(
    ("workflow", "why"),
    [
        (_job("uv sync --frozen", "uv run --frozen pytest"), "a sync without --locked"),
        (_job("uv sync"), "a sync without --locked"),
        (_job("uv run --frozen pytest"), "before a completed lock check"),
        (_job("uv export --no-emit-workspace > r.txt"), "before a completed lock check"),
        (_job("uv --project node sync --frozen"), "a sync without --locked"),
        (_job("echo hi && uv sync --frozen"), "a sync without --locked"),
        (_job("uv sync \\\n  --frozen"), "a sync without --locked"),
        (_job("uv run --frozen x", "uv sync --locked"), "before a completed lock check"),
        (_job("uv sync --locked", env={"UV_FROZEN": "1"}), "UV_FROZEN"),
        ({"env": {"UV_FROZEN": "1"}, "jobs": {}}, "UV_FROZEN"),
        (
            {"jobs": {"j": {"steps": [{"run": "uv sync --locked", "env": {"UV_FROZEN": "1"}}]}}},
            "UV_FROZEN",
        ),
        (_job('echo "x" #note', "uv sync --frozen"), "a sync without --locked"),
        (_job("echo a#b; uv sync --frozen"), "a sync without --locked"),
        (
            _steps(
                {"run": "uv sync --locked", "if": "github.event_name == 'push'"},
                {"run": "uv run --frozen pytest"},
            ),
            "before a completed lock check",
        ),
        (
            _steps({"run": "uv lock --check", "if": "success()"}, {"run": "uv export --frozen"}),
            "before a completed lock check",
        ),
        (
            _steps(
                {"run": "uv sync --locked", "continue-on-error": True},
                {"run": "uv run --frozen pytest"},
            ),
            "can be skipped or its failure ignored",
        ),
        (
            _job("uv sync --locked || true", "uv run --frozen pytest"),
            "can be skipped or its failure ignored",
        ),
        (
            _job("uv sync --locked | tee sync.log", "uv run --frozen pytest"),
            "can be skipped or its failure ignored",
        ),
        (
            _steps({"run": "uv sync --locked"}, {"run": "uv run --frozen x", "if": "Always()"}),
            "after the lock check failed",
        ),
        (
            _steps(
                {"run": "uv sync --locked"}, {"run": "uv run --frozen report", "if": "always()"}
            ),
            "after the lock check failed",
        ),
        (
            _steps(
                {"run": "uv sync --locked"},
                {"run": "uv run --frozen x", "if": "${{ failure() || cancelled() }}"},
            ),
            "after the lock check failed",
        ),
        (
            _steps({"run": "uv sync --locked"}, {"run": "uv run --frozen x", "if": "!cancelled()"}),
            "after the lock check failed",
        ),
        # Overseer F1 (#274): a check bash can skip, or continue past after it fails.
        (
            _job("set +e\nuv sync --locked\necho done", "uv run --frozen pytest"),
            "can be skipped or its failure ignored",
        ),
        (
            _job("test -f ci.flag && uv sync --locked\necho done", "uv run --frozen pytest"),
            "can be skipped or its failure ignored",
        ),
        (
            _job("test -f ci.flag && uv sync --locked", "uv run --frozen pytest"),
            "can be skipped or its failure ignored",
        ),
        (
            _job("set +e\nuv sync --locked\nuv run --frozen pytest"),
            "can be skipped or its failure ignored",
        ),
        (
            _steps({"run": "uv sync --locked\nuv run --frozen x", "if": "always()"}),
            "can be skipped or its failure ignored",
        ),
        (_job("! uv sync --locked", "uv run --frozen x"), "can be skipped or its failure ignored"),
        (_job("uv sync --locked &", "uv run --frozen x"), "can be skipped or its failure ignored"),
        (
            _job("uv sync --locked; true", "uv run --frozen x"),
            "can be skipped or its failure ignored",
        ),
        (
            _job("uv sync --locked > s.log", "uv run --frozen x"),
            "can be skipped or its failure ignored",
        ),
        (
            _job("{ uv sync --locked || true; }", "uv run --frozen x"),
            "can be skipped or its failure ignored",
        ),
        # Overseer F2 (#274): `--locked` for the launched program, not for uv.
        (_job("uv run --frozen pytest --locked"), "before a completed lock check"),
        (_job("uv run --frozen -- tool --locked"), "before a completed lock check"),
        (_job("uv tool run x --locked", "uv run --frozen x"), "before a completed lock check"),
        (_job("uv run --with x --locked pytest"), "before a completed lock check"),
        # Self-review (#274): a check uv skips, or aims at another project.
        (_job("uv run --locked --no-sync pytest", "uv run --frozen x"), "before a completed"),
        (_job("uv run --locked --no-project x", "uv run --frozen x"), "before a completed"),
        (_job("uv sync --locked --project other", "uv run --frozen x"), "before a completed"),
        (_job("uv --directory other sync --locked", "uv run --frozen x"), "before a completed"),
        (_job("uv lock --check --script s.py", "uv run --frozen x"), "before a completed"),
        (_job("uv sync --locked", env={"UV_NO_SYNC": "1"}), "UV_NO_SYNC"),
        (_job("uv sync --locked", env={"UV_PROJECT": "other"}), "UV_PROJECT"),
        (
            _steps(
                {"run": "uv sync --locked", "working-directory": "other"},
                {"run": "uv run --frozen x"},
            ),
            "before a completed",
        ),
        (
            _steps(
                {"run": "uv sync --locked", "shell": "sh -c true {0}"}, {"run": "uv run --frozen x"}
            ),
            "before a completed",
        ),
        (
            {
                "defaults": {"run": {"shell": "sh -c true {0}"}},
                "jobs": {
                    "j": {"steps": [{"run": "uv sync --locked"}, {"run": "uv run --frozen x"}]}
                },
            },
            "before a completed",
        ),
        # Self-review (#274): a `#` inside quotes is not a comment.
        (_job('echo "build #1"; uv run --frozen pytest'), "before a completed"),
        (_job("echo 'a #b'\nuv sync --frozen"), "a sync without --locked"),
        (_job("echo ${#PATH}; uv run --frozen x"), "before a completed"),
        # Overseer F3 (#274): a consumer inside grouping or command substitution.
        (_job("out=$(uv run --frozen python -V)"), "before a completed lock check"),
        (_job("{ uv run --frozen x; }"), "before a completed lock check"),
        (_job("(cd node && uv export --frozen)"), "before a completed lock check"),
        (
            {"jobs": {"j": {"continue-on-error": True, "steps": [{"run": "uv sync --locked"}]}}},
            "sets continue-on-error",
        ),
        # Overseer F4 (#274): a check that only prints help or a version exits 0 unchecked.
        (_job("uv sync --locked --help", "uv run --frozen x"), "before a completed"),
        (_job("uv lock --check -h", "uv run --frozen x"), "before a completed"),
        (_job("uv -V sync --locked", "uv run --frozen x"), "before a completed"),
        (_job("uv run --locked --version x", "uv export --frozen"), "before a completed"),
        (_job("uv sync --locked -qh", "uv run --frozen x"), "before a completed"),
        (_job("uv -qV sync --locked", "uv run --frozen x"), "before a completed"),
        # Overseer F11 (#274): settings display prints and exits 0 on a stale lock.
        (_job("uv --show-settings sync --locked", "uv run --frozen x"), "before a completed"),
        (_job("uv sync --locked --show-settings", "uv run --frozen x"), "before a completed"),
        (_job("uv run --locked --show-settings x", "uv export --frozen"), "before a completed"),
        (_job("uv lock --check --show-settings", "uv run --frozen x"), "before a completed"),
        # Overseer F12 (#274): an escaped quote inside ANSI-C quotes doesn't hide a consumer.
        (_job("echo $'a\\'b #x'; uv run --frozen pytest"), "before a completed"),
        # Self-review (#274): dash, and bash's `$$'`, read an ordinary quote there.
        (
            _steps({"run": "echo $'a\\' ; echo ' # x'; uv run --frozen y", "shell": "sh"}),
            "before a completed",
        ),
        (_job("echo $$'\\' ; echo ' # x'; uv run --frozen x"), "before a completed"),
        # Self-review (#274): a print-only or skipping option after a `uv run` option value.
        (_job("uv run --locked --with x --show-settings y", "uv run --frozen z"), "before a"),
        (_job("uv run --locked --with x --help y", "uv run --frozen z"), "before a"),
        (_job("uv run --locked --with x --no-sync y", "uv run --frozen z"), "before a"),
        # Overseer F5 (#274): uv's UV_WORKING_DIR alias, and any case (Windows).
        (_job("uv sync --locked", env={"UV_WORKING_DIR": "other"}), "UV_WORKING_DIR"),
        (_job("uv sync --locked", env={"uv_frozen": "1"}), "uv_frozen"),
        (_job("uv sync --locked", env={"Uv_Working_Directory": "x"}), "Uv_Working_Directory"),
        # Overseer F6 (#274): a status function other than a plain success() drops the guard.
        (
            _steps({"run": "uv sync --locked"}, {"run": "uv run --frozen x", "if": "!success()"}),
            "after the lock check failed",
        ),
        (
            _steps(
                {"run": "uv sync --locked"},
                {"run": "uv run --frozen x", "if": "${{ !success() }}"},
            ),
            "after the lock check failed",
        ),
        (
            _steps(
                {"run": "uv sync --locked"},
                {"run": "uv run --frozen x", "if": "success() || github.event_name == 'push'"},
            ),
            "after the lock check failed",
        ),
        # Overseer F7 (#274): uv invoked as uv.exe or by a path.
        (_job("uv.exe run --frozen pytest"), "before a completed lock check"),
        (_job("/opt/bin/uv export --frozen"), "before a completed lock check"),
        (_job("C:\\tools\\UV.EXE run --frozen x"), "before a completed lock check"),
        (_job("uv.exe sync --frozen"), "a sync without --locked"),
        # Overseer F9 (#274): a global option's value named like a subcommand.
        (_job("uv --cache-dir lock sync --frozen"), "a sync without --locked"),
        (_job("uv --color always run --frozen x"), "before a completed lock check"),
        (_job("uv --bogus sync lock", "uv sync --locked"), "can't read this uv command"),
        # Self-review (#274): a value the word split breaks up, so the command can't be read.
        (_job("uv --cache-dir ${{ runner.temp }}/c lock"), "can't read this uv command"),
        (_job("uv --cache-dir $(pwd)/c sync"), "can't read this uv command"),
        (_job('uv --cache-dir "my cache" lock'), "can't read this uv command"),
        (_job('uv --cache-dir "" lock'), "can't read this uv command"),
        (_job('uv --project "a b" sync --frozen'), "can't read this uv command"),
        # Overseer F15 (#274): a lone `&` ends a command, so the next one's options aren't its.
        (_job("uv sync & uv run --locked x"), "a sync without --locked"),
        (_job("uv sync&uv sync --locked"), "a sync without --locked"),
        # Overseer F16 (#274): a continuation inside a word.
        (_job("uv sy\\\nnc --frozen"), "a sync without --locked"),
        (_job("uv ru\\\nn x"), "before a completed lock check"),
        # Self-review (#274): in the `$'` tail a comment's trailing backslash ends no line.
        (_job("echo $'a'\nuv sync # note \\\nuv sync --locked"), "a sync without --locked"),
        # Self-review (#274): dash reads `&>` as `&` then a redirect.
        (
            _steps({"run": "uv sync &>/dev/null --locked", "shell": "sh"}),
            "a sync without --locked",
        ),
        # Overseer F10 (#274): the job container's environment.
        (
            {
                "jobs": {
                    "j": {
                        "container": {"image": "python:3.12", "env": {"UV_FROZEN": "1"}},
                        "steps": [{"run": "uv sync --locked"}],
                    }
                }
            },
            "job container: env sets UV_FROZEN",
        ),
    ],
)
def test_the_scan_finds_an_unchecked_lock(workflow: dict, why: str) -> None:
    bad = lock_problems(workflow, "w.yml")
    assert bad, "the scan missed it"
    assert why in bad[0]


# Overseer F8 (#274): the lock is regenerated, or the file named, before its first check.
# Reported alongside any other problem the command causes, so not necessarily first.
@pytest.mark.parametrize(
    ("workflow", "why"),
    [
        (_job("uv lock", "uv sync --locked", "uv run --frozen x"), "may rewrite uv.lock"),
        (_job("uv lock --upgrade && uv sync --locked"), "may rewrite uv.lock"),
        (_job("uv --offline lock", "uv lock --check"), "may rewrite uv.lock"),
        (_job("uv add httpx", "uv sync --locked"), "may rewrite uv.lock"),
        (_job("uv remove httpx", "uv sync --locked"), "may rewrite uv.lock"),
        (_job("uv version --bump patch", "uv sync --locked"), "may rewrite uv.lock"),
        (_job("uv tree", "uv sync --locked"), "may rewrite uv.lock"),
        (_job("uv run python -V", "uv sync --locked"), "may rewrite uv.lock"),
        (_job("uv export -o r.txt", "uv sync --locked"), "may rewrite uv.lock"),
        (
            _steps(
                {"run": "uv sync --locked", "if": "matrix.a == 1"},
                {"run": "uv lock"},
                {"run": "uv sync --locked"},
            ),
            "may rewrite uv.lock",
        ),
        (_job("git checkout origin/main -- uv.lock", "uv sync --locked"), "names uv.lock"),
        (_job("cp ci/uv.lock .", "uv sync --locked"), "names uv.lock"),
        (_job('curl -o "uv.lock" https://example.invalid', "uv sync --locked"), "names uv.lock"),
        (_job("echo x >uv.lock", "uv sync --locked"), "names uv.lock"),
        (_job("git show HEAD~1:uv.lock > l", "uv sync --locked"), "names uv.lock"),
        (_job("git checkout v1 -- UV.LOCK", "uv sync --locked"), "names uv.lock"),
        (
            _job("echo \"k=${{ hashFiles('**/uv.lock') }}\" >> o", "uv sync --locked"),
            "names uv.lock",
        ),
        (_job("cat uv.lock && uv lock --check"), "names uv.lock"),
        # Overseer F9 (#274): `sync` here is the cache directory; the command is `uv lock`.
        (_job("uv --cache-dir sync lock", "uv sync --locked"), "may rewrite uv.lock"),
        (_job("uv --project . --cache-dir run lock", "uv lock --check"), "may rewrite uv.lock"),
        # Self-review (#274): `uv check` and `uv audit` lock the project by default.
        (_job("uv check", "uv sync --locked"), "may rewrite uv.lock"),
        (_job("uv --python-fetch manual audit", "uv sync --locked"), "may rewrite uv.lock"),
    ],
)
def test_the_scan_finds_a_rewrite_before_the_first_check(workflow: dict, why: str) -> None:
    assert any(why in b for b in lock_problems(workflow, "w.yml"))


@pytest.mark.parametrize(
    "workflow",
    [
        _job(
            "uv sync --locked  # comment --frozen", "uv run --frozen pytest", "uv export --frozen"
        ),
        _job("uv lock --check --offline", "uv build --package seriatim-node"),
        _job("uv run --locked pytest"),
        _job("echo uv --frozen", "python3 -I x.py"),
        {"jobs": {"j": {"uses": "./other.yml"}}},
        _steps({"run": "uv sync --locked"}, {"run": "uv run --frozen x", "if": "matrix.a == 1"}),
        _steps({"run": "uv sync --locked"}, {"run": "uv run --locked x", "if": "always()"}),
        _steps({"run": "uv sync --locked"}, {"run": "docker ps", "if": "always()"}),
        _steps(
            {"run": "uv sync --locked", "if": "runner.os == 'Linux'"}, {"run": "uv run --locked x"}
        ),
        _steps({"run": "uv sync --locked && uv run --frozen x", "if": "matrix.os == 1"}),
        _steps({"run": "uv sync --locked && uv run --frozen x", "if": "always()"}),
        _job("uv --offline sync --locked --no-install-workspace", "uv run --frozen x"),
        _job('echo "build #1"', "uv sync --locked", "uv run --frozen pytest  # done"),
        {
            "defaults": {"run": {"shell": "bash"}},
            "jobs": {"j": {"steps": [{"run": "uv sync --locked"}, {"run": "uv run --frozen x"}]}},
        },
        _job("uv sync --locked", "out=$(uv run --frozen python -V)"),
        _job("uv run --locked -- tool --frozen"),
        _job("uv sync --locked", "uv run --frozen pytest | tee out.log"),
        _steps({"run": "uv sync --locked"}, {"run": "uv run --frozen x", "if": "${{ success() }}"}),
        _job("uv sync --locked", env={"UV_CACHE_DIR": "c"}),
        _job("uvicorn app:x", "uvx ruff check"),
        _job("uv sync --locked -q", "uv run --frozen -v x"),
        # Overseer F8 (#274): after the first completed check, and what isn't a rewrite.
        _job("uv sync --locked", "uv lock", "uv run --frozen x"),
        _job("uv lock --check", "sha256sum uv.lock"),
        _job("uv lock --dry-run", "uv sync --locked"),
        _job("uv version --help", "uv lock --help", "uv sync --locked"),
        _job("echo myuv.lock uv.locks", "uv sync --locked"),
        _job("ls  # uv.lock", "uv sync --locked"),
        _job("uv tool run x", "uv pip list", "uv sync --locked"),
        _job("python3 -c 'print(f\"uv {version} ok\")'"),
        _job("uv lock", "git diff --exit-code uv.lock"),
        _job("uv lock --check && git diff --exit-code uv.lock"),
        _job("uv sync --locked\ncp uv.lock out/"),
        # Overseer F9-F10 (#274): global option values, and a container without env.
        _job("uv --cache-dir lock sync --locked", "uv run --frozen x"),
        _job("uv --color=never -qq sync --locked", "uv run --frozen x"),
        _job("uv --isolated --no-system-certs sync --locked", "uv check --frozen"),
        # Overseer F11, F13 (#274): settings display isn't a rewrite; the hidden --no-color.
        _job("uv --show-settings lock", "uv sync --locked"),
        _job("uv --no-color sync --locked", "uv run --frozen x"),
        {"jobs": {"j": {"container": "python:3.12", "steps": [{"run": "uv sync --locked"}]}}},
        {
            "jobs": {
                "j": {
                    "container": {"image": "python:3.12", "env": {"UV_CACHE_DIR": "c"}},
                    "steps": [{"run": "uv sync --locked"}],
                }
            }
        },
    ],
)
def test_the_scan_passes_a_checked_lock(workflow: dict) -> None:
    assert lock_problems(workflow, "w.yml") == []


def _offline(opts: list[str]) -> bool:
    """uv is told to run offline and nothing in the command can turn it back on. uv 0.11.19
    takes the later of `--offline` and `--no-offline`; the scan ignores the order and
    refuses credit whenever `--no-offline` appears, the safe direction (overseer F14, #274)."""
    names = {w.split("=")[0] for w in opts}
    return "--offline" in names and "--no-offline" not in names


def release_problems(workflow: dict) -> list[str]:
    """Each build job that can build without a completed offline lock check before it."""
    bad = []
    builders = 0
    for job_id, job in (workflow.get("jobs") or {}).items():
        steps = job.get("steps") or []
        if not any(
            c[0] == "build" or (c[0] == _UNREAD and "build" in c)
            for s in steps
            for c in uv_commands(str(s.get("run") or ""))
        ):
            continue
        builders += 1
        defaults = _run_defaults(workflow, job)
        if builders == 1:  # the workflow's env reaches every build job; report it once
            bad += _env_problems(workflow.get("env"), "workflow")
        bad += _job_env_problems(job, f"job {job_id}")
        if job.get("continue-on-error"):
            bad.append(f"job {job_id} sets continue-on-error")
        checked = False
        rewrites: list[str] = []
        for n, step in enumerate(steps, 1):
            bad += _env_problems(step.get("env"), f"job {job_id} step {n}")
            after_failure = _after_failure(step.get("if"))
            here = False
            if not checked and _names_lock(step):
                rewrites.append(f"job {job_id} step {n} {_TOUCHES}")
            for cmd in uv_commands(str(step.get("run") or "")):
                opts = _uv_options(cmd)
                if cmd[0] == _UNREAD:
                    bad.append(f"job {job_id} step {n}: uv {' '.join(cmd[1:])}: {_UNREAD_WHY}")
                    continue
                if _refreshes(cmd) and not checked and not here:
                    rewrites.append(f"job {job_id} step {n}: uv {' '.join(cmd)} {_REWRITES}")
                if _is_check(cmd) and cmd[0] == "lock" and "--check" in opts and _offline(opts):
                    bad += rewrites
                    rewrites = []
                    here = here or _completes(step, defaults)
                    checked = checked or _always_reached(step, defaults)
                elif cmd[0] == "build" and not here:
                    if checked and after_failure:
                        bad.append(f"job {job_id} builds even after the lock check failed")
                    elif not checked:
                        bad.append(
                            f"job {job_id} builds without a completed "
                            "`uv lock --check --offline` before it"
                        )
    if not builders:
        bad.append("no `uv build` step")
    return bad


def test_the_release_checks_the_lock_offline_before_it_builds() -> None:
    workflow = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))
    assert release_problems(workflow) == []


_BUILD = {"run": "uv build --package seriatim-node"}
_CHECK = {"run": "uv lock --check --offline"}


@pytest.mark.parametrize(
    ("workflow", "why"),
    [
        (_steps(_BUILD), "without a completed"),
        (_steps(_BUILD, _CHECK), "without a completed"),
        (_steps({**_CHECK, "if": "github.ref_type == 'tag'"}, _BUILD), "without a completed"),
        (_steps({**_CHECK, "continue-on-error": True}, _BUILD), "without a completed"),
        (_steps({"run": "uv lock --check --offline || true"}, _BUILD), "without a completed"),
        (_steps({"run": "uv lock --check"}, _BUILD), "without a completed"),
        (_steps(_CHECK, {**_BUILD, "if": "always()"}), "even after the lock check failed"),
        (
            _steps(_CHECK, {**_BUILD, "if": "failure() || cancelled()"}),
            "even after the lock check failed",
        ),
        (_steps({"run": "uv build && uv lock --check --offline"}), "without a completed"),
        (
            _steps({"run": "set +e\nuv lock --check --offline\necho ok"}, _BUILD),
            "without a completed",
        ),
        (_steps({"run": "set +e\nuv lock --check --offline\nuv build"}), "without a completed"),
        (
            _steps({"run": 'test -n "$TAG" && uv lock --check --offline\nuv build'}),
            "without a completed",
        ),
        (_steps({"run": "uv lock --check --offline | tee l.log"}, _BUILD), "without a completed"),
        (
            {"jobs": {"j": {"continue-on-error": True, "steps": [_CHECK, _BUILD]}}},
            "continue-on-error",
        ),
        (_steps(_CHECK), "no `uv build` step"),
        (_steps({"run": "uv lock --check --offline --directory x"}, _BUILD), "without a completed"),
        (
            _steps({**_CHECK, "working-directory": "elsewhere"}, _BUILD),
            "without a completed",
        ),
        ({"jobs": {"j": {"env": {"UV_PROJECT": "x"}, "steps": [_CHECK, _BUILD]}}}, "UV_PROJECT"),
        (_steps(_CHECK, {**_BUILD, "env": {"UV_NO_SYNC": "1"}}), "UV_NO_SYNC"),
        # Overseer F4-F7 (#274), as in the CI scan.
        (_steps({"run": "uv lock --check --offline --help"}, _BUILD), "without a completed"),
        (_steps({"run": "uv lock --check --offline -qh"}, _BUILD), "without a completed"),
        # Overseer F11 (#274): settings display prints and exits 0 on a stale lock.
        (
            _steps({"run": "uv lock --check --offline --show-settings"}, _BUILD),
            "without a completed",
        ),
        (
            _steps({"run": "uv --show-settings lock --check --offline"}, _BUILD),
            "without a completed",
        ),
        # Overseer F14 (#274): any `--no-offline` voids the credit, in either order.
        (
            _steps({"run": "uv lock --check --offline --no-offline"}, _BUILD),
            "without a completed",
        ),
        (
            _steps({"run": "uv lock --check --no-offline --offline"}, _BUILD),
            "without a completed",
        ),
        (
            _steps({"run": "uv --no-offline lock --check --offline"}, _BUILD),
            "without a completed",
        ),
        (
            {"env": {"UV_WORKING_DIR": "x"}, "jobs": {"j": {"steps": [_CHECK, _BUILD]}}},
            "UV_WORKING_DIR",
        ),
        (_steps(_CHECK, {**_BUILD, "env": {"UV_WORKING_DIR": "x"}}), "UV_WORKING_DIR"),
        (_steps(_CHECK, {**_BUILD, "env": {"uv_project": "x"}}), "uv_project"),
        (_steps(_CHECK, {**_BUILD, "if": "${{ !success() }}"}), "even after the lock check failed"),
        (_steps({"run": "uv.exe build --package seriatim-node"}), "without a completed"),
        (_steps({"run": "/usr/local/bin/uv build"}), "without a completed"),
        # Overseer F9-F10 (#274): a global option's value, and the job container's env.
        (_steps({"run": "uv --cache-dir lock build"}), "without a completed"),
        (_steps(_CHECK, {"run": "uv --bogus x build"}), "can't read this uv command"),
        (
            {
                "jobs": {
                    "j": {
                        "container": {"image": "python:3.12", "env": {"UV_FROZEN": "1"}},
                        "steps": [_CHECK, _BUILD],
                    }
                }
            },
            "job j container: env sets UV_FROZEN",
        ),
    ],
)
def test_the_release_scan_finds_an_unchecked_build(workflow: dict, why: str) -> None:
    bad = release_problems(workflow)
    assert bad, "the scan missed it"
    assert why in bad[0]


@pytest.mark.parametrize(
    ("workflow", "why"),
    [
        (_steps({"run": "uv lock"}, _CHECK, _BUILD), "may rewrite uv.lock"),
        (_steps({"run": "uv lock && uv lock --check --offline && uv build"}), "may rewrite"),
        (_steps({"run": "uv sync"}, _CHECK, _BUILD), "may rewrite uv.lock"),
        (_steps({"run": "uv version --bump minor"}, _CHECK, _BUILD), "may rewrite uv.lock"),
        (_steps({"run": "git checkout v1 -- uv.lock"}, _CHECK, _BUILD), "names uv.lock"),
        (_steps({"run": "uv lock --check"}, {"run": "uv lock"}, _CHECK, _BUILD), "may rewrite"),
        # Overseer F9 (#274): `build` here is the cache directory; the command is `uv lock`.
        (_steps({"run": "uv --cache-dir build lock"}, _CHECK, _BUILD), "may rewrite uv.lock"),
        # Overseer F15 (#274): a background `uv lock` before an offline check in the step.
        (_steps({"run": "uv lock & uv lock --check --offline"}, _CHECK, _BUILD), "may rewrite"),
        # Overseer F16 (#274): `lock` split across a continuation.
        (_steps({"run": "uv lo\\\nck"}, _CHECK, _BUILD), "may rewrite uv.lock"),
    ],
)
def test_the_release_scan_finds_a_rewrite_before_the_check(workflow: dict, why: str) -> None:
    assert any(why in b for b in release_problems(workflow))


@pytest.mark.parametrize(
    "workflow",
    [
        _steps(_CHECK, {**_BUILD, "if": "success()"}),
        _steps({"run": "uv lock --check --offline && uv build", "if": "always()"}),
        _steps(_CHECK, {"run": "uv lock"}, _BUILD),
        _steps(_CHECK, {"run": "sha256sum uv.lock"}, _BUILD),
        _steps(
            {"run": "uv lock --check --offline && git diff --exit-code uv.lock"}, _CHECK, _BUILD
        ),
        _steps({"run": "uv sync --locked"}, _CHECK, _BUILD),
        # Overseer F13 (#274): uv's hidden --no-color is a known global flag.
        _steps({"run": "uv --no-color lock --check --offline"}, _BUILD),
    ],
)
def test_the_release_scan_passes_a_checked_build(workflow: dict) -> None:
    assert release_problems(workflow) == []
