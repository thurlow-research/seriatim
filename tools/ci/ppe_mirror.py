"""The PPE's GHCR mirror (#333): which Docker Hub images to copy, and to where.

`ppe/upstream/compose.yaml` lists the PPE's Docker Hub images, each pinned by tag and digest;
Dependabot watches it. The `ppe-mirror` workflow copies each one, by digest, to
`ghcr.io/thurlow-research/<name>:<tag>`, so the copy is byte-identical and keeps the digest.
`ppe/compose.yaml` pins the same tag and digest at the GHCR mirror's name, so the PPE pulls
nothing from Docker Hub (#327); `check` fails if the two files differ or if `ppe/compose.yaml`
names an image outside the mirror.

Only the repositories in SOURCES may be mirrored: the upstream file can come from a
non-default branch (a Dependabot bump), so it is data, never a free choice of image.

    uv run --frozen python -I tools/ci/ppe_mirror.py plan ppe/upstream/compose.yaml
        one line per image: source<TAB>destination<TAB>digest (skopeo transports)
    uv run --frozen python -I tools/ci/ppe_mirror.py check \
        ppe/upstream/compose.yaml ppe/compose.yaml
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import NamedTuple

import yaml

MIRROR = "ghcr.io/thurlow-research"
# Docker Hub repository (as written in a compose file) -> its name under MIRROR.
SOURCES = {"ollama/ollama": "ollama", "nicolaka/netshoot": "netshoot", "python": "python"}
REF = re.compile(
    r"(?P<repo>[a-z0-9][a-z0-9._/-]*):(?P<tag>[A-Za-z0-9_][A-Za-z0-9._-]{0,127})"
    r"@(?P<digest>sha256:[0-9a-f]{64})"
)


class MirrorError(Exception):
    """An image reference the mirror refuses."""


# The compose subset the parity check can verify (#334 F3): a file's images are exactly its
# services' `image` values only if no service comes from elsewhere. `include` and a service's
# `extends` pull services or keys from other files, and a YAML merge key (`<<`) copies keys
# from another mapping; each is refused rather than resolved. Top-level keys outside this set
# are refused too, so a new Compose feature is refused until it is checked.
TOP_LEVEL_KEYS = {"name", "services", "volumes", "networks"}
REFUSED_SERVICE_KEYS = {"extends"}
# The deepest YAML nesting read, counting the root mapping and the innermost scalar (#334
# F14). The files the mirror reads need fewer than ten levels; the bound keeps PyYAML's
# recursion well inside Python's limit for nesting as written.
MAX_DEPTH = 64


class _UniqueKeyLoader(yaml.SafeLoader):
    """A safe loader that refuses a repeated mapping key, as Compose does, rather than keep
    the last one: two `image:` keys must not read as one. It also refuses a YAML merge key.

    Every untagged plain scalar is read as a string (#334 F13): PyYAML would otherwise turn
    `2026-02-31` into a date and fail with `ValueError` on a value Compose accepts as a
    string, such as an environment value the mirror never reads. Only the merge-key resolver
    is kept, so `<<` is still recognised and refused.

    Nesting deeper than MAX_DEPTH levels as written (counting the root and the innermost
    scalar) is refused (#334 F14). An alias use counts as one level where it is written; the
    anchored subtree it refers to is counted only where that subtree is written, not again
    at each use, so a value built through aliases may be deeper and is still read (#336).
    PyYAML composes and
    constructs nodes recursively, so a valid but deeply nested value (an `x-` extension
    inside a service) would otherwise end in an uncaught `RecursionError`; one built
    through aliases deep enough to do so is caught in `references`."""

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._depth = 0

    def compose_node(self, parent: yaml.Node | None, index: object) -> yaml.Node | None:
        self._depth += 1
        try:
            if self._depth > MAX_DEPTH:
                raise MirrorError(f"YAML nested more than {MAX_DEPTH} levels deep is not supported")
            return super().compose_node(parent, index)
        finally:
            self._depth -= 1


_UniqueKeyLoader.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in resolvers if tag == "tag:yaml.org,2002:merge"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    if any(tag == "tag:yaml.org,2002:merge" for tag, _ in resolvers)
}


def _unique_mapping(loader: _UniqueKeyLoader, node: yaml.MappingNode) -> dict[object, object]:
    if any(k.tag == "tag:yaml.org,2002:merge" for k, _ in node.value):
        raise MirrorError("a YAML merge key (<<) is not supported: write each key out")
    # One pass (#337): a set for hashable keys, so a wide mapping isn't checked quadratically.
    # An unhashable key (a sequence or mapping used as a key) is compared against the others
    # of its kind only, by a list scan; construct_mapping then refuses it with PyYAML's own
    # error, so that scan only runs on a mapping that is refused anyway. The first repeat
    # found is the one named.
    seen: set[object] = set()
    unhashable: list[object] = []
    for k, _ in node.value:
        key = loader.construct_object(k, deep=True)
        try:
            repeated = key in seen
            seen.add(key)
        except TypeError:
            repeated = key in unhashable
            unhashable.append(key)
        if repeated:
            raise MirrorError(f"key {key!r} appears twice in one mapping")
    return loader.construct_mapping(node, deep=True)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


class Image(NamedTuple):
    repo: str  # the Docker Hub repository, as the compose file writes it
    tag: str
    digest: str

    @property
    def source(self) -> str:
        """Docker Hub, by digest alone (skopeo refuses a tag and a digest together)."""
        path = self.repo if "/" in self.repo else f"library/{self.repo}"
        return f"docker://docker.io/{path}@{self.digest}"

    @property
    def mirror(self) -> str:
        return f"{MIRROR}/{SOURCES[self.repo]}"

    @property
    def destination(self) -> str:
        return f"docker://{self.mirror}:{self.tag}"


def references(text: str) -> list[str]:
    """Every service's `image` in a compose file, in order, read from the YAML structure, so
    quoting and comments don't matter. A service with no string `image` is refused: the
    parity check must see every service's image (#334 F3)."""
    try:
        loader = _UniqueKeyLoader(text)
        try:
            doc = loader.get_single_data()
        finally:
            loader.dispose()
    except (yaml.YAMLError, ValueError, KeyError, AttributeError, TypeError) as e:
        # The others: an explicitly tagged scalar that doesn't fit its tag (`!!int x` raises
        # ValueError, `!!bool x` KeyError, `!!timestamp x` AttributeError).
        raise MirrorError(f"not valid YAML: {e}") from e
    except RecursionError as e:
        # The depth bound counts nesting as written; chained aliases can still build a value
        # deep enough to exhaust the stack, so this catches what the bound can't see (#334 F14).
        raise MirrorError(f"YAML nested more than {MAX_DEPTH} levels deep is not supported") from e
    if not isinstance(doc, dict):
        raise MirrorError("no services found")
    services = doc.get("services")
    if not isinstance(services, dict) or not services:
        raise MirrorError("no services found")
    if unsupported := sorted(str(k) for k in doc if k not in TOP_LEVEL_KEYS):
        raise MirrorError(f"top-level keys {unsupported} are not supported")
    refs = []
    for name, service in services.items():
        if isinstance(service, dict) and (refused := REFUSED_SERVICE_KEYS & service.keys()):
            raise MirrorError(f"service {name!r} uses {sorted(refused)}, which is not supported")
        image = service.get("image") if isinstance(service, dict) else None
        if not isinstance(image, str):
            raise MirrorError(f"service {name!r} has no image")
        refs.append(image)
    return refs


def parse(ref: str, *, mirrored: bool = False) -> Image:
    """A digest-pinned reference to an allowed Docker Hub repository, or, if `mirrored`, to
    its GHCR mirror instead: then a Docker Hub name is refused (#333)."""
    m = REF.fullmatch(ref)
    if not m:
        raise MirrorError(f"{ref!r} is not pinned as <repository>:<tag>@sha256:<digest>")
    repo = m["repo"]
    if mirrored:
        if not repo.startswith(f"{MIRROR}/"):
            raise MirrorError(f"{ref!r} is not pulled from the mirror {MIRROR}")
        name = repo.removeprefix(f"{MIRROR}/")
        matches = [k for k, v in SOURCES.items() if v == name]
        if not matches:
            raise MirrorError(f"{ref!r} names no mirrored repository")
        repo = matches[0]
    if repo not in SOURCES:
        raise MirrorError(f"{ref!r} is not one of the mirrored repositories {sorted(SOURCES)}")
    return Image(repo, m["tag"], m["digest"])


def upstream(text: str) -> list[Image]:
    """The upstream file's images, each once; one repository may not be pinned twice."""
    images: dict[str, Image] = {}
    for ref in references(text):
        image = parse(ref)
        if images.setdefault(image.repo, image) != image:
            raise MirrorError(f"{image.repo} is pinned twice, differently")
    return list(images.values())


def plan(text: str) -> list[str]:
    return [f"{i.source}\t{i.destination}\t{i.digest}" for i in upstream(text)]


def check(upstream_text: str, compose_text: str) -> None:
    """`ppe/compose.yaml` pins exactly the upstream file's images, no more and no fewer, each
    by its mirror name (#333)."""
    want = set(upstream(upstream_text))
    have = {parse(ref, mirrored=True) for ref in references(compose_text)}
    if have != want:
        missing = sorted(f"{i.repo}:{i.tag}@{i.digest}" for i in want - have)
        extra = sorted(f"{i.repo}:{i.tag}@{i.digest}" for i in have - want)
        raise MirrorError(
            f"ppe/compose.yaml differs from upstream: missing {missing}, extra {extra}"
        )


def main(argv: list[str]) -> int:
    try:
        match argv:
            case ["plan", path]:
                print("\n".join(plan(Path(path).read_text(encoding="utf-8"))))
            case ["check", up, compose]:
                check(
                    Path(up).read_text(encoding="utf-8"), Path(compose).read_text(encoding="utf-8")
                )
            case _:
                print(__doc__, file=sys.stderr)
                return 2
    except (MirrorError, OSError, UnicodeDecodeError) as e:
        print(f"ppe_mirror: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
