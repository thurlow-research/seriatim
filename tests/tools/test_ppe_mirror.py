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
    assert pm.references(f"services:\n  a:\n    image: {OLLAMA}  # pinned\n") == [OLLAMA]


@pytest.mark.parametrize(
    "line",
    [f'image: "{OLLAMA}"', f"image: '{OLLAMA}'", f'"image": {OLLAMA}', f"'image': '{OLLAMA}'"],
)
def test_quoted_yaml_is_read_by_its_meaning(line):
    """Quoting the key or the value doesn't change what Compose runs, or what is checked."""
    text = f"services:\n  a:\n    {line}\n  b:\n    image: {PYTHON}\n"
    assert pm.references(text) == [OLLAMA, PYTHON]
    pm.check(compose(OLLAMA, PYTHON), text)


def test_flow_style_services_are_read():
    assert pm.references(f'{{services: {{a: {{image: "{OLLAMA}"}}}}}}') == [OLLAMA]


@pytest.mark.parametrize(
    "text",
    [
        f"services:\n  a:\n    image: {OLLAMA}\n  b:\n    build: .\n",  # a service, no image
        f"services:\n  a:\n    image: {OLLAMA}\n  b: null\n",  # an empty service
        "services:\n  a:\n    image: [1]\n",  # not a string
        "services: {}\n",  # no services
        "volumes: {}\n",  # no services key
        "- a\n",  # not a mapping
        "services: [\n",  # not YAML
        f"services:\n  a:\n    image: {OLLAMA}\n    image: {PYTHON}\n",  # a repeated key
        f"services:\n  a:\n    image: {OLLAMA}\n  a:\n    image: {PYTHON}\n",  # a repeated service
    ],
)
def test_every_service_image_must_be_readable(text):
    """The parity check can't pass with a service whose image it didn't see."""
    with pytest.raises(pm.MirrorError):
        pm.references(text)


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


@pytest.mark.parametrize(
    ("text", "match"),
    [
        (f"include:\n  - other.yaml\n{compose(OLLAMA)}", "top-level keys"),
        (f"{compose(OLLAMA)}x-other:\n  image: {PYTHON}\n", "top-level keys"),
        (
            f"services:\n  a:\n    image: {OLLAMA}\n    extends:\n      file: other.yaml\n"
            "      service: b\n",
            "extends",
        ),
        (
            f"x: &base\n  image: {OLLAMA}\nservices:\n  a:\n    <<: *base\n",
            "merge key",
        ),
    ],
)
def test_service_composition_it_cannot_verify_is_refused(text, match):
    """#334 F3: an image from an included file, an extended service or a merged mapping is
    not a service's own `image`, so the parity check refuses the file instead."""
    with pytest.raises(pm.MirrorError, match=match):
        pm.references(text)


def test_the_supported_top_level_keys_are_accepted():
    text = f"name: ppe\n{compose(OLLAMA)}volumes:\n  v: {{}}\nnetworks:\n  n: {{}}\n"
    assert pm.references(text) == [OLLAMA]


def test_an_alias_to_a_plain_string_is_read():
    """An alias resolves to its value: it names the same image as written."""
    text = f"services:\n  a:\n    image: &i {OLLAMA}\n  b:\n    image: *i\n"
    assert pm.references(text) == [OLLAMA, OLLAMA]


def test_upstream_refuses_two_different_pins_of_one_repository():
    with pytest.raises(pm.MirrorError, match="pinned twice"):
        pm.upstream(compose(OLLAMA, f"ollama/ollama:0.40.22@{D2}"))


def test_upstream_refuses_an_empty_file():
    with pytest.raises(pm.MirrorError, match="no services"):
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


def test_main_reports_invalid_utf8(tmp_path, capsys):
    """#334 F9: a file that isn't UTF-8 takes the CLI's error path, not a traceback."""
    bad = tmp_path / "bad.yaml"
    bad.write_bytes(b"services:\n  a:\n    image: \xff\n")
    assert pm.main(["plan", str(bad)]) == 1
    assert "ppe_mirror:" in capsys.readouterr().err
