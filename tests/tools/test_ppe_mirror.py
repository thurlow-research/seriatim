"""Tests for tools/ci/ppe_mirror.py, the PPE's GHCR mirror plan (#333)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("ppe_mirror", ROOT / "tools/ci/ppe_mirror.py")
pm = importlib.util.module_from_spec(_spec)
sys.modules["ppe_mirror"] = pm
_spec.loader.exec_module(pm)

D1 = "sha256:" + "1" * 64
D2 = "sha256:" + "2" * 64
OLLAMA = f"ollama/ollama:0.40.21@{D1}"
PYTHON = f"python:3.12.16-slim-trixie@{D2}"


def compose(*refs: str) -> str:
    return "services:\n" + "".join(f"  s{i}:\n    image: {r}\n" for i, r in enumerate(refs))


def test_the_repository_files_agree():
    """ppe/compose.yaml pins exactly the upstream file's images (Dependabot bumps both)."""
    up = (ROOT / "ppe/upstream/compose.yaml").read_text(encoding="utf-8")
    pm.check(up, (ROOT / "ppe/compose.yaml").read_text(encoding="utf-8"))
    assert {i.repo for i in pm.upstream(up)} == set(pm.SOURCES)


def test_plan_copies_by_digest_to_the_mirror():
    assert pm.plan(compose(OLLAMA, PYTHON)) == [
        f"docker://docker.io/ollama/ollama@{D1}\tdocker://ghcr.io/thurlow-research/ollama:0.40.21\t{D1}",
        f"docker://docker.io/library/python@{D2}\t"
        f"docker://ghcr.io/thurlow-research/python:3.12.16-slim-trixie\t{D2}",
    ]


def test_a_repeated_identical_pin_is_planned_once():
    assert len(pm.plan(compose(OLLAMA, OLLAMA))) == 1


def test_trailing_comment_is_ignored():
    assert pm.references(f"    image: {OLLAMA}  # pinned\n") == [OLLAMA]


@pytest.mark.parametrize(
    "ref",
    [
        "ollama/ollama:0.40.21",  # no digest
        f"ollama/ollama@{D1}",  # no tag
        f"ollama/ollama:0.40.21@sha256:{'1' * 63}",  # short digest
        f"evil/ollama:1@{D1}",  # not an allowed repository
        f"docker.io/ollama/ollama:1@{D1}",  # registry spelled out: not the allowlisted form
        f"ghcr.io/thurlow-research/ollama:1@{D1}",  # a mirror name is not an upstream source
        f"ollama/ollama:$(id)@{D1}",  # shell text in the tag
    ],
)
def test_upstream_refuses(ref):
    with pytest.raises(pm.MirrorError):
        pm.upstream(compose(ref))


def test_upstream_refuses_two_different_pins_of_one_repository():
    with pytest.raises(pm.MirrorError, match="pinned twice"):
        pm.upstream(compose(OLLAMA, f"ollama/ollama:0.40.22@{D2}"))


def test_upstream_refuses_an_empty_file():
    with pytest.raises(pm.MirrorError, match="no image"):
        pm.upstream("services: {}\n")


def test_check_accepts_the_mirror_names_with_the_same_digests():
    mirrored = compose(
        f"ghcr.io/thurlow-research/ollama:0.40.21@{D1}",
        f"ghcr.io/thurlow-research/python:3.12.16-slim-trixie@{D2}",
    )
    pm.check(compose(OLLAMA, PYTHON), mirrored)


@pytest.mark.parametrize(
    "refs",
    [
        (OLLAMA,),  # one missing
        (OLLAMA, PYTHON, f"nicolaka/netshoot:v0.17@{D1}"),  # one extra
        (OLLAMA, f"python:3.12.16-slim-trixie@{D1}"),  # another digest
        (OLLAMA, f"ghcr.io/thurlow-research/python:3.12.17-slim-trixie@{D2}"),  # another tag
    ],
)
def test_check_refuses_a_difference(refs):
    with pytest.raises(pm.MirrorError, match="differs"):
        pm.check(compose(OLLAMA, PYTHON), compose(*refs))


def test_check_refuses_an_unknown_mirror_name():
    with pytest.raises(pm.MirrorError, match="no mirrored repository"):
        pm.check(compose(OLLAMA), compose(f"ghcr.io/thurlow-research/other:1@{D1}"))


def test_main(tmp_path, capsys):
    up = tmp_path / "up.yaml"
    up.write_text(compose(OLLAMA), encoding="utf-8")
    assert pm.main(["plan", str(up)]) == 0
    assert capsys.readouterr().out.count("\t") == 2
    assert pm.main(["check", str(up), str(up)]) == 0
    assert pm.main(["check", str(up), str(tmp_path / "missing.yaml")]) == 1
    assert "ppe_mirror:" in capsys.readouterr().err
    assert pm.main(["nonsense"]) == 2
