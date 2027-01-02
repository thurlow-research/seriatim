"""TD-slice-1 §8.1: configuration (C1 to C11; C8 is `main([])`, which serves as in S1), and
TD-slice-4a's two exposure settings (S4a-3): the probe timeout's range, and X9's refusal of
the exposure fixture outside test mode; and X7, REQ-15 lifted (S4a-4): the listen address
and port, and the forms of address the ruling on #164 refuses.

From S2 the sidecar refuses to start with no keys unless `ALLOW_UNAUTHENTICATED` is set
(TD-slice-2 Q13). So wherever these tests load settings with neither, `load` and `refused`
add a baseline file with one key, and a refusal they assert is still the one they test
(TD-slice-2 Appendix B).
"""

from __future__ import annotations

import inspect
import logging
import os
import sys
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network
from pathlib import Path

import anyio
import pytest
from harness import key_tables

from seriatim_node import app, config
from seriatim_node.auth import new_key
from seriatim_node.config import ConfigError, Settings, default_lock_dir, load_settings
from seriatim_node.probe_raw import default_service
from seriatim_node.state import default_state_dir

P = "SERIATIM_NODE_"
# A listen-address input: refused with the flag or with no keys, accepted with keys and no
# flag (X7). These tests only load settings; nothing binds to it.
ALL_INTERFACES = "0.0.0.0"  # nosec B104 # a test input for the listen-address check, never bound
FLOAT_FIELDS = [name for name, f in Settings.model_fields.items() if f.annotation is float]
BASELINE: dict[str, str] = {}  # SERIATIM_NODE_CONFIG: a file with one key (`_baseline`)


@pytest.fixture(autouse=True, scope="module")
def _baseline(tmp_path_factory):
    path = tmp_path_factory.mktemp("baseline") / "node.toml"
    path.write_text(key_tables([("base", "infer", new_key())]), encoding="utf-8")
    BASELINE[P + "CONFIG"] = str(path)


def env(**kw: object) -> dict[str, str]:
    return {P + k.upper(): str(v) for k, v in kw.items()}


def load(environ: dict[str, str]) -> Settings:
    """`load_settings` with the one-key baseline file, unless `environ` names its own."""
    return load_settings(BASELINE | environ)


def refused(environ: dict[str, str], var: str) -> ConfigError:
    with pytest.raises(ConfigError) as e:
        load(environ)
    assert var in str(e.value)
    return e.value


def toml_file(tmp_path: Path, text: str) -> str:
    path = tmp_path / "node.toml"
    path.write_text(text, encoding="utf-8")
    return str(path)


@pytest.mark.td("C1")
def test_defaults():
    # Every default but the flag, without which no keys refuses to start (TD-slice-2 Q13).
    s = load_settings(env(allow_unauthenticated="true"))
    assert s.model_dump() == {
        "listen_host": "127.0.0.1",
        "listen_port": 11434,
        "ollama_url": s.ollama_url,
        "id": "node",
        "slots": 1,
        "retry_after_s": 15,
        "drain_s": 10,
        "max_hold_s": 1800,
        "connect_timeout_s": 5,
        "close_timeout_s": 5,
        "ungated_read_timeout_s": 300,
        "max_body_bytes": 67108864,
        "body_timeout_s": 30,
        "health_probe_timeout_s": 2,
        "exposure_probe_timeout_s": 5,  # TD-slice-4a Q4
        "exposure_fixture": None,  # TD-slice-4a Q14
        "allow_unauthenticated": True,
        "lock_dir": default_lock_dir(),
        "state_dir": default_state_dir(),  # TD-slice-4c §6
        "log_level": "INFO",
        "keys": (),
        "num_ctx_limits": (),
        # TD-slice-4b §2.6, §6 (CP1)
        "capacity_probe": "auto",
        "capacity_probe_timeout_s": 10,
        "ollama_service": default_service(sys.platform),
        "cuda_visible_devices": None,
        "cuda_device_order": None,
        "ollama_context_length": None,
        "ollama_kv_cache_type": None,
        "ollama_flash_attention": None,
        "probe_fixture": None,
        "other_use_warn_share": 0.10,  # TD-slice-4c §6
        "unload_recheck_s": 30,  # TD-slice-4c §6 (S4c-3d)
        "metrics_textfile_dir": None,  # TD-slice-4d §4
        "allowed_peers": None,  # TD-slice-6 §4.3
    }
    assert Settings.model_fields["allow_unauthenticated"].default is False
    assert str(s.ollama_url) == "http://127.0.0.1:11435/"


@pytest.mark.td("C1")
@pytest.mark.parametrize(
    ("platform", "program_data", "expected"),
    [
        ("linux", None, Path("/run/seriatim")),
        ("darwin", None, Path("/Library/Application Support/seriatim/run")),
        ("win32", r"D:\PD", Path(r"D:\PD") / "seriatim" / "run"),
        ("win32", None, Path(r"C:\ProgramData") / "seriatim" / "run"),
    ],
)
def test_default_lock_dir_per_os(monkeypatch, platform, program_data, expected):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.delenv("ProgramData", raising=False)
    if program_data:
        monkeypatch.setenv("ProgramData", program_data)
    assert default_lock_dir() == expected


@pytest.mark.td("C2")
def test_file_then_environment(tmp_path):
    keys = key_tables([("base", "infer", new_key())])
    path = toml_file(tmp_path, 'slots = 2\nid = "node-b"\nretry_after_s = 30\n' + keys)
    s = load_settings({P + "CONFIG": path, P + "SLOTS": "3"})
    assert (s.slots, s.id, s.retry_after_s) == (3, "node-b", 30)


