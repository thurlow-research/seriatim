"""Sidecar settings: loading, validation and the default lock directory (TD-slice-1 §2.1, §6).

`load_settings` is the only way settings are built. It reads the TOML file named by
`SERIATIM_NODE_CONFIG`, then the `SERIATIM_NODE_*` variables (which win), and validates the
result. Every failure is a `ConfigError` whose message starts with the variable it is about.

The keys (TD-slice-2 §2.2, §6) are `[[keys]]` tables in that file only, never in the
environment (REQ-23; S2-R4). Error messages may name a key's id, never its `sha256`.

So are the `num_ctx` limits (TD-slice-3 §2.2, §6): `[[num_ctx_limits]]` tables, each a
`pattern` and its `max`, in the file only (Q10). A pattern may be named in a message.

TD-slice-4a's S4a-3 adds the exposure check's two settings (§2.6): the probe timeout, and
the fixture that replaces the check's listing and probes, in test mode only (Q14). Its S4a-4
lifts REQ-15's loopback-only rule (§2.6, Q15): a non-loopback listen address needs keys and
no `ALLOW_UNAUTHENTICATED`, now that the exposure check runs in every sidecar. The ruling on
#164 keeps the listen host to loopback, a wildcard, or a unicast address: link-local,
multicast and IPv4-mapped addresses, among others, are refused in every mode.

TD-slice-4b's S4b-4 adds the capacity settings (§2.6, §6), read here and not before: the
probe and its timeout, the Ollama service's name, the sidecar's copies of the service's
`CUDA_VISIBLE_DEVICES`, `CUDA_DEVICE_ORDER` and context settings, and the probe fixture,
in test mode only (Q1).

TD-slice-6's S6-8 adds `allowed_peers`, the sidecar's own source check (REQ-15a).
"""
# CI: a push to main that changes this file mutates all of it (SPEC REQ-61; TD-slice-1 Appendix B).

from __future__ import annotations

import ipaddress
import logging
import os
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, ValidationError, field_validator
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from . import auth, probe_raw, state
from .auth import KeyEntry, Keyring
from .gate import Scope
from .num_ctx import MAX_LIMIT, Limits, LimitsError, Pattern

PREFIX = "SERIATIM_NODE_"
CONFIG_VAR = "SERIATIM_NODE_CONFIG"
URL_VAR = "SERIATIM_NODE_OLLAMA_URL"
HOST_VAR = "SERIATIM_NODE_LISTEN_HOST"
PORT_VAR = "SERIATIM_NODE_LISTEN_PORT"
LOCK_VAR = "SERIATIM_NODE_LOCK_DIR"
STATE_VAR = "SERIATIM_NODE_STATE_DIR"
ALLOW_VAR = "SERIATIM_NODE_ALLOW_UNAUTHENTICATED"
KEYS_VAR = "SERIATIM_NODE_KEYS"
LIMITS_VAR = "SERIATIM_NODE_NUM_CTX_LIMITS"
FIXTURE_VAR = "SERIATIM_NODE_EXPOSURE_FIXTURE"
ALLOW_WARNING = ALLOW_VAR + "=true: the sidecar has no authentication (test mode only)"
ALLOW_WITH_KEYS_WARNING = ALLOW_VAR + "=true: test mode only; keys are enforced"
FIXTURE_NEEDS_ALLOW = f"{FIXTURE_VAR}: allowed only with {ALLOW_VAR}=true"
PROBE_FIXTURE_VAR = "SERIATIM_NODE_PROBE_FIXTURE"
PROBE_FIXTURE_NEEDS_ALLOW = f"{PROBE_FIXTURE_VAR}: allowed only with {ALLOW_VAR}=true"
VISIBLE_VAR = "SERIATIM_NODE_CUDA_VISIBLE_DEVICES"
SERVICE_VAR = "SERIATIM_NODE_OLLAMA_SERVICE"
NO_KEYS = (
    f"{KEYS_VAR}: no keys are configured; add [[keys]] to the {CONFIG_VAR} file"
    f" (seriatim-node keygen), or set {ALLOW_VAR}=true in tests only"
)
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11435"
MAX_KEYS = auth.MAX_KEYS  # 256 (Q3); defined in auth.py, which Keyring needs (S2-1)

