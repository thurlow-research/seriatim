"""`probe_raw.py` (TD-slice-4b §2.2, §2.6): M17, the raw calls' parsers and the settings'
grammar, with no probe involved."""

from __future__ import annotations

import pytest

from seriatim_node.probe_raw import (
    APPS,
    DEVICE_ORDERS,
    INVENTORY,
    OLLAMA_EXECUTABLES,
    SERVICE_MAX,
    AppRow,
    InventoryRow,
    Malformed,
    Visible,
    basename,
    check_service,
    default_service,
    is_ollama,
    parse_apps,
    parse_inventory,
    parse_visible,
)

U0 = "GPU-0a1b2c3d-0000-4000-8000-00000000000a"
U1 = "GPU-0a1b2c3d-0000-4000-8000-00000000000b"
M0 = "MIG-0a1b2c3d-0000-4000-8000-00000000000c"
ROW0 = f"0, {U0}, Some GPU, 24576, 9000, 15576, 00000000:01:00.0"
ROW1 = f"1, {U1}, Other GPU, 12288, 0, 12288, 00000000:02:00.0"


@pytest.mark.td("M17")
def test_the_queries_are_req16s_with_the_bus_id():
    assert INVENTORY == (
        "nvidia-smi",
        "--query-gpu=index,uuid,name,memory.total,memory.used,memory.free,pci.bus_id",
        "--format=csv,noheader,nounits",
    )
    assert APPS == (
        "nvidia-smi",
        "--query-compute-apps=gpu_uuid,pid,process_name,used_memory",
        "--format=csv,noheader,nounits",
    )


@pytest.mark.td("M17")
def test_parse_inventory_reads_each_row():
    rows = parse_inventory(f"{ROW0}\n\n  \n{ROW1}\n")
    assert rows == [
        InventoryRow(0, U0, "Some GPU", 24576, 9000, 15576, "00000000:01:00.0"),
        InventoryRow(1, U1, "Other GPU", 12288, 0, 12288, "00000000:02:00.0"),
    ]


@pytest.mark.td("M17")
def test_parse_inventory_of_empty_output_has_no_rows():
    assert parse_inventory("") == []
    assert parse_inventory("\n \n") == []


@pytest.mark.td("M17")
def test_a_name_holding_commas_still_parses():
    (row,) = parse_inventory(f"0, {U0}, Card, Model, X, 100, 10, 90, 00000000:01:00.0")
    assert row.name == "Card,Model,X"
    assert (row.total_mib, row.used_mib, row.free_mib) == (100, 10, 90)


@pytest.mark.td("M17")
def test_memory_figures_equal_to_the_total_are_allowed():
    (row,) = parse_inventory(f"0, {U0}, g, 100, 100, 100, b")
    assert row.used_mib == row.free_mib == 100


@pytest.mark.td("M17")
@pytest.mark.parametrize(
    "line",
    [
        f"0, {U0}, 100, 10, 90, b",  # six fields
        f"x, {U0}, g, 100, 10, 90, b",  # index not an integer
        f"-0, {U0}, g, 100, 10, 90, b",  # a sign on the index
        f"0, {U0}, g, [N/A], 10, 90, b",
        f"0, {U0}, g, 100, [Not Supported], 90, b",
        f"0, {U0}, g, 100, 10, [N/A], b",
        f"0, {U0}, g, +100, 10, 90, b",
        f"0, {U0}, g, 100, -1, 90, b",
        f"0, {U0}, g, 100, 1.5, 90, b",
        f"0, {U0}, g, 100, ١٠, 90, b",  # digits of another script
        f"0, {U0}, g, 100, 101, 0, b",  # used above total
        f"0, {U0}, g, 100, 0, 101, b",  # free above total
    ],
)
def test_parse_inventory_refuses_a_malformed_row(line):
    with pytest.raises(Malformed):
        parse_inventory(line)


@pytest.mark.td("M17")
def test_a_repeated_uuid_or_index_is_malformed():
    with pytest.raises(Malformed, match="repeated"):
        parse_inventory(f"{ROW0}\n{ROW1.replace(U1, U0.lower())}")
    with pytest.raises(Malformed, match="repeated"):
        parse_inventory(f"{ROW0}\n{ROW1.replace('1, GPU', '0, GPU')}")


