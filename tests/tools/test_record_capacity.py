"""The recording scripts, `tools/record_capacity.sh` and `tools/record_capacity.ps1`
(TD-slice-4b §2.7, "Recording on the nodes"): CP9, on each OS of the test matrix, with no
network.

The platform's script runs as the pasted line runs it, without the fetch: `.sh` as
`sh -s -- <args> < record_capacity.sh` on Linux and macOS, `.ps1` as
`& ([scriptblock]::Create((Get-Content -Raw record_capacity.ps1))) <args>` on Windows. It gets
the checkout's `HEAD` hash, `--source` a copy of `git archive HEAD`, and `--uv-archive` an
archive built here in the release's layout from the job's own `uv`, with its `--uv-sha256`;
under `UV_OFFLINE=1`, with the job's uv cache, this interpreter as `UV_PYTHON`, and a
temporary home. The archive URL and the real uv download are record-capacity.yml's.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from seriatim_node.capacity import load_recording
from seriatim_node.capture import check_sanitised

ROOT = Path(__file__).resolve().parents[2]
SH = ROOT / "tools" / "record_capacity.sh"
PS1 = ROOT / "tools" / "record_capacity.ps1"
WINDOWS = sys.platform == "win32"
NEXT_STEP = "Give this file to the dev session."
HASH_REFUSAL = (
    "record_capacity: give the commit's hash, 40 lower-case hex digits, as the first argument; "
    "nothing was run."
)
SYSCTLS = {
    "hw.optional.arm64",
    "hw.memsize",
    "iogpu.wired_limit_mb",
    "kern.memorystatus_vm_pressure_level",
}
PROFILES = (
    ".profile",
    ".bash_profile",
    ".bashrc",
    ".zprofile",
    ".zshrc",
    ".config/fish/config.fish",
    "Documents/PowerShell/Microsoft.PowerShell_profile.ps1",
    "Documents/WindowsPowerShell/Microsoft.PowerShell_profile.ps1",
)
TIMEOUT_S = 600


def _target() -> str | None:
    """The uv release target the platform's script picks, or None where it has none."""
    machine = platform.machine().lower()
    if WINDOWS:
        return "x86_64-pc-windows-msvc" if machine in {"amd64", "x86_64"} else None
    if sys.platform == "linux":
        return {
            "x86_64": "x86_64-unknown-linux-gnu",
            "aarch64": "aarch64-unknown-linux-gnu",
            "arm64": "aarch64-unknown-linux-gnu",
        }.get(machine)
    if sys.platform == "darwin":
        return "aarch64-apple-darwin" if machine == "arm64" else None
    return None


TARGET = _target()
pytestmark = pytest.mark.skipif(TARGET is None, reason="no uv release target the scripts pin")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _uv_archive(dest: Path, uv: Path) -> tuple[Path, str]:
    """`uv` packed in the release's layout: `uv-<target>/uv` in a `.tar.gz`, or `uv.exe` at
    the root of a `.zip` on Windows."""
    dest.mkdir(parents=True, exist_ok=True)
    if WINDOWS:
        path = dest / f"uv-{TARGET}.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(uv, "uv.exe")
    else:
        path = dest / f"uv-{TARGET}.tar.gz"
        with tarfile.open(path, "w:gz") as t, uv.open("rb") as f:
            info = t.gettarinfo(fileobj=f, arcname=f"uv-{TARGET}/uv")
            info.mode = 0o755
            t.addfile(info, f)
    return path, _sha256(path)


@dataclass(frozen=True)
class Checkout:
    head: str
    tar: bytes  # git archive HEAD
    uv_archive: Path
    uv_sha256: str
    uv_cache: str

    def source(self, dest: Path) -> Path:
        with tarfile.open(fileobj=io.BytesIO(self.tar)) as t:
            t.extractall(dest, filter="data")
        return dest


@pytest.fixture(scope="module")
def checkout(tmp_path_factory: pytest.TempPathFactory) -> Checkout:
    def git(*args: str) -> bytes:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=True).stdout

    uv = shutil.which("uv")
    assert uv is not None, "the job's uv is not on PATH"
    cache = subprocess.run([uv, "cache", "dir"], capture_output=True, text=True, check=True)
    archive, digest = _uv_archive(tmp_path_factory.mktemp("uv-release"), Path(uv))
    return Checkout(
        head=git("rev-parse", "HEAD").decode().strip(),
        tar=git("archive", "--format=tar", "HEAD"),
        uv_archive=archive,
        uv_sha256=digest,
        uv_cache=cache.stdout.strip(),
    )