@pytest.mark.td("C2")
def test_unknown_key_in_file(tmp_path):
    path = toml_file(tmp_path, "slotz = 2\n")
    err = refused({P + "CONFIG": path}, "slotz")
    assert P + "CONFIG" in str(err)


@pytest.mark.td("C2")
def test_a_bad_value_in_the_file_names_the_variable(tmp_path):
    path = toml_file(tmp_path, "slots = 0\n")
    refused({P + "CONFIG": path}, P + "SLOTS")


@pytest.mark.td("C3")
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("SLOTS", "abc"),
        ("SLOTS", "0"),
        ("SLOTS", "-1"),
        ("SLOTS", "65"),
        ("RETRY_AFTER_S", "0"),
        ("DRAIN_S", "0"),
        ("DRAIN_S", "0.5"),
        ("MAX_HOLD_S", "0"),
        ("CLOSE_TIMEOUT_S", "0"),
    ],
)
def test_out_of_range_or_wrong_type(key, value):
    refused({P + key: value}, P + key)


@pytest.mark.td("C4")
@pytest.mark.parametrize(
    "url",
    [
        "http://192.0.2.5:11435",
        "http://example.com:11435",
        "http://localhost:11435",
        f"http://{ALL_INTERFACES}:11435",
        "https://127.0.0.1:11435",
        "http://127.0.0.1:11435/x",
        "http://127.0.0.1:11435/?a",
        "http://127.0.0.1:11435/#f",
        "http://u:p@127.0.0.1:11435",
        "http://127.0.0.1",
        "http://127.0.0.1:",
        "http://127.0.0.1:0",
        "http://127.0.0.1:11435?",
        "http://127.0.0.1:11435#",
        "http://[::ffff:127.0.0.1]:11435",
    ],
)
def test_ollama_url_refused(url):
    refused({P + "OLLAMA_URL": url}, P + "OLLAMA_URL")


@pytest.mark.td("C4")
@pytest.mark.parametrize(
    "url",
    [
        "http://[::1]:11435",
        "http://127.0.0.2:11435",
        "http://127.255.0.1:1/",
        "http://127.0.0.1:65535",
    ],
)
def test_ollama_url_accepted(url):
    s = load({P + "OLLAMA_URL": url})
    assert str(s.ollama_url).rstrip("/") == url.rstrip("/")


@pytest.mark.td("C4")
def test_ollama_url_in_the_file_is_checked_too(tmp_path):
    path = toml_file(tmp_path, 'ollama_url = "http://localhost:11435"\n')
    refused({P + "CONFIG": path}, P + "OLLAMA_URL")


@pytest.mark.td("C4")
def test_the_real_environment_is_never_read(monkeypatch):
    monkeypatch.setenv(P + "SLOTS", "5")
    assert load({}).slots == 1


def warnings_in(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.td("C5")
def test_non_loopback_listen_is_refused_with_allow_unauthenticated(caplog):
    # The flag never relaxes the listen address (TD-slice-2 S2-R2), keys or not, and settings
    # that a step refuses log no startup warning. From S4a-4, keys without the flag accept it
    # (X7; TD-slice-4a Appendix B).
    with caplog.at_level(logging.WARNING, logger="seriatim_node.config"):
        refused(env(listen_host=ALL_INTERFACES, allow_unauthenticated="true"), P + "LISTEN_HOST")
        with pytest.raises(ConfigError, match=P + "LISTEN_HOST"):
            load_settings(env(listen_host=ALL_INTERFACES, allow_unauthenticated="true"))
    assert warnings_in(caplog) == []


@pytest.mark.td("C5")
def test_allow_unauthenticated_logs_a_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="seriatim_node.config"):
        s = load_settings(env(allow_unauthenticated="true"))
    assert s.allow_unauthenticated is True
    assert warnings_in(caplog) == [
        "SERIATIM_NODE_ALLOW_UNAUTHENTICATED=true: the sidecar has no authentication"
        " (test mode only)"
    ]


@pytest.mark.td("C5")
def test_no_warning_by_default(caplog):
    with caplog.at_level(logging.DEBUG, logger="seriatim_node.config"):
        load({})
    assert warnings_in(caplog) == []


@pytest.mark.td("C5")
def test_lock_dir_needs_allow_unauthenticated(tmp_path):
    other = str(tmp_path / "x")
    err = refused(env(lock_dir=other), P + "LOCK_DIR")
    assert str(err) == (
        f"SERIATIM_NODE_LOCK_DIR: only the default {str(default_lock_dir())!r} is allowed"
        " unless SERIATIM_NODE_ALLOW_UNAUTHENTICATED=true"
    )
    s = load_settings(env(lock_dir=other, allow_unauthenticated="true"))
    assert s.lock_dir == Path(other)


@pytest.mark.td("X9")
def test_the_exposure_fixture_needs_allow_unauthenticated(tmp_path):
    """TD-slice-4a Q14: the fixture replaces the exposure check, so it is test mode's only."""
    fixture = str(tmp_path / "exposure.json")
    err = refused(env(exposure_fixture=fixture), P + "EXPOSURE_FIXTURE")
    assert str(err) == (
        "SERIATIM_NODE_EXPOSURE_FIXTURE: allowed only with SERIATIM_NODE_ALLOW_UNAUTHENTICATED=true"
    )
    assert config.FIXTURE_VAR == P + "EXPOSURE_FIXTURE"
    # Keys don't stand in for the flag, and the file need not exist yet: it is read at each check.
    s = load_settings(env(exposure_fixture=fixture, allow_unauthenticated="true"))
    assert s.exposure_fixture == Path(fixture)
    s = load(env(exposure_fixture=fixture, allow_unauthenticated="true"))
    assert (s.exposure_fixture, len(s.keys)) == (Path(fixture), 1)


