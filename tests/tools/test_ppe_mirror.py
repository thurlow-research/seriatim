"""Tests for tools/ci/ppe_mirror.py, the PPE's GHCR mirror plan (#333)."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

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


M_OLLAMA = f"ghcr.io/thurlow-research/ollama:0.40.21@{D1}"
M_PYTHON = f"ghcr.io/thurlow-research/python:3.12.16-slim-trixie@{D2}"


def test_the_repository_files_agree():
    """ppe/compose.yaml pins exactly the upstream file's images, by their mirror names, so the
    PPE pulls no image from Docker Hub (#333, #327)."""
    up = (ROOT / "ppe/upstream/compose.yaml").read_text(encoding="utf-8")
    ppe = (ROOT / "ppe/compose.yaml").read_text(encoding="utf-8")
    pm.check(up, ppe)
    assert {i.repo for i in pm.upstream(up)} == set(pm.SOURCES)
    assert pm.references(ppe) and all(r.startswith(f"{pm.MIRROR}/") for r in pm.references(ppe))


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
    pm.check(text, compose(M_OLLAMA, M_PYTHON))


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


def _nested(brackets: int) -> str:
    """A service whose `x-meta` value is `brackets` nested sequences around a scalar. The root
    mapping, `services` and the service take three levels, so the scalar is at level
    `brackets + 4`."""
    value = "[" * brackets + "1" + "]" * brackets
    return f"services:\n  a:\n    image: {OLLAMA}\n    x-meta: {value}\n"


def test_nesting_up_to_the_limit_is_read():
    assert pm.references(_nested(pm.MAX_DEPTH - 4)) == [OLLAMA]


@pytest.mark.parametrize("brackets", [pm.MAX_DEPTH - 3, 700])
def test_nesting_past_the_limit_is_refused_not_a_crash(brackets, tmp_path, capsys):
    """#334 F14: a valid but deeply nested extension value ended in an uncaught
    `RecursionError`; it is refused through the CLI's normal error path."""
    with pytest.raises(pm.MirrorError, match=f"nested more than {pm.MAX_DEPTH} levels"):
        pm.references(_nested(brackets))
    path = tmp_path / "compose.yaml"
    path.write_text(_nested(brackets), encoding="utf-8")
    assert pm.main(["plan", str(path)]) == 1
    assert "nested more than" in capsys.readouterr().err


def test_depth_built_through_chained_aliases_is_refused_not_a_crash():
    """#334 F14 self-review: no line is deeper than the bound, but each anchor nests the last
    and a collection key builds the chain afresh, so construction exhausts the stack."""
    deep = "[" * 55 + "{}" + "]" * 55
    lines = [f"services:\n  a:\n    image: {OLLAMA}\n", f"    x-0: &a0 {deep}\n"]
    lines += [f"    x-{i}: &a{i} {deep.replace('{}', f'*a{i - 1}')}\n" for i in range(1, 40)]
    lines.append("    ? [*a39]\n    : 1\n")
    with pytest.raises(pm.MirrorError, match="nested more than"):
        pm.references("".join(lines))


def test_depth_built_through_aliases_within_the_stack_is_read():
    """#336: the bound counts nesting as written. A 32-level anchor used as the leaf of
    another 32-level sequence reaches level 68 but no line is deeper than the bound."""
    inner = "[" * 32 + "1" + "]" * 32
    outer = "[" * 32 + "*deep" + "]" * 32
    text = f"services:\n  a:\n    image: {OLLAMA}\n    x-a: &deep {inner}\n    x-b: {outer}\n"
    assert pm.references(text) == [OLLAMA]


def test_a_wide_mapping_of_distinct_keys_is_read():
    """#337: duplicates are found in one pass; distinct keys all pass."""
    keys = ", ".join(f"k{i}: {i}" for i in range(5000))
    text = f"services:\n  a:\n    image: {OLLAMA}\n    x-wide: {{{keys}}}\n"
    assert pm.references(text) == [OLLAMA]


def test_the_duplicate_check_compares_each_key_a_bounded_number_of_times():
    """#337: the check is one pass. The old one compared every key with every other key
    (N squared `==` calls); here the comparisons grow with N alone."""
    calls = {"eq": 0}

    class Key:
        def __init__(self, i: int) -> None:
            self.i = i

        def __hash__(self) -> int:
            return self.i

        def __eq__(self, other: object) -> bool:
            calls["eq"] += 1
            return isinstance(other, Key) and other.i == self.i

    class Loader:
        def construct_object(self, node, deep=False):
            return Key(int(node.value))

        def construct_mapping(self, node, deep=False):
            return {}

    class Node:
        value = [(yaml.ScalarNode("tag:yaml.org,2002:str", str(i)), None) for i in range(2000)]

    assert pm._unique_mapping(Loader(), Node()) == {}
    assert calls["eq"] <= 2000


@pytest.mark.parametrize(
    ("mapping", "match"),
    [
        ("{k0: 1, k1: 2, k2: 3, k1: 4}", "'k1' appears twice"),
        ("{? [1, 2] : a, k: b, ? [1, 2] : c}", r"\['1', '2'\] appears twice"),
        ("{? {x: 1} : a, ? {x: 1} : b}", r"\{'x': '1'\} appears twice"),
        ("{? [1] : a, ? [2] : b}", "not valid YAML"),
        ("{? [1] : a, k: b}", "not valid YAML"),
    ],
)
def test_repeated_and_unhashable_keys_keep_their_diagnostics(mapping, match):
    """#337: a repeated key is refused by name, a sequence or mapping key repeated too; a
    sequence or mapping key that isn't repeated gets PyYAML's own unhashable-key error."""
    with pytest.raises(pm.MirrorError, match=match):
        pm.references(f"services:\n  a:\n    image: {OLLAMA}\n    x: {mapping}\n")


def test_the_supported_top_level_keys_are_accepted():
    text = f"name: ppe\n{compose(OLLAMA)}volumes:\n  v: {{}}\nnetworks:\n  n: {{}}\n"
    assert pm.references(text) == [OLLAMA]


def test_an_alias_to_a_plain_string_is_read():
    """An alias resolves to its value: it names the same image as written."""
    text = f"services:\n  a:\n    image: &i {OLLAMA}\n  b:\n    image: *i\n"
    assert pm.references(text) == [OLLAMA, OLLAMA]


@pytest.mark.parametrize("value", ["2026-02-31", "2026-02-28", "1.5", "yes", "0x1f", "~"])
def test_scalars_the_mirror_does_not_read_are_strings(value):
    """#334 F13: Compose takes an unquoted `2026-02-31` as a string; PyYAML would build a
    date from it and fail with ValueError. A value the mirror never reads can't break it."""
    text = f"services:\n  a:\n    image: {OLLAMA}\n    environment: {{EXAMPLE: {value}}}\n"
    assert pm.references(text) == [OLLAMA]
    assert pm.plan(text) == pm.plan(compose(OLLAMA))


@pytest.mark.parametrize("tag", ["!!int", "!!bool", "!!timestamp", "!!float"])
def test_an_explicit_tag_that_does_not_fit_is_refused(tag):
    with pytest.raises(pm.MirrorError, match="not valid YAML"):
        pm.references(f"services:\n  a:\n    image: {OLLAMA}\n    x: {tag} nope\n")


def test_upstream_refuses_two_different_pins_of_one_repository():
    with pytest.raises(pm.MirrorError, match="pinned twice"):
        pm.upstream(compose(OLLAMA, f"ollama/ollama:0.40.22@{D2}"))


def test_upstream_refuses_an_empty_file():
    with pytest.raises(pm.MirrorError, match="no services"):
        pm.upstream("services: {}\n")


def test_check_accepts_the_mirror_names_with_the_same_digests():
    pm.check(compose(OLLAMA, PYTHON), compose(M_OLLAMA, M_PYTHON))


@pytest.mark.parametrize(
    "refs",
    [
        (M_OLLAMA,),  # one missing
        (M_OLLAMA, M_PYTHON, f"ghcr.io/thurlow-research/netshoot:v0.17@{D1}"),  # one extra
        (M_OLLAMA, f"ghcr.io/thurlow-research/python:3.12.16-slim-trixie@{D1}"),  # another digest
        (M_OLLAMA, f"ghcr.io/thurlow-research/python:3.12.17-slim-trixie@{D2}"),  # another tag
    ],
)
def test_check_refuses_a_difference(refs):
    with pytest.raises(pm.MirrorError, match="differs"):
        pm.check(compose(OLLAMA, PYTHON), compose(*refs))


@pytest.mark.parametrize("refs", [(OLLAMA, M_PYTHON), (M_OLLAMA, PYTHON)])
def test_check_refuses_a_docker_hub_name_even_with_the_same_pin(refs):
    """#333 part 2: the PPE pulls every image from the mirror, never from Docker Hub (#327)."""
    with pytest.raises(pm.MirrorError, match="is not pulled from the mirror"):
        pm.check(compose(OLLAMA, PYTHON), compose(*refs))


def test_check_refuses_an_unknown_mirror_name():
    with pytest.raises(pm.MirrorError, match="no mirrored repository"):
        pm.check(compose(OLLAMA), compose(f"ghcr.io/thurlow-research/other:1@{D1}"))


def test_main(tmp_path, capsys):
    up = tmp_path / "up.yaml"
    up.write_text(compose(OLLAMA), encoding="utf-8")
    assert pm.main(["plan", str(up)]) == 0
    assert capsys.readouterr().out.count("\t") == 2
    ppe = tmp_path / "ppe.yaml"
    ppe.write_text(compose(M_OLLAMA), encoding="utf-8")
    assert pm.main(["check", str(up), str(ppe)]) == 0
    assert pm.main(["check", str(up), str(up)]) == 1
    assert pm.main(["check", str(up), str(tmp_path / "missing.yaml")]) == 1
    assert "ppe_mirror:" in capsys.readouterr().err
    assert pm.main(["nonsense"]) == 2


def test_main_reports_invalid_utf8(tmp_path, capsys):
    """#334 F9: a file that isn't UTF-8 takes the CLI's error path, not a traceback."""
    bad = tmp_path / "bad.yaml"
    bad.write_bytes(b"services:\n  a:\n    image: \xff\n")
    assert pm.main(["plan", str(bad)]) == 1
    assert "ppe_mirror:" in capsys.readouterr().err


# --- The `mirror` job's shell step, run with a stubbed skopeo (#334 F10) ---------------------

_STUB = r"""#!/usr/bin/env bash
key() { printf '%s' "$1" | tr '/:@' '___'; }
# Skopeo's own wording (go.podman.io/image/v5/docker): the manifest endpoint's non-200 answer is
# "reading manifest <tag or digest> in <name>: ...", a ping, token or transport failure
# "fetching manifest <tag or digest> in <name>: ...".
at_in() {
  r="${1#docker://}"
  case "$r" in
    *@*) printf '%s in %s' "${r#*@}" "${r%@*}" ;;
    *) printf '%s in %s' "${r##*:}" "${r%:*}" ;;
  esac
}
echo "$*" >> "$STUB_STATE/calls"
case "$1" in
  inspect)
    k=$(key "$3")
    if [ -f "$STUB_STATE/fail.$k" ]; then
      n=$(cat "$STUB_STATE/fail.$k")
      if [ "$n" -gt 0 ]; then
        echo $((n - 1)) > "$STUB_STATE/fail.$k"
        msg="${STUB_FAIL:-pinging container registry ghcr.io: i/o timeout}"
        echo "${STUB_RAW:-fetching manifest $(at_in "$3"): $msg}" >&2
        exit 1
      fi
    fi
    if [ -f "$STUB_STATE/m.$k" ]; then cat "$STUB_STATE/m.$k"; exit 0; fi
    echo "reading manifest $(at_in "$3"): ${STUB_ABSENT:-manifest unknown}" >&2
    exit 1 ;;
  --command-timeout)
    shift 2
    exec "$0" "$@" ;;
  copy)
    src="${@: -2:1}"
    dest="${@: -1}"
    body="$STUB_STATE/m.$(key "$src")"
    d="sha256:$(sha256sum < "$body" | cut -d' ' -f1)"
    cp "$body" "$STUB_STATE/m.$(key "$dest")"
    cp "$body" "$STUB_STATE/m.$(key "${dest%:*}@$d")" ;;
esac
exit 0
"""

MANIFEST = b'{"mediaType": "application/vnd.oci.image.index.v1+json"}'
DIGEST = "sha256:" + hashlib.sha256(MANIFEST).hexdigest()
SRC = f"docker://docker.io/ollama/ollama@{DIGEST}"
DEST = "docker://ghcr.io/thurlow-research/ollama:0.40.21"
PINNED = f"docker://ghcr.io/thurlow-research/ollama@{DIGEST}"


def _key(ref: str) -> str:
    return ref.replace("/", "_").replace(":", "_").replace("@", "_")


def _mirror_step() -> str:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ppe-mirror.yml").read_text("utf-8"))
    return workflow["jobs"]["mirror"]["steps"][-1]["run"]  # after the VM tool install


def _run_mirror(
    tmp_path: Path, *, mirrored=(), failures=None, absent="manifest unknown", fail=None, raw=None
):
    state, bin_dir = tmp_path / "state", tmp_path / "bin"
    state.mkdir()
    bin_dir.mkdir()
    for name, body in (("skopeo", _STUB), ("sleep", "#!/bin/sh\nexit 0\n")):
        (bin_dir / name).write_text(body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    (state / f"m.{_key(SRC)}").write_bytes(MANIFEST)
    for ref in mirrored:
        (state / f"m.{_key(ref)}").write_bytes(MANIFEST)
    for ref, count in (failures or {}).items():
        (state / f"fail.{_key(ref)}").write_text(str(count), encoding="utf-8")
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "STUB_STATE": str(state),
        "STUB_ABSENT": absent,
        **({"STUB_FAIL": fail} if fail else {}),
        **({"STUB_RAW": raw} if raw else {}),
        "RUNNER_TEMP": str(tmp_path),
        "ACTOR": "a",
        "TOKEN": "t",
        "PLAN": f"{SRC}\t{DEST}\t{DIGEST}",
    }
    script = tmp_path / "step.sh"
    script.write_text(_mirror_step(), encoding="utf-8")
    # GitHub runs a Linux `run:` step as `bash --noprofile --norc -eo pipefail {0}`.
    done = subprocess.run(  # noqa: S603
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],  # noqa: S607
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return done, (state / "calls").read_text(encoding="utf-8").splitlines()


def _copies(calls: list[str]) -> list[str]:
    return [c for c in calls if c.startswith("copy")]


needs_bash = pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("bash") or not shutil.which("sha256sum"),
    reason="the mirror step is a Linux bash step",
)