log = logging.getLogger(__name__)


class ConfigError(Exception):
    """Invalid configuration. The message names the offending key."""


def default_lock_dir() -> Path:
    """The per-OS directory where every production sidecar on a host meets (REQ-12b)."""
    if sys.platform == "win32":
        return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "seriatim" / "run"
    if sys.platform == "darwin":
        return Path("/Library/Application Support/seriatim/run")
    return Path("/run/seriatim")


def default_service() -> str:
    """The Ollama service the install script creates on this OS (TD-slice-4b §2.6, Q8)."""
    return probe_raw.default_service(sys.platform)


class KeyConfig(BaseModel):
    """One `[[keys]]` table in the TOML file (TD-slice-2 §2.2, §6)."""

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")  # Q3
    scope: Literal["infer", "control", "admin"]
    sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")

    model_config = ConfigDict(extra="forbid")


class NumCtxLimit(BaseModel):
    """One `[[num_ctx_limits]]` table in the TOML file (TD-slice-3 §2.2, §6). Its type and
    bounds are checked here; the pattern's form, uniqueness and overlaps in load step 8."""

    pattern: str = Field(strict=True)
    max: int = Field(strict=True, ge=1, le=MAX_LIMIT)  # strict: "1" is not 1 (Q11)

    model_config = ConfigDict(extra="forbid")