@pytest.mark.td("M17")
def test_parse_apps_reads_each_row():
    rows = parse_apps(f"{U0}, 4242, C:\\Program Files\\Ollama\\ollama.exe, 8200\n\n{U1}, 7, x, 0\n")
    assert rows == [
        AppRow(U0, 4242, "C:\\Program Files\\Ollama\\ollama.exe", 8200),
        AppRow(U1, 7, "x", 0),
    ]
    assert parse_apps("") == []


@pytest.mark.td("M17")
def test_a_process_name_holding_commas_still_parses():
    (row,) = parse_apps(f"{U0}, 1, C:\\a, b\\c,d.exe, 5")
    assert row.process_name == "C:\\a,b\\c,d.exe"
    assert row.used_mib == 5


@pytest.mark.td("M17")
@pytest.mark.parametrize(
    "used", ["[N/A]", "[Insufficient Permissions]", "[Not Supported]", "[]", "[Anything Else]"]
)
def test_any_bracketed_used_memory_is_unknown(used):
    (row,) = parse_apps(f"{U0}, 1, ollama, {used}")
    assert row.used_mib is None


@pytest.mark.td("M17")
@pytest.mark.parametrize(
    "line",
    [
        f"{U0}, 1, 5",  # three fields
        f"{U0}, x, ollama, 5",  # pid not an integer
        f"{U0}, -1, ollama, 5",
        f"{U0}, 1, ollama, N/A",  # unbracketed
        f"{U0}, 1, ollama, -5",
        f"{U0}, 1, ollama, +5",
        f"{U0}, 1, ollama, [N/A",
    ],
)
def test_parse_apps_refuses_a_malformed_row(line):
    with pytest.raises(Malformed):
        parse_apps(line)