@pytest.mark.td("X9")
def test_main_exits_2_on_a_fixture_outside_test_mode(node_env, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(P + "CONFIG", BASELINE[P + "CONFIG"])
    monkeypatch.setenv(P + "EXPOSURE_FIXTURE", str(tmp_path / "exposure.json"))
    assert app.main([]) == 2
    assert capsys.readouterr().err.startswith("seriatim-node: SERIATIM_NODE_EXPOSURE_FIXTURE: ")
    assert node_env == [] and app._SINGLETON_FD is None


@pytest.mark.td("C5")
def test_the_default_lock_dir_may_be_named():
    assert load(env(lock_dir=default_lock_dir())).lock_dir == default_lock_dir()


@pytest.mark.td("C6")
@pytest.mark.parametrize("key", [P + "SLOTZ", P + "slots", P + "Slots"])
def test_unknown_node_variable(key):
    refused({key: "1"}, key)


@pytest.mark.td("C6")
def test_other_seriatim_variables_are_ignored():
    s = load(
        {
            "SERIATIM_APP_ID": "1",
            "SERIATIM_CONFIG_DIR": "/x",
            "SERIATIM_GW_FOO": "1",
            "SERIATIM_NODEX": "1",
        }
    )
    assert s == load({})


@pytest.mark.td("C7")
def test_missing_config_file(tmp_path):
    refused({P + "CONFIG": str(tmp_path / "nonexistent.toml")}, P + "CONFIG")


@pytest.mark.td("C7")
def test_malformed_config_file(tmp_path):
    path = toml_file(tmp_path, "slots = = 2\n")
    refused({P + "CONFIG": path}, P + "CONFIG")


@pytest.mark.td("C7")
def test_config_file_not_utf8(tmp_path):
    path = tmp_path / "bad.toml"
    path.write_bytes(b'id = "a\xff"\n')  # TOML must be UTF-8; tomllib raises UnicodeDecodeError
    assert "not valid TOML" in str(refused({P + "CONFIG": str(path)}, P + "CONFIG"))


@pytest.mark.td("C7")
def test_config_file_nested_too_deep(tmp_path):
    path = toml_file(tmp_path, "slots = " + "[" * 100_000 + "]" * 100_000 + "\n")  # #209
    assert "not valid TOML" in str(refused({P + "CONFIG": path}, P + "CONFIG"))


@pytest.mark.td("C7")
def test_config_path_is_a_directory(tmp_path):
    refused({P + "CONFIG": str(tmp_path)}, P + "CONFIG")


C9_REFUSED = [
    ("LISTEN_PORT", "0"),
    ("LISTEN_PORT", "65536"),
    ("LISTEN_PORT", "x"),
    ("ID", "Node"),
    ("ID", "-a"),
    ("ID", "a" * 33),
    ("ID", ""),
    ("CONNECT_TIMEOUT_S", "0"),
    ("CONNECT_TIMEOUT_S", "61"),
    ("CLOSE_TIMEOUT_S", "0"),
    ("CLOSE_TIMEOUT_S", "61"),
    ("UNGATED_READ_TIMEOUT_S", "0"),
    ("UNGATED_READ_TIMEOUT_S", "3601"),
    ("MAX_BODY_BYTES", "1023"),
    ("BODY_TIMEOUT_S", "0"),
    ("BODY_TIMEOUT_S", "3601"),
    ("HEALTH_PROBE_TIMEOUT_S", "0"),
    ("HEALTH_PROBE_TIMEOUT_S", "31"),
    ("EXPOSURE_PROBE_TIMEOUT_S", "0"),
    ("EXPOSURE_PROBE_TIMEOUT_S", "-1"),
    ("EXPOSURE_PROBE_TIMEOUT_S", "30.001"),
    ("LOG_LEVEL", "debug"),
    ("LOG_LEVEL", "TRACE"),
    ("SLOTS", "1.5"),
    ("RETRY_AFTER_S", "3601"),
    ("DRAIN_S", "601"),
    ("MAX_HOLD_S", "86401"),
    ("ALLOW_UNAUTHENTICATED", "maybe"),
]


@pytest.mark.td("C9")
@pytest.mark.parametrize(("key", "value"), C9_REFUSED)
def test_remaining_ranges_and_types(key, value):
    refused({P + key: value}, P + key)


@pytest.mark.td("C9")
@pytest.mark.parametrize("field", FLOAT_FIELDS)
@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "NaN", "Infinity"])
def test_floats_must_be_finite(field, value):
    refused({P + field.upper(): value}, P + field.upper())


def test_float_fields_are_the_eleven_in_the_tds():
    assert sorted(FLOAT_FIELDS) == sorted(
        [
            "drain_s",
            "max_hold_s",
            "connect_timeout_s",
            "close_timeout_s",
            "ungated_read_timeout_s",
            "body_timeout_s",
            "health_probe_timeout_s",
            "exposure_probe_timeout_s",  # TD-slice-4a §2.6
            "capacity_probe_timeout_s",  # TD-slice-4b §2.6
            "other_use_warn_share",  # TD-slice-4c §6
            "unload_recheck_s",  # TD-slice-4c §6 (S4c-3d)
        ]
    )