@dataclass(frozen=True)
class Rig:
    root: Path
    work: Path  # the current directory, where the recording goes
    home: Path
    tmp: Path  # the scripts' TMPDIR (TEMP)
    marker: Path  # left by a fake curl or a fake uv, if either ever runs
    env: dict[str, str]

    def run(
        self,
        args: Sequence[str] = (),
        *,
        source: Path | None = None,
        uv_archive: Path | None = None,
        uv_sha256: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """The platform's script in the pasted line's form, without the fetch."""
        options = [
            (flag, str(value))
            for flag, value in (
                ("source", source),
                ("uv-archive", uv_archive),
                ("uv-sha256", uv_sha256),
            )
            if value is not None
        ]
        if WINDOWS:
            shell = shutil.which("powershell") or shutil.which("pwsh")
            assert shell is not None
            names = {"source": "-Source", "uv-archive": "-UvArchive", "uv-sha256": "-UvSha256"}
            words = [_ps_quote(a) for a in args]
            for flag, value in options:
                words += [names[flag], _ps_quote(value)]
            command = (
                f"& ([scriptblock]::Create((Get-Content -Raw {_ps_quote(str(PS1))}))) "
                + " ".join(words)
            )
            argv = [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "ByPass"]
            return subprocess.run(
                [*argv, "-Command", command],
                cwd=self.work,
                env=self.env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=TIMEOUT_S,
            )
        posix_args = list(args)
        for flag, value in options:
            posix_args += [f"--{flag}", value]
        with SH.open("rb") as script:
            done = subprocess.run(
                ["sh", "-s", "--", *posix_args],
                cwd=self.work,
                env=self.env,
                stdin=script,
                capture_output=True,
                timeout=TIMEOUT_S,
            )
        return subprocess.CompletedProcess(
            done.args,
            done.returncode,
            done.stdout.decode("utf-8", "replace"),
            done.stderr.decode("utf-8", "replace"),
        )

    def recordings(self) -> list[Path]:
        return sorted(self.work.glob("capacity-*.json"))

    def script_temp_left(self) -> list[Path]:
        return sorted(self.tmp.glob("record-capacity.*"))

    def profiles(self) -> dict[str, bytes | None]:
        return {
            p: (self.home / p).read_bytes() if (self.home / p).exists() else None for p in PROFILES
        }


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


@pytest.fixture
def rig(tmp_path: Path, checkout: Checkout) -> Rig:
    work, home, tmp, bin_dir = (tmp_path / n for n in ("work", "home", "tmp", "bin"))
    for d in (work, home, tmp, bin_dir):
        d.mkdir()
    for p in PROFILES:
        (home / p).parent.mkdir(parents=True, exist_ok=True)
        (home / p).write_text(f"# {p}, which the script must not change\n", encoding="utf-8")
    marker = tmp_path / "marker"
    # A clean machine: none of the job's uv, Python or sidecar settings, a home of its own.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("UV_", "PYTHON", "SERIATIM_", "VIRTUAL_ENV", "CONDA"))
    }
    env.update(
        UV_OFFLINE="1",
        UV_CACHE_DIR=checkout.uv_cache,
        UV_PYTHON=sys.executable,
        UV_PYTHON_INSTALL_DIR=str(tmp_path / "uv-python"),
        HOME=str(home),
    )
    if WINDOWS:
        env.update(USERPROFILE=str(home), TEMP=str(tmp), TMP=str(tmp))
    else:
        env["TMPDIR"] = str(tmp)
        # Nothing is fetched: a curl that runs leaves the marker and fails.
        curl = bin_dir / "curl"
        curl.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 7\n", encoding="utf-8")
        curl.chmod(0o755)
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    return Rig(tmp_path, work, home, tmp, marker, env)


def _assert_refused(rig: Rig, done: subprocess.CompletedProcess[str], sentence: str) -> None:
    """One sentence, a non-zero exit, no file, nothing fetched or run, nothing left behind."""
    assert done.returncode != 0, done.stdout + done.stderr
    assert (done.stdout + done.stderr).strip().splitlines() == [sentence]
    assert rig.recordings() == []
    assert not rig.marker.exists()
    assert rig.script_temp_left() == []