@needs_bash
def test_a_failed_lookup_is_retried_and_never_read_as_absent(tmp_path):
    """#334 F10: a timeout on a digest the mirror holds is retried; it never triggers a
    Docker Hub copy."""
    done, calls = _run_mirror(tmp_path, mirrored=(PINNED, DEST), failures={PINNED: 1})
    assert done.returncode == 0, done.stderr
    assert _copies(calls) == []
    assert f"present {DEST} at {DIGEST}" in done.stdout


@needs_bash
def test_a_lookup_that_keeps_failing_fails_the_run_without_a_copy(tmp_path):
    done, calls = _run_mirror(tmp_path, mirrored=(PINNED, DEST), failures={PINNED: 99})
    assert done.returncode != 0
    assert _copies(calls) == []
    assert "cannot tell whether the mirror holds" in done.stderr


@needs_bash
@pytest.mark.parametrize(
    "absent",
    [
        "manifest unknown",
        "manifest unknown: manifest unknown",
        "name unknown: repository name not known to registry",
        "repository name not known to registry",
        'StatusCode: 404, ""',
        'StatusCode: 404, "404 page not found"',
        'error parsing HTTP 404 response body: unexpected end of JSON input: ""',
    ],
)
def test_only_a_confirmed_absence_copies_from_docker_hub(tmp_path, absent):
    """#334 F10: the manifest request's own answer, in each form skopeo prints it."""
    done, calls = _run_mirror(tmp_path, absent=absent)
    assert done.returncode == 0, done.stderr
    assert [c.split()[-2:] for c in _copies(calls)] == [[SRC, DEST]]