@pytest.mark.td("C9")
@pytest.mark.parametrize(
    ("key", "value", "attr", "expected"),
    [
        ("LISTEN_PORT", "1", "listen_port", 1),
        ("LISTEN_PORT", "65535", "listen_port", 65535),
        ("CONNECT_TIMEOUT_S", "60", "connect_timeout_s", 60),
        ("CLOSE_TIMEOUT_S", "60", "close_timeout_s", 60),
        ("UNGATED_READ_TIMEOUT_S", "3600", "ungated_read_timeout_s", 3600),
        ("BODY_TIMEOUT_S", "3600", "body_timeout_s", 3600),
        ("MAX_BODY_BYTES", "1024", "max_body_bytes", 1024),
        ("HEALTH_PROBE_TIMEOUT_S", "30", "health_probe_timeout_s", 30),
        ("EXPOSURE_PROBE_TIMEOUT_S", "30", "exposure_probe_timeout_s", 30),
        ("EXPOSURE_PROBE_TIMEOUT_S", "0.001", "exposure_probe_timeout_s", 0.001),
        ("SLOTS", "64", "slots", 64),
        ("RETRY_AFTER_S", "1", "retry_after_s", 1),
        ("RETRY_AFTER_S", "3600", "retry_after_s", 3600),
        ("DRAIN_S", "1", "drain_s", 1),
        ("DRAIN_S", "600", "drain_s", 600),
        ("MAX_HOLD_S", "86400", "max_hold_s", 86400),
        ("CONNECT_TIMEOUT_S", "0.001", "connect_timeout_s", 0.001),
        ("ID", "a" * 32, "id", "a" * 32),
        ("ID", "0-node", "id", "0-node"),
        ("LOG_LEVEL", "DEBUG", "log_level", "DEBUG"),
        ("LOG_LEVEL", "ERROR", "log_level", "ERROR"),
    ],
)
def test_boundaries_accepted(key, value, attr, expected):
    assert getattr(load({P + key: value}), attr) == expected


@pytest.mark.td("C10")
@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="mode 000 doesn't stop Windows or root from reading",
)
def test_unreadable_config_file(tmp_path):
    path = toml_file(tmp_path, "slots = 2\n")
    os.chmod(path, 0)
    try:
        refused({P + "CONFIG": path}, P + "CONFIG")
    finally:
        os.chmod(path, 0o600)