@pytest.mark.td("M17")
@pytest.mark.parametrize("sep", ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", " ", " "])
def test_rows_split_on_newline_alone_so_no_other_separator_forges_a_row(sep):
    (row,) = parse_inventory(f"0, {U0}, Some{sep}GPU, 24576, 9000, 15576, 00000000:01:00.0\r\n")
    assert row.name == f"Some{sep}GPU"
    assert row.bus_id == "00000000:01:00.0"  # one trailing \r gone
    forged = f"/home/x/a{sep}{U1}, 7, ollama"  # a path that would end in a row of its own
    (app,) = parse_apps(f"{U0}, 1, {forged}, 5\n")
    assert app.process_name == forged.replace(", ", ",")
    assert (app.gpu_uuid, app.pid, app.used_mib) == (U0, 1, 5)


@pytest.mark.td("M17")
def test_a_decimal_field_past_thirty_digits_is_malformed():
    (row,) = parse_inventory(f"0, {U0}, g, {'9' * 30}, 0, 0, b")
    assert row.total_mib == int("9" * 30)
    for digits in (31, 5000):  # past 4300, int() would raise a ValueError of its own
        with pytest.raises(Malformed):
            parse_inventory(f"0, {U0}, g, {'9' * digits}, 0, 0, b")
        with pytest.raises(Malformed):
            parse_apps(f"{U0}, {'1' * digits}, ollama, 5")


# --- parse_visible: §2.6's grammar, each form CP1 lists -------------------------------------------


@pytest.mark.td("M17")
def test_unset_empty_and_minus_one():
    assert parse_visible(None, None) == Visible("all")
    assert parse_visible("", None) == Visible("none")
    assert parse_visible("-1", None) == Visible("none")


@pytest.mark.td("M17")
def test_full_uuids_in_either_case_and_mig_entries_are_accepted():
    assert parse_visible(f"{U0},{U1.upper()}", None) == Visible("uuids", uuids=(U0, U1.upper()))
    assert parse_visible(M0, None) == Visible("uuids", uuids=(M0,))
    assert parse_visible(f"{U0},{M0}", "FASTEST_FIRST").kind == "uuids"


@pytest.mark.td("M17")
def test_indices_with_pci_bus_id_are_accepted():
    assert parse_visible("0", "PCI_BUS_ID") == Visible("indices", indices=(0,))
    assert parse_visible("2,0,10", "PCI_BUS_ID") == Visible("indices", indices=(2, 0, 10))


@pytest.mark.td("M17")
@pytest.mark.parametrize(
    ("value", "order"),
    [
        ("GPU-0a1b2c3d", None),  # a UUID prefix: CUDA takes it, Seriatim doesn't
        ("gpu-0a1b2c3d-0000-4000-8000-00000000000a", None),  # the prefix is case-sensitive
        ("MIG-GPU-0a1b2c3d-0000-4000-8000-00000000000a/0/0", None),
        ("mig-0a1b2c3d-0000-4000-8000-00000000000c", None),
        (U0 + "0", None),
        ("0,-1", "PCI_BUS_ID"),
        ("+1", "PCI_BUS_ID"),
        ("00", "PCI_BUS_ID"),
        ("01", "PCI_BUS_ID"),
        ("one", "PCI_BUS_ID"),
        ("0,,1", "PCI_BUS_ID"),
        ("0, 1", "PCI_BUS_ID"),
        (",", "PCI_BUS_ID"),
        (f"0,{U0}", "PCI_BUS_ID"),  # mixed
        (f"{U0},0", "PCI_BUS_ID"),
        ("0,0", "PCI_BUS_ID"),  # repeats
        ("0,00", "PCI_BUS_ID"),
        (f"{U0},{U0.upper()}", None),
        (f"{M0},{M0.upper()}", None),
        ("0", None),  # indices need PCI_BUS_ID
        ("0", "FASTEST_FIRST"),
    ],
)
def test_the_refused_forms(value, order):
    with pytest.raises(ValueError):
        parse_visible(value, order)


@pytest.mark.td("M17")
def test_each_refusal_says_why_without_the_setting():
    with pytest.raises(ValueError, match="^an entry is repeated$"):
        parse_visible("1,1", "PCI_BUS_ID")
    with pytest.raises(ValueError, match="^an entry is repeated$"):
        parse_visible(f"{U0},{U0}", None)
    with pytest.raises(ValueError, match="^indices and UUIDs can't be mixed$"):
        parse_visible(f"{U0},1", "PCI_BUS_ID")
    with pytest.raises(ValueError, match="PCI_BUS_ID"):
        parse_visible("1", None)
    with pytest.raises(ValueError, match="full GPU- or MIG- UUID, or an index"):
        parse_visible("x", None)


@pytest.mark.td("M17")
def test_an_index_is_at_most_thirty_digits():
    big = "9" * 30
    assert parse_visible(big, "PCI_BUS_ID") == Visible("indices", indices=(int(big),))
    for digits in (31, 5000):  # past 4300, int() would raise a ValueError of its own
        with pytest.raises(ValueError, match="^each entry must be a full GPU- or MIG- UUID"):
            parse_visible("9" * digits, "PCI_BUS_ID")


@pytest.mark.td("M17")
def test_the_device_orders_are_cudas_two():
    assert DEVICE_ORDERS == {"PCI_BUS_ID", "FASTEST_FIRST"}


# --- is_ollama, the service -----------------------------------------------------------------------


@pytest.mark.td("M17")
@pytest.mark.parametrize("name", sorted(OLLAMA_EXECUTABLES))
def test_each_ollama_executable_matches_as_a_path_in_any_case(name):
    assert is_ollama(name)
    assert is_ollama("C:\\Program Files\\Ollama\\" + name.upper())
    assert is_ollama("C:/Users/someone/AppData/" + name.title())
    assert is_ollama("/usr/local/bin/" + name)


@pytest.mark.td("M17")
@pytest.mark.parametrize(
    "name", ["ollama-helper", "ollama.exe.bak", "my-ollama", "", "/usr/bin/", "ollama/x"]
)
def test_other_names_are_refused(name):
    assert not is_ollama(name)


@pytest.mark.td("M17")
def test_the_executables_are_ollamas_four():
    assert OLLAMA_EXECUTABLES == {
        "ollama",
        "ollama.exe",
        "ollama_llama_server",
        "ollama_llama_server.exe",
    }
    assert basename("a/b\\c") == "c"
    assert basename("c") == "c"


@pytest.mark.td("M17")
def test_the_default_service_per_platform():
    assert default_service("win32") == "seriatim-ollama"
    assert default_service("linux") == "ollama.service"
    assert default_service("darwin") == "org.seriatim.ollama"


@pytest.mark.td("M17")
@pytest.mark.parametrize(
    ("name", "why"),
    [
        ("", "1 to 256"),
        ("x" * (SERVICE_MAX + 1), "1 to 256"),
        ("-x", "begin with '-'"),
        ("--help", "begin with '-'"),
        ("a\nb", "control"),
        ("a\x7fb", "control"),
        ("a\x00", "control"),
    ],
)
def test_check_service_refuses(name, why):
    with pytest.raises(ValueError, match=why):
        check_service(name)


@pytest.mark.td("M17")
@pytest.mark.parametrize(
    "name", ["x", "x" * SERVICE_MAX, "a-b", "ollama.service", "seriatim ollama"]
)
def test_check_service_accepts(name):
    check_service(name)