@pytest.mark.td("CP9")
def test_the_script_records_this_platform_and_leaves_only_the_recording(
    rig: Rig, checkout: Checkout
) -> None:
    profiles = rig.profiles()
    source = checkout.source(rig.root / "source")
    done = rig.run(
        [checkout.head],
        source=source,
        uv_archive=checkout.uv_archive,
        uv_sha256=checkout.uv_sha256,
    )
    assert done.returncode == 0, done.stdout + done.stderr

    files = rig.recordings()
    assert [f.name.startswith(f"capacity-{sys.platform}-") for f in files] == [True]
    (recorded,) = files
    assert sorted(rig.work.iterdir()) == [recorded]  # no temporary or partial file beside it
    doc = json.loads(recorded.read_text(encoding="utf-8"))
    rec = load_recording(recorded)
    assert check_sanitised(doc) == []
    assert rec.platform == sys.platform
    once = doc["once"]
    if sys.platform == "darwin":
        assert set(once) == {"which", "metal", "sysctl"}
        assert set(once["sysctl"]) == SYSCTLS
        assert rec.attempts == ()
    elif shutil.which("nvidia-smi", path=rig.env.get("PATH")) is None:
        # The recording the probes read as `none`: no GPU tool, nothing more run.
        assert once == {"which": {"nvidia-smi": None}}
        assert rec.attempts == ()
    else:  # a development host with an NVIDIA GPU
        assert rec.attempts != ()

    out = done.stdout
    lines = out.splitlines()
    shown = [line.removeprefix("Recorded: ") for line in lines if line.startswith("Recorded: ")]
    assert len(shown) == 1 and os.path.samefile(shown[0], recorded)
    assert f"platform: {sys.platform}" in lines  # the tool's summary
    assert lines[-1] == NEXT_STEP
    assert "#38" not in out + done.stderr

    assert rig.script_temp_left() == []
    assert rig.profiles() == profiles
    assert not rig.marker.exists()


@pytest.mark.td("CP9")
@pytest.mark.parametrize(
    "args",
    [[], ["0123456789abcdef0123456789abcdef0123456"], ["0123456789ABCDEF0123456789ABCDEF01234567"]],
    ids=["no-hash", "39-digits", "upper-case"],
)
def test_a_missing_or_malformed_hash_is_refused_before_anything_runs(
    rig: Rig, checkout: Checkout, args: list[str]
) -> None:
    done = rig.run(args, uv_archive=checkout.uv_archive, uv_sha256=checkout.uv_sha256)
    _assert_refused(rig, done, HASH_REFUSAL)


@pytest.mark.td("CP9")
def test_a_uv_archive_whose_checksum_differs_is_never_run(rig: Rig, checkout: Checkout) -> None:
    # A fake uv that leaves the marker if it ever runs. On Windows it is no executable at all,
    # so the check there is that the script's sentence is the only output.
    fake = rig.root / "fake"
    fake.mkdir()
    uv = fake / "uv"
    uv.write_text(f"#!/bin/sh\ntouch '{rig.marker}'\n", encoding="utf-8")
    uv.chmod(0o755)
    archive, digest = _uv_archive(rig.root / "fake-release", uv)
    other = f"{(int(digest, 16) ^ 1):064x}"
    source = checkout.source(rig.root / "source")
    done = rig.run([checkout.head], source=source, uv_archive=archive, uv_sha256=other)
    _assert_refused(
        rig,
        done,
        f"record_capacity: the uv archive's SHA-256 is not the one expected for {TARGET}; "
        "nothing was run.",
    )


@pytest.mark.td("CP9")
def test_a_lock_that_does_not_match_the_project_is_refused(rig: Rig, checkout: Checkout) -> None:
    source = checkout.source(rig.root / "source")
    pyproject = source / "node" / "pyproject.toml"
    text = pyproject.read_text(encoding="utf-8")
    # A dependency dropped: uv can tell offline, from its cache, that the lock no longer matches.
    line = '    "ifaddr==0.2.0",\n'
    assert line in text
    pyproject.write_text(text.replace(line, ""), encoding="utf-8")
    done = rig.run(
        [checkout.head],
        source=source,
        uv_archive=checkout.uv_archive,
        uv_sha256=checkout.uv_sha256,
    )
    assert done.returncode != 0
    assert "--locked" in done.stderr  # uv's own refusal
    assert done.stderr.strip().splitlines()[-1] == (
        "record_capacity: uv could not install the dependencies from uv.lock; nothing was recorded."
    )
    assert rig.recordings() == []
    assert rig.script_temp_left() == []


@pytest.mark.td("CP9")
def test_shellcheck_passes_on_the_sh_script() -> None:
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        # Preinstalled on the ubuntu runner, so there a missing shellcheck is a failure.
        assert sys.platform != "linux", "shellcheck is not installed"
        pytest.skip("shellcheck runs on ubuntu, where it is preinstalled")
    done = subprocess.run([shellcheck, str(SH)], capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