@pytest.mark.td("C10")
def test_dotenv_is_ignored(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(P + "SLOTS=5\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert load({}).slots == 1


NOT_LITERALS = ["example.com", "localhost", "", " 127.0.0.1", "127.1", "::%eth0", "::1%1"]


def v4(n: int) -> str:
    return str(IPv4Address(n))


def v6(n: int) -> str:
    """An IPv6 address from its integer: the repository allows no IPv6 literal but `::1`."""
    return str(IPv6Address(n))


DOC6 = 0x20010DB8 << 96  # the IPv6 documentation prefix (RFC 3849), inside the global /3
NON_LOOPBACK = [
    ALL_INTERFACES,
    "::",
    "192.0.2.10",
    v4((223 << 24) | 0xFFFFFF),  # the last address below multicast
    v4((169 << 24) | (253 << 16) | 0xFFFF),  # just below IPv4 link-local
    v4((169 << 24) | (255 << 16)),  # just above it
    v4(1 << 24),  # just above 0/8
    v6(DOC6 | 1),
    v6(0x2000 << 112),  # the global /3's first address
    v6((0x4000 << 112) - 1),  # and its last
    v6(0xFC00 << 112),  # the unique-local /7's first
    v6((0xFE00 << 112) - 1),  # and its last
]


def net(first: int, prefix: int, version: int) -> str:
    """A prefix's text, built from integers as `v6` builds an address."""
    return str(IPv4Network((first, prefix)) if version == 4 else IPv6Network((first, prefix)))


MULTICAST4 = f"a multicast address ({net(224 << 24, 4, 4)})"
RESERVED4 = f"a reserved address ({net(240 << 24, 4, 4)})"
THIS_NETWORK = f"a 'this network' address ({net(0, 8, 4)})"
NEITHER = f"neither global unicast ({net(0x2000 << 112, 3, 6)})" + (
    f" nor unique local ({net(0xFC00 << 112, 7, 6)})"
)
LINK_LOCAL6 = f"a link-local address ({net(0xFE80 << 112, 10, 6)})"
MAPPED = "an IPv4-mapped address (::ffff:0:0/96)"
LINK_LOCAL4 = f"a link-local address ({net(0xA9FE << 16, 16, 4)})"
MULTICAST6 = f"a multicast address ({net(0xFF00 << 112, 8, 6)})"
# (host, why) for each form the ruling on #164 refuses in every mode
REFUSED_FORMS = [
    (v4(224 << 24), MULTICAST4),
    (v4((224 << 24) | 1), MULTICAST4),
    (v4((240 << 24) - 1), MULTICAST4),
    (v4(2**32 - 1), "the broadcast address"),
    (v4(240 << 24), RESERVED4),
    (v4(2**32 - 2), RESERVED4),
    (v4((169 << 24) | (254 << 16)), LINK_LOCAL4),
    (v4((169 << 24) | (254 << 16) | 0x0101), LINK_LOCAL4),
    (v4((169 << 24) | (254 << 16) | 0xFFFF), LINK_LOCAL4),
    (v4(1), THIS_NETWORK),
    (v4((1 << 24) - 1), THIS_NETWORK),
    ("::ffff:127.0.0.1", MAPPED),  # accepted as non-loopback before #164
    ("::ffff:192.0.2.10", MAPPED),
    (v6(0xFFFF << 32), MAPPED),  # the mapped /96's first address
    (v6(0xFFFF << 32 | 0xFFFFFFFF), MAPPED),  # and its last
    (v6((0xFFFF << 32) - 1), NEITHER),  # just below it
    (v6(1 << 48), NEITHER),  # just above it
    (v6(0xFE80 << 112), LINK_LOCAL6),
    (v6(0xFE80 << 112 | 1), LINK_LOCAL6),
    (v6((0xFEC0 << 112) - 1), LINK_LOCAL6),
    (v6((0xFE80 << 112) - 1), NEITHER),  # just below link-local
    (v6(0xFF00 << 112), MULTICAST6),
    (v6(0xFF02 << 112 | 1), MULTICAST6),
    (v6(2**128 - 1), MULTICAST6),
    (v6((0xFF00 << 112) - 1), NEITHER),  # just below multicast
    (v6(0xFEC0 << 112 | 1), NEITHER),  # the old site-local prefix
    (v6((0x2000 << 112) - 1), NEITHER),
    (v6(0x4000 << 112), NEITHER),
    (v6((0xFC00 << 112) - 1), NEITHER),
    (v6(0xFE00 << 112), NEITHER),
    (v6(2), NEITHER),
    (v6(0x0100 << 112 | 1), NEITHER),  # the discard-only prefix
]
NEEDS_KEYS = "keys ([[keys]] in the SERIATIM_NODE_CONFIG file)"
NEEDS_NO_FLAG = "SERIATIM_NODE_ALLOW_UNAUTHENTICATED unset"


def every_mode(keys: bool, allow: bool) -> dict[str, str]:
    """`load_settings`'s environment for one mode: the baseline key file or none, the flag
    set or not."""
    return (BASELINE if keys else {}) | (env(allow_unauthenticated="true") if allow else {})


@pytest.mark.td("C11")
@pytest.mark.td("X7")
@pytest.mark.parametrize("keys", [False, True])
@pytest.mark.parametrize("allow", [False, True])
@pytest.mark.parametrize("host", NOT_LITERALS)
def test_listen_host_must_be_an_ip_literal_without_a_zone(host, allow, keys):
    with pytest.raises(ConfigError) as e:
        load_settings(every_mode(keys, allow) | env(listen_host=host))
    assert str(e.value) == (
        f"SERIATIM_NODE_LISTEN_HOST: {host!r} is not an IP literal without a zone"
    )


@pytest.mark.td("C11")
@pytest.mark.td("X7")
@pytest.mark.parametrize("keys", [False, True])
@pytest.mark.parametrize("allow", [False, True])
@pytest.mark.parametrize("host", ["::1", "127.0.0.2", "127.0.0.1"])
def test_listen_host_loopback_accepted_in_every_mode(host, allow, keys):
    environ = every_mode(keys, allow) | env(listen_host=host)
    if keys or allow:
        assert load_settings(environ).listen_host == host
    else:  # the listen address passes; the keys' own refusal stops it (REQ-15)
        with pytest.raises(ConfigError) as e:
            load_settings(environ)
        assert str(e.value) == config.NO_KEYS


@pytest.mark.td("X7")
@pytest.mark.parametrize("host", NON_LOOPBACK)
def test_a_non_loopback_listen_host_is_accepted_with_keys_and_no_flag(host):
    """TD-slice-4a §2.6 (REQ-15 lifted; Q15): the wildcards and any other address, with keys
    and the exposure check, which every sidecar runs."""
    s = load_settings(every_mode(keys=True, allow=False) | env(listen_host=host))
    assert s.listen_host == host and len(s.keys) == 1


@pytest.mark.td("X7")
@pytest.mark.parametrize(
    ("keys", "allow", "missing"),
    [
        (False, False, NEEDS_KEYS),
        (True, True, NEEDS_NO_FLAG),  # S2-R2: whatever the keys
        (False, True, NEEDS_KEYS + " and " + NEEDS_NO_FLAG),
    ],
)
@pytest.mark.parametrize("host", NON_LOOPBACK)
def test_a_non_loopback_listen_host_names_what_is_missing(host, keys, allow, missing, caplog):
    with caplog.at_level(logging.WARNING, logger="seriatim_node.config"):
        with pytest.raises(ConfigError) as e:
            load_settings(every_mode(keys, allow) | env(listen_host=host))
    assert str(e.value) == (
        f"SERIATIM_NODE_LISTEN_HOST: {host!r} is not a loopback address, so it needs {missing}"
    )
    assert warnings_in(caplog) == []  # a refused start logs no startup warning


@pytest.mark.td("X7")
@pytest.mark.parametrize("keys", [False, True])
@pytest.mark.parametrize("allow", [False, True])
@pytest.mark.parametrize(("host", "why"), REFUSED_FORMS)
def test_a_listen_host_that_is_not_loopback_a_wildcard_or_unicast_is_refused(
    host, why, allow, keys, caplog
):
    """The ruling on #164 (TD-slice-4a §2.6): link-local, multicast, IPv4-mapped and the other
    forms that are neither loopback, a wildcard nor unicast are refused in every mode, keys or
    not, before the keys rule, naming the variable and why."""
    with caplog.at_level(logging.WARNING, logger="seriatim_node.config"):
        with pytest.raises(ConfigError) as e:
            load_settings(every_mode(keys, allow) | env(listen_host=host))
    assert str(e.value) == (
        f"SERIATIM_NODE_LISTEN_HOST: {host!r} is {why};"
        " listen on loopback, a wildcard (0.0.0.0 or ::) or a unicast address"
    )
    assert warnings_in(caplog) == []


@pytest.mark.td("X7")
@pytest.mark.parametrize("keys", [False, True])
@pytest.mark.parametrize("allow", [False, True])
def test_the_listen_port_is_never_the_upstreams(keys, allow):
    """TD-slice-4a §2.6: so the exposure check can never mistake the sidecar for Ollama."""
    mode = every_mode(keys, allow)
    for port, url in [
        ("11435", None),
        ("12000", "http://127.0.0.1:12000"),
        ("1", "http://[::1]:1"),
    ]:
        environ = mode | env(listen_port=port) | (env(ollama_url=url) if url else {})
        with pytest.raises(ConfigError) as e:
            load_settings(environ)
        assert str(e.value) == (
            f"SERIATIM_NODE_LISTEN_PORT: {port} is the port of SERIATIM_NODE_OLLAMA_URL;"
            " listen on another"
        )
    started = every_mode(True, allow)  # with keys, so the other ports start in either mode
    assert load_settings(started | env(listen_port="11436")).listen_port == 11436
    environ = started | env(listen_port="11435", ollama_url="http://127.0.0.1:11436")
    assert load_settings(environ).listen_port == 11435


def test_settings_reads_no_source_but_its_arguments(monkeypatch):
    monkeypatch.setenv(P + "SLOTS", "7")
    assert Settings().slots == 1
    assert config.FIELDS == frozenset(Settings.model_fields)


@pytest.fixture
def node_env(monkeypatch):
    """A real `os.environ` without any `SERIATIM_NODE_*`, for `main()`; uvicorn never runs
    (the fake records its call), and a lock that `main()` takes is closed afterwards."""
    for key in list(os.environ):
        if key.startswith(P):
            monkeypatch.delenv(key)
    monkeypatch.setattr(app, "_SINGLETON_FD", None)
    calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(app.uvicorn, "run", lambda *a, **kw: calls.append((a, kw)))
    yield calls
    if app._SINGLETON_FD is not None:
        os.close(app._SINGLETON_FD)


async def _get(asgi, path: bytes) -> list[dict]:
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent.append(msg)

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "raw_path": path,
        "path": path.decode(),
        "query_string": b"",
        "headers": [],
    }
    await asgi(scope, receive, send)
    return sent


@pytest.mark.td("C8")
def test_main_invalid_config_exits_2(node_env, monkeypatch, capsys):
    monkeypatch.setenv(P + "SLOTS", "0")
    assert app.main([]) == 2
    assert "SERIATIM_NODE_SLOTS" in capsys.readouterr().err
    assert node_env == [] and app._SINGLETON_FD is None


@pytest.mark.td("C8")
def test_main_runs_uvicorn_with_one_h11_worker(node_env, monkeypatch, tmp_path):
    monkeypatch.setenv(P + "ALLOW_UNAUTHENTICATED", "true")
    monkeypatch.setenv(P + "LOCK_DIR", str(tmp_path))
    monkeypatch.setenv(P + "LISTEN_PORT", "12345")
    monkeypatch.setenv(P + "ID", "node-c")
    real_create_app = app.create_app
    seen: list[tuple] = []

    def create_app(settings):
        dispatcher = real_create_app(settings)

        async def recording(scope, receive, send):
            seen.append((scope, receive, send))
            await dispatcher(scope, receive, send)

        return recording

    monkeypatch.setattr(app, "create_app", create_app)
    assert app.main([]) == 0
    ((args, kwargs),) = node_env
    assert kwargs == {
        "host": "127.0.0.1",
        "port": 12345,
        "http": "h11",
        "proxy_headers": False,
        "workers": 1,
        "lifespan": "on",
        "log_config": None,
        "access_log": False,
        "server_header": False,
        "date_header": True,
    }
    (asgi,) = args
    # A plain 3-argument ASGI function, so uvicorn can never take it for a factory.
    assert inspect.iscoroutinefunction(asgi)
    assert list(inspect.signature(asgi).parameters) == ["scope", "receive", "send"]
    start, _ = anyio.run(_get, asgi, b"/seriatim/nope")
    ((scope, receive, send),) = seen  # handed on unchanged
    assert scope["raw_path"] == b"/seriatim/nope" and callable(receive) and callable(send)
    assert start["status"] == 404
    assert (b"x-seriatim-node", b"node-c") in start["headers"]
    assert app._SINGLETON_FD is not None  # taken before uvicorn starts
    assert (tmp_path / "upstream-11435.lock").is_file()


def test_main_exits_3_when_it_cannot_lock(node_env, monkeypatch, tmp_path, capsys):
    parent = tmp_path / "f"
    parent.write_text("x", encoding="utf-8")
    monkeypatch.setenv(P + "ALLOW_UNAUTHENTICATED", "true")
    monkeypatch.setenv(P + "LOCK_DIR", str(parent / "run"))
    assert app.main([]) == 3
    err = capsys.readouterr().err
    assert err.startswith("seriatim-node: cannot lock ") and str(parent) in err
    assert node_env == []


# --- CP1: the capacity settings (TD-slice-4b §2.6, §6) ------------------------------------------

UUID = "GPU-1a2b3c4d-0000-1111-2222-333344445555"
UUID2 = "GPU-9f8e7d6c-0000-1111-2222-333344445555"
MIG = "MIG-1a2b3c4d-0000-1111-2222-333344445555"
UPPER = UUID.upper()  # the prefix is upper case already: only the hex digits change


@pytest.mark.td("CP1")
@pytest.mark.parametrize(
    ("platform", "expected"),
    [("win32", "seriatim-ollama"), ("linux", "ollama.service"), ("darwin", "org.seriatim.ollama")],
)
def test_the_ollama_service_default_per_os(monkeypatch, platform, expected):
    monkeypatch.setattr(sys, "platform", platform)
    assert config.default_service() == expected
    assert load(env()).ollama_service == expected


@pytest.mark.td("CP1")
@pytest.mark.parametrize(
    ("visible", "order"),
    [
        ("", None),
        ("-1", None),
        (UUID, None),
        (UPPER, None),  # hex digits in either case
        (UUID, "FASTEST_FIRST"),  # the order matters only for indices
        (f"{UUID},{UUID2}", None),
        (MIG, None),
        ("0", "PCI_BUS_ID"),
        ("1,0,10", "PCI_BUS_ID"),
    ],
)
def test_cuda_visible_devices_forms_accepted(visible, order):
    extra = {"cuda_device_order": order} if order else {}
    s = load(env(cuda_visible_devices=visible, **extra))
    assert s.cuda_visible_devices == visible
    assert s.cuda_device_order == order


@pytest.mark.td("CP1")
def test_cuda_visible_devices_unset_is_every_device():
    s = load(env())
    assert s.cuda_visible_devices is None and s.visible().kind == "all"


@pytest.mark.td("CP1")
@pytest.mark.parametrize(
    ("visible", "order"),
    [
        ("GPU-1a2b3c4d", None),  # a UUID prefix: CUDA takes it, Seriatim doesn't (REQ-16)
        ("MIG-GPU-1a2b3c4d-0000-1111-2222-333344445555/0/0", None),  # the older MIG form
        ("0,-1", "PCI_BUS_ID"),
        ("+1", "PCI_BUS_ID"),
        ("0,+1", "PCI_BUS_ID"),
        ("00", "PCI_BUS_ID"),
        ("01", "PCI_BUS_ID"),
        ("gpu0", None),
        (f"0,{UUID}", "PCI_BUS_ID"),  # indices and UUIDs mixed
        ("0,0", "PCI_BUS_ID"),
        ("0,00", "PCI_BUS_ID"),
        (f"{UUID},{UPPER}", None),  # one UUID in two cases
        ("gpu-1a2b3c4d-0000-1111-2222-333344445555", None),  # the prefix is case-sensitive
        ("0,", "PCI_BUS_ID"),  # an empty entry
        ("0", None),  # indices without PCI_BUS_ID
        ("0", "FASTEST_FIRST"),
    ],
)
def test_cuda_visible_devices_forms_refused(visible, order):
    extra = {"cuda_device_order": order} if order else {}
    err = refused(env(cuda_visible_devices=visible, **extra), P + "CUDA_VISIBLE_DEVICES")
    assert str(err).startswith(P + "CUDA_VISIBLE_DEVICES: ")
    assert config.VISIBLE_VAR == P + "CUDA_VISIBLE_DEVICES"


@pytest.mark.td("CP1")
@pytest.mark.parametrize(
    ("key", "value", "attr", "expected"),
    [
        ("CAPACITY_PROBE", "auto", "capacity_probe", "auto"),
        ("CAPACITY_PROBE", "nvidia-smi", "capacity_probe", "nvidia-smi"),
        ("CAPACITY_PROBE", "apple-metal", "capacity_probe", "apple-metal"),
        ("CAPACITY_PROBE", "none", "capacity_probe", "none"),
        ("CAPACITY_PROBE", "cpu-only", "capacity_probe", "cpu-only"),  # #313
        ("CAPACITY_PROBE_TIMEOUT_S", "30", "capacity_probe_timeout_s", 30),
        ("CAPACITY_PROBE_TIMEOUT_S", "0.001", "capacity_probe_timeout_s", 0.001),
        ("CUDA_DEVICE_ORDER", "PCI_BUS_ID", "cuda_device_order", "PCI_BUS_ID"),
        ("CUDA_DEVICE_ORDER", "FASTEST_FIRST", "cuda_device_order", "FASTEST_FIRST"),
        ("OLLAMA_CONTEXT_LENGTH", "1", "ollama_context_length", 1),
        ("OLLAMA_CONTEXT_LENGTH", "131072", "ollama_context_length", 131072),
        ("OLLAMA_KV_CACHE_TYPE", "q8_0", "ollama_kv_cache_type", "q8_0"),
        ("OLLAMA_KV_CACHE_TYPE", "a" * 32, "ollama_kv_cache_type", "a" * 32),
        ("OLLAMA_FLASH_ATTENTION", "true", "ollama_flash_attention", True),
        ("OLLAMA_FLASH_ATTENTION", "0", "ollama_flash_attention", False),
        ("OLLAMA_SERVICE", "ollama", "ollama_service", "ollama"),
        ("OLLAMA_SERVICE", "s" * 256, "ollama_service", "s" * 256),
        ("OLLAMA_SERVICE", "my-ollama", "ollama_service", "my-ollama"),
    ],
)
def test_the_capacity_settings_accepted(key, value, attr, expected):
    assert getattr(load({P + key: value}), attr) == expected


@pytest.mark.td("CP1")
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("CAPACITY_PROBE", "nvidia"),
        ("CAPACITY_PROBE", "AUTO"),
        ("CAPACITY_PROBE_TIMEOUT_S", "0"),
        ("CAPACITY_PROBE_TIMEOUT_S", "30.001"),
        ("CAPACITY_PROBE_TIMEOUT_S", "nan"),
        ("CUDA_DEVICE_ORDER", "pci_bus_id"),
        ("CUDA_DEVICE_ORDER", ""),
        ("OLLAMA_CONTEXT_LENGTH", "0"),
        ("OLLAMA_CONTEXT_LENGTH", "2k"),
        ("OLLAMA_KV_CACHE_TYPE", ""),
        ("OLLAMA_KV_CACHE_TYPE", "a" * 33),
        ("OLLAMA_KV_CACHE_TYPE", "Q8_0"),
        ("OLLAMA_KV_CACHE_TYPE", "q8-0"),
        ("OLLAMA_FLASH_ATTENTION", "maybe"),
        ("OLLAMA_SERVICE", ""),
        ("OLLAMA_SERVICE", "s" * 257),
        ("OLLAMA_SERVICE", "-ollama"),  # it is passed to systemctl (§2.4)
        ("OLLAMA_SERVICE", "--version"),
        ("OLLAMA_SERVICE", "olla\nma"),
    ],
)
def test_the_capacity_settings_refused(key, value):
    err = refused({P + key: value}, P + key)
    assert str(err).startswith(P + key)


