"""Tests for Assembly.from_external and the isasim-external-1 bundle format."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rpkbin import isasim as isa
from rpkbin.isasim.cli import main as isasim_cli_main

from .test_assembler import machine


def _write_machine_file(path: Path) -> Path:
    path.write_text(
        """from rpkbin.isasim import MCU

mcu = MCU("ext_cli_demo")
mcu.space("prog", cell_bits=8, size=32, access="ro", reset_state="uninitialized", init=0, is_program=True)
mcu.reg("pc", bits=5, reset=0, is_pc=True)
mcu.reg("value", bits=8, reset=0)
for pol in ("on_undefined_opcode", "on_out_of_range", "on_write_to_readonly", "on_uninitialized_read"):
    getattr(mcu, pol)("stop")

@mcu.instr("0001 iiii", syntax="ADD {i}", cycles=1)
def add(st, i):
    st.reg["value"] = (st.reg["value"] + i) & 0xFF

@mcu.instr("1111 0000", syntax="END", cycles=1)
def end(st):
    st.halt("done")
""",
        encoding="utf-8",
    )
    return path


def _sample_external_image(mcu: isa.MCU, *, case_sensitive_names: bool = False) -> isa.Assembly:
    sources = {
        "src/main.c": "int main(void) {\n    helper();\n    return 0;\n}\n",
        "src/helper.c": "const int table = 7;\nvoid helper(void) {\n    /* body */\n}\n",
    }
    cells = {
        0: 0x35,  # GO 5 (helper)
        2: 0xF0,  # END
        4: 0x07,  # table data
        5: 0x13,  # ADD 3
        6: 0x32,  # GO 2 (return to END)
    }
    records = (
        isa.SourceRecord(0, "src/main.c", 2, (0x35,), True),
        isa.SourceRecord(2, "src/main.c", 3, (0xF0,), True),
        isa.SourceRecord(4, "src/helper.c", 1, (0x07,), False),
        isa.SourceRecord(5, "src/helper.c", 2, (0x13,), True),
        isa.SourceRecord(6, "src/helper.c", 4, (0x32,), True),
    )
    return isa.Assembly.from_external(
        mcu,
        cells=cells,
        sources=sources,
        main_key="src/main.c",
        records=records,
        symbols={"Main_Entry": 0, "Helper_Fn": 5, "Table_Data": 4},
        constants={"TABLE_CONST": 7, "NEG_CONST": -4},
        case_sensitive_names=case_sensitive_names,
    )


def test_from_external_roundtrip_sim_stimulus_and_cli(tmp_path: Path, capsys):
    mcu = machine()
    image = _sample_external_image(mcu, case_sensitive_names=False)

    assert image.main_key == "src/main.c"
    assert image.sources == {
        "src/main.c": "int main(void) {\n    helper();\n    return 0;\n}\n",
        "src/helper.c": "const int table = 7;\nvoid helper(void) {\n    /* body */\n}\n",
    }
    assert list(image.cells.items()) == [(0, 0x35), (2, 0xF0), (4, 0x07), (5, 0x13), (6, 0x32)]
    assert image.symbols == {"Main_Entry": 0, "Helper_Fn": 5, "Table_Data": 4}
    assert image.constants == {"TABLE_CONST": 7, "NEG_CONST": -4}
    assert len(image.records()) == 5
    assert "0005  13  src/helper.c:2  void helper(void) {" in image.listing()

    bundle_path = tmp_path / "prog.isa.json"
    image.save(bundle_path)
    raw = json.loads(bundle_path.read_text(encoding="utf-8"))
    assert raw["format"] == "isasim-external-1"
    assert raw["main"] == "src/main.c"
    assert raw["options"] == {"case_sensitive_names": False}
    assert set(raw["sources_sha256"]) == {"src/main.c", "src/helper.c"}

    loaded = isa.Assembly.load(mcu, bundle_path)
    assert loaded.cells == image.cells
    assert loaded.records() == image.records()
    assert loaded.symbols == image.symbols
    assert loaded.constants == image.constants
    assert loaded.sources == image.sources
    assert loaded.main_key == "src/main.c"

    with isa.Simulator(mcu) as sim:
        sim.load_assembly(loaded)
        assert sim.source_line(5) == ("src/helper.c", 2)
        assert sim.source_context(5, context=1) == [
            (1, "const int table = 7;", False),
            (2, "void helper(void) {", True),
            (3, "    /* body */", False),
        ]
        # Case-insensitive symbol lookup via Stimulus
        sim.at_pc("helper_fn").set("value", 10)
        # Executable vs data-only source breakpoints
        bp = sim.add_breakpoint("helper.c:2")
        with pytest.raises(isa.TargetError, match="no instruction"):
            sim.add_breakpoint("helper.c:1")

        res1 = sim.run(max_steps=10)
        assert res1.stop_reason == "breakpoint"
        assert res1.pc == 5
        assert sim.read("value") == 0

        sim.delete(bp)
        res2 = sim.run(max_steps=10)
        assert res2.stop_reason == "halted"
        # at_pc set value=10 before executing ADD 3 -> 13
        assert sim.read("value") == 13

        sim.reset()
        assert sim.source_line(0) == ("src/main.c", 2)

    # Empty records are permitted
    bare = isa.Assembly.from_external(
        mcu,
        cells={0: 0xF0},
        sources={"main.c": "int main(void) { return 0; }\n"},
        main_key="main.c",
    )
    assert bare.records() == ()
    assert bare.listing() == "\n"
    with isa.Simulator(mcu) as sim:
        sim.load_assembly(bare)
        assert sim.run(max_steps=5).stop_reason == "halted"

    # CLI `rpk-isasim run` with an isasim-external-1 bundle
    mcu_file = _write_machine_file(tmp_path / "cli_mcu.py")
    cli_mcu = isa.load_mcu(mcu_file)
    cli_image = isa.Assembly.from_external(
        cli_mcu,
        cells={0: 0x15, 1: 0xF0},
        sources={"app.c": "add5();\nhalt();\n"},
        main_key="app.c",
        records=(
            isa.SourceRecord(0, "app.c", 1, (0x15,), True),
            isa.SourceRecord(1, "app.c", 2, (0xF0,), True),
        ),
        symbols={"start": 0},
    )
    cli_bundle = tmp_path / "cli_prog.isa.json"
    cli_image.save(cli_bundle)
    rc = isasim_cli_main(["run", str(mcu_file), str(cli_bundle), "--max-steps", "10"])
    assert rc == 0
    assert "RESULT stop_reason=halted" in capsys.readouterr().out


def test_from_external_validation_rejects_invalid_inputs():
    mcu = machine()
    valid_sources = {"main.c": "line1\nline2\n"}
    valid_cells = {0: 0x11, 1: 0xF0}

    with pytest.raises(isa.AssemblyError, match="expected MCU"):
        isa.Assembly.from_external(
            "not_an_mcu",  # type: ignore[arg-type]
            cells=valid_cells,
            sources=valid_sources,
            main_key="main.c",
        )

    with pytest.raises(isa.AssemblyError, match="case_sensitive_names"):
        isa.Assembly.from_external(
            mcu,
            cells=valid_cells,
            sources=valid_sources,
            main_key="main.c",
            case_sensitive_names=1,  # type: ignore[arg-type]
        )

    for bad_sources in ({}, "main.c", {"": "x"}, {"main.c": 123}):
        with pytest.raises(isa.AssemblyError):
            isa.Assembly.from_external(
                mcu,
                cells=valid_cells,
                sources=bad_sources,  # type: ignore[arg-type]
                main_key="main.c",
            )

    for bad_main in ("", "missing.c", 123):
        with pytest.raises(isa.AssemblyError):
            isa.Assembly.from_external(
                mcu,
                cells=valid_cells,
                sources=valid_sources,
                main_key=bad_main,  # type: ignore[arg-type]
            )

    for bad_cells in (
        {},
        [0xF0],
        {True: 0xF0},
        {0: True},
        {-1: 0xF0},
        {64: 0xF0},
        {0: 256},
        {0: -1},
    ):
        with pytest.raises(isa.AssemblyError):
            isa.Assembly.from_external(
                mcu,
                cells=bad_cells,  # type: ignore[arg-type]
                sources=valid_sources,
                main_key="main.c",
            )

    # Empty source file cannot have any SourceRecord
    with pytest.raises(isa.AssemblyError):
        isa.Assembly.from_external(
            mcu,
            cells={0: 0xF0},
            sources={"empty.c": ""},
            main_key="empty.c",
            records=(isa.SourceRecord(0, "empty.c", 1, (0xF0,), True),),
        )

    bad_record_cases = [
        "not_records",
        b"bytes",
        {0: "dict"},
        ("not_a_record",),
        (isa.SourceRecord(True, "main.c", 1, (0x11,), True),),  # type: ignore[arg-type]
        (isa.SourceRecord(64, "main.c", 1, (0x11,), True),),
        (isa.SourceRecord(0, "missing.c", 1, (0x11,), True),),
        (isa.SourceRecord(0, "main.c", 0, (0x11,), True),),
        (isa.SourceRecord(0, "main.c", 3, (0x11,), True),),
        (isa.SourceRecord(0, "main.c", True, (0x11,), True),),  # type: ignore[arg-type]
        (isa.SourceRecord(0, "main.c", 1, (), True),),
        (isa.SourceRecord(0, "main.c", 1, [0x11], True),),  # type: ignore[arg-type]
        (isa.SourceRecord(0, "main.c", 1, (0x11,), 1),),  # type: ignore[arg-type]
        # Mismatched cell value vs cells map
        (isa.SourceRecord(0, "main.c", 1, (0x12,), True),),
        # Record cell address absent from cells map
        (isa.SourceRecord(2, "main.c", 1, (0x11,), True),),
        # Overlapping records
        (
            isa.SourceRecord(0, "main.c", 1, (0x11, 0xF0), True),
            isa.SourceRecord(1, "main.c", 2, (0xF0,), False),
        ),
        # Record exceeding program size
        (isa.SourceRecord(63, "main.c", 1, (0x11, 0xF0), True),),
    ]
    for bad_records in bad_record_cases:
        with pytest.raises(isa.AssemblyError):
            isa.Assembly.from_external(
                mcu,
                cells=valid_cells if bad_records != bad_record_cases[-1] else {63: 0x11},
                sources=valid_sources,
                main_key="main.c",
                records=bad_records,  # type: ignore[arg-type]
            )

    # Symbol and constant validation & case-folding collisions
    for bad_syms in (["a"], {"": 0}, {"a": True}, {"a": -1}, {"a": 64}):
        with pytest.raises(isa.AssemblyError):
            isa.Assembly.from_external(
                mcu,
                cells=valid_cells,
                sources=valid_sources,
                main_key="main.c",
                symbols=bad_syms,  # type: ignore[arg-type]
            )

    for bad_consts in (["a"], {"": 1}, {"a": True}, {"a": "1"}):
        with pytest.raises(isa.AssemblyError):
            isa.Assembly.from_external(
                mcu,
                cells=valid_cells,
                sources=valid_sources,
                main_key="main.c",
                constants=bad_consts,  # type: ignore[arg-type]
            )

    with pytest.raises(isa.AssemblyError, match="duplicate name"):
        isa.Assembly.from_external(
            mcu,
            cells=valid_cells,
            sources=valid_sources,
            main_key="main.c",
            symbols={"Main": 0, "main": 1},
            case_sensitive_names=False,
        )

    with pytest.raises(isa.AssemblyError, match="duplicate name"):
        isa.Assembly.from_external(
            mcu,
            cells=valid_cells,
            sources=valid_sources,
            main_key="main.c",
            constants={"Flag": 1, "flag": 2},
            case_sensitive_names=False,
        )

    with pytest.raises(isa.AssemblyError, match="duplicate name"):
        isa.Assembly.from_external(
            mcu,
            cells=valid_cells,
            sources=valid_sources,
            main_key="main.c",
            symbols={"Entry": 0},
            constants={"entry": 1},
            case_sensitive_names=False,
        )


def test_load_external_rejects_tampered_bundles(tmp_path: Path):
    mcu = machine()
    image = _sample_external_image(mcu, case_sensitive_names=True)
    bundle = tmp_path / "valid.isa.json"
    image.save(bundle)
    base_payload = json.loads(bundle.read_text(encoding="utf-8"))

    def write_and_load(mutator):
        data = json.loads(json.dumps(base_payload))
        mutator(data)
        bad = tmp_path / "bad.isa.json"
        bad.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        with pytest.raises(isa.LoadError):
            isa.Assembly.load(mcu, bad)

    write_and_load(lambda d: d["sources_sha256"].__setitem__("src/main.c", "0" * 64))
    write_and_load(lambda d: d.__setitem__("isa_hash", "0" * 64))
    write_and_load(lambda d: d.__setitem__("cell_bits", 16))
    write_and_load(lambda d: d["options"].__setitem__("extra", 1))
    write_and_load(lambda d: d["options"].__setitem__("case_sensitive_names", "yes"))
    write_and_load(lambda d: d["cells"].append([0, 0x35]))
    write_and_load(lambda d: d.__setitem__("cells", list(reversed(d["cells"]))))
    write_and_load(lambda d: d["lines"][0].__setitem__("instruction", 1))
    write_and_load(lambda d: d.__setitem__("extra_top", True))