@needs_bash
def test_a_held_digest_with_its_tag_elsewhere_moves_the_tag_within_the_mirror(tmp_path):
    done, calls = _run_mirror(tmp_path, mirrored=(PINNED,))
    assert done.returncode == 0, done.stderr
    assert [c.split()[-2:] for c in _copies(calls)] == [[PINNED, DEST]]


@needs_bash
def test_a_failed_tag_lookup_fails_the_run_without_a_copy(tmp_path):
    """The tag's lookup is the same: a held digest whose tag can't be read is not moved."""
    done, calls = _run_mirror(tmp_path, mirrored=(PINNED, DEST), failures={DEST: 99})
    assert done.returncode != 0
    assert _copies(calls) == []


@needs_bash
@pytest.mark.parametrize(
    "fail",
    [
        'pinging container registry ghcr.io: StatusCode: 404, "404 page not found"',
        "pinging container registry ghcr.io: manifest unknown",
        "unable to retrieve auth token: invalid username/password: name unknown",
    ],
)
def test_a_ping_or_token_404_on_a_held_digest_is_retried_not_copied(tmp_path, fail):
    """#334 F10: a 404 or an absence word outside the manifest response is not absence."""
    done, calls = _run_mirror(tmp_path, mirrored=(PINNED, DEST), failures={PINNED: 1}, fail=fail)
    assert done.returncode == 0, done.stderr
    assert _copies(calls) == []
    assert f"present {DEST} at {DIGEST}" in done.stdout