@pytest.mark.td("CP1")
def test_the_probe_fixture_needs_allow_unauthenticated(tmp_path):
    """TD-slice-4b Q1: the fixture replaces the probes, so it is test mode's only."""
    fixture = str(tmp_path / "probe.json")
    err = refused(env(probe_fixture=fixture), P + "PROBE_FIXTURE")
    assert str(err) == (
        "SERIATIM_NODE_PROBE_FIXTURE: allowed only with SERIATIM_NODE_ALLOW_UNAUTHENTICATED=true"
    )
    assert config.PROBE_FIXTURE_VAR == P + "PROBE_FIXTURE"
    # Keys don't stand in for the flag, and the file need not exist: it is read at each measurement.
    s = load(env(probe_fixture=fixture, allow_unauthenticated="true"))
    assert (s.probe_fixture, len(s.keys)) == (Path(fixture), 1)


@pytest.mark.td("CP1")
def test_create_app_refuses_what_load_settings_refuses(tmp_path):
    """`Settings` built directly never reaches a served app with a setting `load_settings`
    refuses (TD-slice-4b §2.5): the probe fixture outside test mode, a service name that looks
    like an option, and visible devices in a refused form."""
    key = config.KeyConfig(id="a", scope="admin", sha256="0" * 64)
    with pytest.raises(ConfigError) as e:
        app.create_app(Settings(keys=(key,), probe_fixture=tmp_path / "probe.json"))
    assert str(e.value) == config.PROBE_FIXTURE_NEEDS_ALLOW
    with pytest.raises(ConfigError) as e:
        app.create_app(Settings(keys=(key,), ollama_service="-x"))
    assert str(e.value).startswith(P + "OLLAMA_SERVICE: ")
    with pytest.raises(ConfigError) as e:
        app.create_app(Settings(keys=(key,), cuda_visible_devices="0"))
    assert str(e.value).startswith(P + "CUDA_VISIBLE_DEVICES: ")
    served = Settings(keys=(key,), probe_fixture=tmp_path / "p.json", allow_unauthenticated=True)
    assert app.create_app(served) is not None