class Settings(BaseSettings):
    listen_host: str = "127.0.0.1"
    listen_port: int = Field(11434, ge=1, le=65535)
    ollama_url: AnyHttpUrl = DEFAULT_OLLAMA_URL  # type: ignore[assignment]
    id: str = Field("node", pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")
    slots: int = Field(1, ge=1, le=64)
    retry_after_s: int = Field(15, ge=1, le=3600)
    drain_s: float = Field(10, ge=1, le=600)
    max_hold_s: float = Field(1800, ge=1, le=86400)
    connect_timeout_s: float = Field(5, gt=0, le=60)
    close_timeout_s: float = Field(5, gt=0, le=60)
    ungated_read_timeout_s: float = Field(300, gt=0, le=3600)
    max_body_bytes: int = Field(64 * 2**20, ge=1024)
    body_timeout_s: float = Field(30, gt=0, le=3600)
    health_probe_timeout_s: float = Field(2, gt=0, le=30)
    exposure_probe_timeout_s: float = Field(5, gt=0, le=30)  # TD-slice-4a Q4
    exposure_fixture: Path | None = None  # test mode only (TD-slice-4a Q14)
    allow_unauthenticated: bool = False
    lock_dir: Path = Field(default_factory=default_lock_dir)
    state_dir: Path = Field(default_factory=state.default_state_dir)  # test mode only (REQ-19a)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    keys: tuple[KeyConfig, ...] = ()  # from the TOML file only (S2-R4)
    num_ctx_limits: tuple[NumCtxLimit, ...] = ()  # from the TOML file only (TD-slice-3 Q10)
    # TD-slice-4b §2.6, §6: capacity. The service's settings are the sidecar's copies (REQ-53).
    capacity_probe: Literal["auto", "nvidia-smi", "apple-metal", "none", "cpu-only"] = "auto"  # Q2
    capacity_probe_timeout_s: float = Field(10, gt=0, le=30)  # the whole measurement (Q3)
    ollama_service: str = Field(default_factory=default_service)  # Q8; checked in step 6a
    cuda_visible_devices: str | None = None  # Q10; parsed in step 6a
    cuda_device_order: Literal["PCI_BUS_ID", "FASTEST_FIRST"] | None = None  # Q11
    ollama_context_length: int | None = Field(None, ge=1)
    ollama_kv_cache_type: str | None = Field(None, pattern=r"^[a-z0-9_]{1,32}$")
    ollama_flash_attention: bool | None = None
    probe_fixture: Path | None = None  # test mode only (TD-slice-4b Q1)
    # TD-slice-4c §2.5, §6: `online` warns of a device whose other programs use above this
    # share of its memory (#134).
    other_use_warn_share: float = Field(0.10, ge=0, le=1)
    # TD-slice-4c §2.3, §6 (S4c-3d): while red, the unloader re-reads `/api/ps` this often,
    # and its retry delay doubles up to it.
    unload_recheck_s: float = Field(30, ge=5, le=3600)
    # TD-slice-4d §4: the textfile collector's directory; unset, no metrics file is written.
    metrics_textfile_dir: Path | None = None
    # TD-slice-6 §4.3 (REQ-15a): the only non-loopback peers served; unset, every peer is. In
    # the environment, comma-separated. An IPv4-mapped entry is kept as its IPv4 address.
    # NoDecode: pydantic-settings would otherwise read the variable as JSON.
    allowed_peers: Annotated[tuple[str, ...], NoDecode] | None = None

    model_config = SettingsConfigDict(
        env_prefix=PREFIX, extra="forbid", validate_default=True, allow_inf_nan=False
    )

    @field_validator("metrics_textfile_dir")
    @classmethod
    def _absolute(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError(f"{str(value)!r} is not an absolute path")
        return value

    @field_validator("allowed_peers", mode="before")
    @classmethod
    def _split(cls, value: object) -> object:
        return value.split(",") if isinstance(value, str) else value

    @field_validator("allowed_peers")
    @classmethod
    def _addresses(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        # Messages give an entry's position, never its text: it could be a misplaced secret.
        if value is None:
            return None
        if not value:  # fail closed: an empty list must not read as "unset"
            raise ValueError("the list is empty; leave the setting unset to serve every peer")
        peers = []
        for number, entry in enumerate(value, 1):
            peer = peer_address(entry.strip())
            if peer is None:
                raise ValueError(f"entry {number} is not a single IP address without a zone")
            if peer in V6_LINK_LOCAL:  # the socket's address has no interface, so any would do
                raise ValueError(f"entry {number} is an IPv6 link-local address: not supported")
            peers.append(str(peer))
        return tuple(peers)

    def limits(self) -> Limits | None:
        """The `num_ctx` limits, or None when none are configured, so nothing is checked
        (REQ-8). Raises `LimitsError` for limits `load_settings` would refuse."""
        if not self.num_ctx_limits:
            return None
        return Limits([Pattern(limit.pattern, limit.max) for limit in self.num_ctx_limits])

    def visible(self) -> probe_raw.Visible:
        """`cuda_visible_devices`, parsed (TD-slice-4b §2.6). Raises `ValueError` for a value
        `load_settings` would refuse."""
        return probe_raw.parse_visible(self.cuda_visible_devices, self.cuda_device_order)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Only what load_settings passes in: never os.environ or a .env file behind its back.
        return (init_settings,)


def peer_address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """`text` as the address REQ-15a judges: an IPv4-mapped one by its IPv4 address. None
    for anything else, a zone included."""
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    if "%" in text:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


FIELDS = frozenset(Settings.model_fields)


def _var(field: object) -> str:
    return PREFIX + str(field).upper()


UNKNOWN_FIELD = "<unknown field>"  # stands for an unknown field's name, which the user chose


def _where(err: Mapping[str, Any]) -> str:
    """The variable an error is about: `SERIATIM_NODE_KEYS[0].sha256` inside `keys`.

    An unknown field's name comes from the file, so it could be a key or its hash: it is
    replaced with `UNKNOWN_FIELD`, never echoed.
    """
    first, *rest = err["loc"]
    if err["type"] == "extra_forbidden":
        rest[-1] = UNKNOWN_FIELD
    where = _var(first)
    for part in rest:
        where += f"[{part}]" if isinstance(part, int) else f".{part}"
    return where


def _read_file(path: str) -> dict[str, Any]:
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except OSError as e:
        raise ConfigError(f"{CONFIG_VAR}: cannot read {path!r} ({e})") from None
    # TOML must be UTF-8; RecursionError: arrays or tables nested too deep to parse (#209)
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, RecursionError) as e:
        raise ConfigError(f"{CONFIG_VAR}: {path!r} is not valid TOML: {e}") from None
    for key in data:
        if key not in FIELDS:
            raise ConfigError(f"{CONFIG_VAR}: unknown key {key!r} in {path!r}")
    return data


def _loopback_literal(host: str) -> bool:
    """True only for an IP literal in 127.0.0.0/8, or ::1. A name never resolves to true."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.version == 4:
        return ip in ipaddress.ip_network("127.0.0.0/8")
    return ip == ipaddress.IPv6Address("::1")


def _check_ollama_url(raw: str) -> None:
    # pydantic has already parsed it as an http(s) URL with a valid port, if any.
    parts = urlsplit(raw)
    if parts.scheme != "http":
        raise ConfigError(f"{URL_VAR}: the scheme must be http")
    if "?" in raw or "#" in raw:
        raise ConfigError(f"{URL_VAR}: no query or fragment is allowed")
    if "@" in parts.netloc:
        raise ConfigError(f"{URL_VAR}: no user info is allowed")
    if parts.path not in ("", "/"):
        raise ConfigError(f"{URL_VAR}: the path must be empty or /")
    if not parts.port:
        raise ConfigError(f"{URL_VAR}: the port must be explicit, 1 to 65535")
    if not _loopback_literal(str(parts.hostname)):
        raise ConfigError(f"{URL_VAR}: the host must be a loopback IP literal (127.0.0.0/8 or ::1)")


def load_settings(environ: Mapping[str, str] = os.environ) -> Settings:
    """Build and validate the settings from `environ` and the optional TOML file (§2.1)."""
    # 1. The config file.
    values: dict[str, Any] = {}
    if CONFIG_VAR in environ:
        values.update(_read_file(environ[CONFIG_VAR]))

    # 2. Unknown SERIATIM_NODE_* variables. Other SERIATIM_* variables are ignored.
    for key in sorted(environ):
        if not key.startswith(PREFIX) or key == CONFIG_VAR:
            continue
        if key == KEYS_VAR:  # a field, but never from the environment (REQ-23; S2-R4)
            raise ConfigError(f"{KEYS_VAR}: keys are set in the {CONFIG_VAR} file only")
        if key == LIMITS_VAR:  # likewise (TD-slice-3 Q10)
            raise ConfigError(f"{LIMITS_VAR}: limits are set in the {CONFIG_VAR} file only")
        field = key[len(PREFIX) :].lower()
        if key != _var(field) or field not in FIELDS:
            raise ConfigError(f"{key}: unknown variable")
        values[field] = environ[key]

    # 3. Build the settings; the environment overrides the file. Only the first error's `loc`
    # and `msg` are used: str(ValidationError) would include the input, a key's sha256 too.
    try:
        settings = Settings(**values)
    except ValidationError as e:
        err = e.errors()[0]
        raise ConfigError(f"{_where(err)}: {err['msg']}") from None

    # 4. The upstream URL.
    _check_ollama_url(str(values.get("ollama_url", DEFAULT_OLLAMA_URL)))

    # 5. The listen address and port (TD-slice-4a §2.6; REQ-15, Q15).
    _check_listen(settings)

    # 6. The lock and state directories, and the fixtures (TD-slice-4a Q14): test mode only.
    if not settings.allow_unauthenticated and settings.lock_dir != default_lock_dir():
        raise ConfigError(
            f"{LOCK_VAR}: only the default {str(default_lock_dir())!r} is allowed"
            f" unless {ALLOW_VAR}=true"
        )
    if not settings.allow_unauthenticated and "state_dir" in values:  # TD-slice-4c §6
        raise ConfigError(f"{STATE_VAR}: allowed only with {ALLOW_VAR}=true")
    if not settings.allow_unauthenticated and settings.exposure_fixture is not None:
        raise ConfigError(FIXTURE_NEEDS_ALLOW)
    if not settings.allow_unauthenticated and settings.probe_fixture is not None:
        raise ConfigError(PROBE_FIXTURE_NEEDS_ALLOW)

    # 6a. The capacity settings (TD-slice-4b §2.6): the service's name and the visible devices.
    check_capacity(settings)

    # 7. The keys (TD-slice-2 §2.2). Ids may be named here; hashes never are.
    _check_keys(settings)

    # 8. The num_ctx limits (TD-slice-3 §2.2): their form, bounds, count and overlaps.
    try:
        settings.limits()
    except LimitsError as e:
        raise ConfigError(f"{LIMITS_VAR}{e.where}: {e}") from None

    # 9. The startup warning, once every check has passed.
    if settings.allow_unauthenticated:
        log.warning(ALLOW_WITH_KEYS_WARNING if settings.keys else ALLOW_WARNING)
    return settings


# The forms a listen host can't take (#164; TD-slice-4a §2.6). Built from integers, as the
# repository allows no other address literal (tools/ci/ip_literals.py).
V4_THIS_NETWORK = ipaddress.IPv4Network((0, 8))
V4_LINK_LOCAL = ipaddress.IPv4Network(((169 << 24) | (254 << 16), 16))
V4_MULTICAST = ipaddress.IPv4Network((224 << 24, 4))
V4_RESERVED = ipaddress.IPv4Network((240 << 24, 4))
V4_BROADCAST = ipaddress.IPv4Address(2**32 - 1)
V6_MAPPED = ipaddress.IPv6Network((0xFFFF << 32, 96))
V6_LINK_LOCAL = ipaddress.IPv6Network((0xFE80 << 112, 10))
V6_MULTICAST = ipaddress.IPv6Network((0xFF00 << 112, 8))
V6_GLOBAL = ipaddress.IPv6Network((0x2000 << 112, 3))
V6_UNIQUE_LOCAL = ipaddress.IPv6Network((0xFC00 << 112, 7))
LISTEN_FORMS = "listen on loopback, a wildcard (0.0.0.0 or ::) or a unicast address"


def _refused_form(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    """Why a listen host isn't loopback, a wildcard, a unicast IPv4 address or a global or
    unique-local IPv6 address (the ruling on #164), or None when it is one of them."""
    if isinstance(ip, ipaddress.IPv4Address):
        if ip == V4_BROADCAST:
            return "the broadcast address"
        for net, what in (
            (V4_THIS_NETWORK, "a 'this network' address"),
            (V4_LINK_LOCAL, "a link-local address"),
            (V4_MULTICAST, "a multicast address"),
            (V4_RESERVED, "a reserved address"),
        ):
            if ip in net and ip != ipaddress.IPv4Address(0):  # 0.0.0.0, the wildcard, passes
                return f"{what} ({net})"
        return None
    # By value, not `is_loopback` or `is_unspecified`: newer Pythons answer those for an
    # IPv4-mapped address from the IPv4 address it maps, so ::ffff:127.0.0.1 would pass.
    if int(ip) in (0, 1) or ip in V6_GLOBAL or ip in V6_UNIQUE_LOCAL:  # ::, ::1
        return None
    for net6, what in (
        # Written out: Python versions print this prefix differently (`::ffff:0:0/96` or
        # `::ffff:0.0.0.0/96`), and the message must be the same everywhere.
        (V6_MAPPED, "an IPv4-mapped address (::ffff:0:0/96)"),
        (V6_LINK_LOCAL, f"a link-local address ({V6_LINK_LOCAL})"),
        (V6_MULTICAST, f"a multicast address ({V6_MULTICAST})"),
    ):
        if ip in net6:
            return what
    return f"neither global unicast ({V6_GLOBAL}) nor unique local ({V6_UNIQUE_LOCAL})"


def _check_listen(settings: Settings) -> None:
    """An IP literal without a zone, in a form the sidecar listens on (#164): loopback, a
    wildcard, or a unicast address. Loopback always, anything else (the wildcards too) only
    with keys and without `ALLOW_UNAUTHENTICATED` (S2-R2), since the exposure check always
    runs. And never the upstream's port, so the check can't mistake the sidecar for Ollama."""
    host = settings.listen_host
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        literal = False
    else:
        literal = "%" not in host  # a zone: ip_address takes ::%eth0
    if not literal:
        raise ConfigError(f"{HOST_VAR}: {host!r} is not an IP literal without a zone")
    why = _refused_form(ip)
    if why is not None:
        raise ConfigError(f"{HOST_VAR}: {host!r} is {why}; {LISTEN_FORMS}")
    if not _loopback_literal(host):
        missing = []
        if not settings.keys:
            missing.append(f"keys ([[keys]] in the {CONFIG_VAR} file)")
        if settings.allow_unauthenticated:
            missing.append(f"{ALLOW_VAR} unset")
        if missing:
            raise ConfigError(
                f"{HOST_VAR}: {host!r} is not a loopback address, so it needs "
                + " and ".join(missing)
            )
    if settings.listen_port == settings.ollama_url.port:
        raise ConfigError(
            f"{PORT_VAR}: {settings.listen_port} is the port of {URL_VAR}; listen on another"
        )


def check_capacity(settings: Settings) -> None:
    """`ollama_service` is passed to `systemctl`, so it can't look like an option; and
    `cuda_visible_devices` must be a form `probe_raw.parse_visible` accepts (Q10, Q11).
    `create_app` runs it too, for `Settings` built directly."""
    try:
        probe_raw.check_service(settings.ollama_service)
    except ValueError as e:
        raise ConfigError(f"{SERVICE_VAR}: {e}") from None
    try:
        settings.visible()
    except ValueError as e:
        raise ConfigError(f"{VISIBLE_VAR}: {e}") from None


def _check_keys(settings: Settings) -> None:
    keys = settings.keys
    if len(keys) > MAX_KEYS:
        raise ConfigError(f"{KEYS_VAR}: at most {MAX_KEYS} keys, not {len(keys)}")
    ids: set[str] = set()
    owners: dict[bytes, str] = {}  # digest → the id of the first key that has it
    for key in keys:
        if key.id in ids:
            raise ConfigError(f"{KEYS_VAR}: the id {key.id!r} is repeated")
        digest = bytes.fromhex(key.sha256)  # as bytes, so the hex digits' case doesn't matter
        if digest in owners:
            raise ConfigError(f"{KEYS_VAR}: {owners[digest]!r} and {key.id!r} have the same sha256")
        ids.add(key.id)
        owners[digest] = key.id
    if not keys and not settings.allow_unauthenticated:
        raise ConfigError(NO_KEYS)


def keyring(settings: Settings) -> Keyring | None:
    """The keyring of `settings.keys`, or None with no keys (unauthenticated test mode).

    `load_settings` refuses no keys unless `allow_unauthenticated` is set, so None only happens
    in test mode. Configured keys are always enforced, whatever that flag says (S2-R1).
    """
    if not settings.keys:
        return None
    return Keyring(
        [KeyEntry(key.id, Scope(key.scope), bytes.fromhex(key.sha256)) for key in settings.keys]
    )