@needs_bash
def test_a_persistent_ping_404_fails_the_run_without_a_copy(tmp_path):
    done, calls = _run_mirror(
        tmp_path,
        mirrored=(PINNED, DEST),
        failures={PINNED: 99},
        fail='pinging container registry ghcr.io: StatusCode: 404, ""',
    )
    assert done.returncode != 0
    assert _copies(calls) == []
    assert "cannot tell whether the mirror holds" in done.stderr


_OTHER = "sha256:" + "0" * 64


@needs_bash
@pytest.mark.parametrize(
    "fail",
    [
        f"reading manifest {_OTHER} in ghcr.io/thurlow-research/ollama: manifest unknown",
        f"reading manifest {DIGEST} in ghcr.io/thurlow-research/other: manifest unknown",
    ],
)
def test_an_absence_reported_for_another_reference_is_not_absence(tmp_path, fail):
    """The answer must name the reference looked up: its digest and its repository."""
    done, calls = _run_mirror(tmp_path, mirrored=(PINNED, DEST), failures={PINNED: 99}, fail=fail)
    assert done.returncode != 0
    assert _copies(calls) == []


@needs_bash
def test_skopeos_own_line_for_a_missing_manifest_reads_as_absent(tmp_path):
    """A line written out in full, as skopeo prints it, not built by the stub's parser."""
    line = (
        'time="2026-12-17T07:00:00Z" level=fatal msg="Error parsing image name '
        f'\\"{PINNED}\\": reading manifest {DIGEST} in ghcr.io/thurlow-research/ollama: '
        'manifest unknown"'
    )
    done, calls = _run_mirror(tmp_path, failures={PINNED: 1}, raw=line)
    assert done.returncode == 0, done.stderr
    assert [c.split()[-2:] for c in _copies(calls)] == [[SRC, DEST]]