@pytest.mark.td("CP1")
def test_main_exits_2_on_a_probe_fixture_outside_test_mode(node_env, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(P + "CONFIG", BASELINE[P + "CONFIG"])
    monkeypatch.setenv(P + "PROBE_FIXTURE", str(tmp_path / "probe.json"))
    assert app.main([]) == 2
    assert capsys.readouterr().err.startswith("seriatim-node: SERIATIM_NODE_PROBE_FIXTURE: ")
    assert node_env == [] and app._SINGLETON_FD is None


@pytest.mark.td("AS34")
@pytest.mark.parametrize(("value", "expected"), [("0", 0.0), ("1", 1.0), ("0.25", 0.25)])
def test_the_other_use_share_accepted(value, expected):
    """`SERIATIM_NODE_OTHER_USE_WARN_SHARE`, 0 to 1 (TD-slice-4c §6)."""
    assert load({P + "OTHER_USE_WARN_SHARE": value}).other_use_warn_share == expected


@pytest.mark.td("AS34")
@pytest.mark.parametrize("value", ["-0.1", "1.1", "nan", "ten"])
def test_the_other_use_share_refused(value):
    """Outside 0 to 1, startup exits 2 naming the variable (TD-slice-4c §6)."""
    refused({P + "OTHER_USE_WARN_SHARE": value}, P + "OTHER_USE_WARN_SHARE")


@pytest.mark.td("AS34")
@pytest.mark.parametrize(("value", "expected"), [("5", 5.0), ("3600", 3600.0), ("30.5", 30.5)])
def test_the_unload_recheck_accepted(value, expected):
    """`SERIATIM_NODE_UNLOAD_RECHECK_S`, 5 to 3600 s (TD-slice-4c §6, S4c-3d)."""
    assert load({P + "UNLOAD_RECHECK_S": value}).unload_recheck_s == expected


@pytest.mark.td("AS34")
@pytest.mark.parametrize("value", ["4.9", "3601", "nan", "inf", "thirty"])
def test_the_unload_recheck_refused(value):
    """Outside 5 to 3600 s, or not a finite number, startup exits 2 naming the variable."""
    refused({P + "UNLOAD_RECHECK_S": value}, P + "UNLOAD_RECHECK_S")
