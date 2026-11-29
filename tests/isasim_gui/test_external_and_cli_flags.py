"""Tests for external bundles, same-line row promotion, and assembly CLI flags in isasim_gui."""

from __future__ import annotations

from pathlib import Path

import pytest

from rpkbin import isasim as isa
from rpkbin.app.isasim_gui.cli import build_parser, main as gui_cli_main
from rpkbin.app.isasim_gui.session import DebugSession

def _write_word_mcu(path: Path) -> Path:
    path.write_text(
        """from rpkbin.isasim import MCU

mcu = MCU("word_demo")
mcu.space("prog", cell_bits=16, size=64, access="ro", reset_state="uninitialized", init=0, is_program=True)
mcu.space("data", cell_bits=16, size=32, access="rw", reset_state="initialized", init=0)
mcu.reg("pc", bits=6, reset=0, is_pc=True)
mcu.reg("r0", bits=16, reset=0)
mcu.reg("link", bits=6, reset=0)
for pol in ("on_undefined_opcode", "on_out_of_range", "on_write_to_readonly", "on_uninitialized_read"):
    getattr(mcu, pol)("stop")

@mcu.instr("0001 0000 iiii iiii", syntax="LDI r0, {i}", cycles=1)
def ldi(st, i):
    st.reg["r0"] = i

@mcu.instr("0101 0000 aaaaaaaa", syntax="ST r0, [{a}]", cycles=1)
def st_mem(st, a):
    st.mem["data"][a] = st.reg["r0"]

@mcu.instr("1000 0000 0000 1001 0000 0000 aaaaaaaa", syntax="CALL {a}", cycles=1, kind="call")
def call(st, a):
    st.reg["link"] = st.next_pc
    st.next_pc = a

@mcu.instr("1001 0000 0000 0000", syntax="RET", cycles=1, kind="return")
def ret(st):
    st.next_pc = st.reg["link"]

@mcu.instr("1111 1111 1111 1111", syntax="HLT", cycles=1)
def hlt(st):
    st.halt("done")
""",
        encoding="utf-8",
    )
    return path


def _write_byte_mcu(path: Path) -> Path:
    path.write_text(
        """from rpkbin.isasim import MCU

mcu = MCU("byte_demo")
mcu.space("prog", cell_bits=8, size=64, access="ro", reset_state="uninitialized", init=0, is_program=True)
mcu.space("data", cell_bits=8, size=16, access="rw", reset_state="initialized", init=0)
mcu.reg("pc", bits=6, reset=0, is_pc=True)
mcu.reg("r0", bits=8, reset=0)
for pol in ("on_undefined_opcode", "on_out_of_range", "on_write_to_readonly", "on_uninitialized_read"):
    getattr(mcu, pol)("stop")

@mcu.instr("0001 iiii", syntax="LDI {i}", cycles=1)
def ldi(st, i):
    st.reg["r0"] = i

@mcu.instr("0010 0000", syntax="CALL", cycles=1, kind="call")
def call(st):
    pass

@mcu.instr("0011 0000", syntax="RET", cycles=1, kind="return")
def ret(st):
    pass

@mcu.instr("1111 0000", syntax="HLT", cycles=1)
def hlt(st):
    st.halt("done")
""",
        encoding="utf-8",
    )
    return path


def test_gui_session_with_external_bundle_and_same_line_promotion(tmp_path: Path):
    mcu_path = _write_word_mcu(tmp_path / "word_mcu.py")
    mcu = isa.load_mcu(mcu_path)
    # Encodings from word_mcu:
    # LDI r0, i -> 0x1000 | i
    # ST r0, [a] -> 0x5000 | a
    # CALL a -> (0x8009, a)
    # RET -> 0x9000
    # HLT -> 0xFFFF
    sources = {
        "main.c": (
            "int x = 1; call_sub();\n"
            "int after = 2;\n"
            "halt_now();\n"
        ),
        "sub.c": (
            "void sub(void) {\n"
            "    acc = 7;\n"
            "    return;\n"
            "}\n"
        ),
    }
    cells = {
        0: 0x0042,  # data on main.c line 1
        1: 0x8009,  # CALL 0x10 word 0 (instruction on main.c line 1 -> promotes row!)
        2: 0x0010,  # CALL 0x10 word 1
        3: 0x5010,  # ST r0, [0x10] (main.c line 3)
        4: 0xFFFF,  # HLT (main.c line 3 -> second instruction on line 3, first wins!)
        0x10: 0x1007,  # LDI r0, 7 (sub.c line 2)
        0x11: 0x9000,  # RET (sub.c line 3)
    }
    records = (
        isa.SourceRecord(0, "main.c", 1, (0x0042,), False),
        isa.SourceRecord(1, "main.c", 1, (0x8009, 0x0010), True),
        isa.SourceRecord(3, "main.c", 3, (0x5010,), True),
        isa.SourceRecord(4, "main.c", 3, (0xFFFF,), True),
        isa.SourceRecord(0x10, "sub.c", 2, (0x1007,), True),
        isa.SourceRecord(0x11, "sub.c", 3, (0x9000,), True),
    )
    image = isa.Assembly.from_external(
        mcu,
        cells=cells,
        sources=sources,
        main_key="main.c",
        records=records,
        symbols={"main": 1, "sub": 0x10},
        constants={"MAGIC": 42},
        case_sensitive_names=False,
    )
    bundle = tmp_path / "prog.isa.json"
    image.save(bundle)

    session = DebugSession(mcu_path, bundle)
    st = session.get_state()
    main_rows = st["files"]["main.c"]
    # Line 1 had data at 0x00 followed by 2-cell instruction at 0x01 -> promoted to instruction!
    assert main_rows[0]["is_instr"] is True
    assert main_rows[0]["addr"] == 1
    assert main_rows[0]["addr_hex"] == "0x01"
    assert main_rows[0]["cells_hex"] == "8009 0010"
    assert main_rows[0]["addresses"] == [1]
    # Line 3 had two instructions (0x03 and 0x04) -> first-instruction wins for addr, both in addresses
    assert main_rows[2]["is_instr"] is True
    assert main_rows[2]["addr"] == 3
    assert main_rows[2]["cells_hex"] == "5010"
    assert main_rows[2]["addresses"] == [3, 4]
    assert st["constants"] == {"MAGIC": 42}

    # Set PC onto promoted line 1, toggle breakpoint on sub.c:2, add watchpoint on data[0x10]
    st = session.set_pc("main.c", 1)
    assert st["status"]["pc"] == 1
    session.toggle_breakpoint("sub.c", 2)
    session.add_watchpoint("data[0x10]", kind="w")

    # Step Over on CALL at 0x01 stops at breakpoint inside sub.c:2
    st = session.step_over()
    assert st["status"]["stop_reason"] == "breakpoint"
    assert st["status"]["pc"] == 0x10
    assert st["status"]["active_file"] == "sub.c"
    assert st["status"]["active_line"] == 2

    # Step Back restores pre-Step-Over state
    st = session.step_back()
    assert st["status"]["stop_reason"] == "step_back"
    assert st["status"]["pc"] == 1

    # Clear breakpoint, step into sub.c:2, then Step Out back to main.c:3 (addr 3)
    session.clear_breakpoints()
    session.step_in()  # executes CALL -> pc=0x10
    st = session.step_out()
    assert st["status"]["pc"] == 3

    # Continue hits watchpoint on data[0x10] at ST r0, [0x10]
    st = session.continue_run()
    assert st["status"]["stop_reason"] == "watchpoint"
    assert st["status"]["pc"] == 4

    # Update external bundle on disk (insert a comment line in main.c) and verify reload() + breakpoint relocation
    session.toggle_breakpoint("main.c", 3)
    updated_sources = {
        "main.c": "// inserted\n" + sources["main.c"],
        "sub.c": sources["sub.c"],
    }
    updated_records = (
        isa.SourceRecord(0, "main.c", 2, (0x0042,), False),
        isa.SourceRecord(1, "main.c", 2, (0x8009, 0x0010), True),
        isa.SourceRecord(3, "main.c", 4, (0x5010,), True),
        isa.SourceRecord(4, "main.c", 4, (0xFFFF,), True),
        isa.SourceRecord(0x10, "sub.c", 2, (0x1007,), True),
        isa.SourceRecord(0x11, "sub.c", 3, (0x9000,), True),
    )
    isa.Assembly.from_external(
        mcu,
        cells=cells,
        sources=updated_sources,
        main_key="main.c",
        records=updated_records,
        symbols={"main": 1, "sub": 0x10},
        constants={"MAGIC": 42},
        case_sensitive_names=False,
    ).save(bundle)
    reloaded = session.reload()
    assert reloaded["files"]["main.c"][3]["bp_cond"] == ""


def test_gui_cli_and_session_assembly_flags_and_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mcu_path = _write_byte_mcu(tmp_path / "byte_mcu.py")
    inc_dir = tmp_path / "inc"
    inc_dir.mkdir()
    inc_file = inc_dir / "defs.inc"
    inc_file.write_text("ValConst EQU 3\n", encoding="utf-8")

    asm_path = tmp_path / "prog.asm"
    asm_path.write_text(
        '.include "defs.inc"\n'
        "entry: LDI valconst + FLAG\n"
        "HLT\n"
        ".dw 0x1234\n",
        encoding="utf-8",
    )

    parser = build_parser()
    parsed = parser.parse_args(
        [
            str(mcu_path),
            str(asm_path),
            "-I",
            str(inc_dir),
            "-D",
            "FLAG=2",
            "--endian",
            "little",
            "--case-insensitive",
        ]
    )
    assert parsed.include_dir == [str(inc_dir)]
    assert parsed.D == ["FLAG=2"]
    assert parsed.endian == "little"
    assert parsed.case_insensitive is True

    captured: list[DebugSession] = []

    class _FakeServer:
        server_port = 8123

        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            pass

    def fake_create_server(sess, *, host="127.0.0.1", port=8000):
        captured.append(sess)
        return _FakeServer()

    monkeypatch.setattr("rpkbin.app.isasim_gui.cli.create_server", fake_create_server)
    rc = gui_cli_main(
        [
            str(mcu_path),
            str(asm_path),
            "-I",
            str(inc_dir),
            "-D",
            "FLAG=2",
            "--endian",
            "little",
            "--case-insensitive",
        ]
    )
    assert rc == 0
    sess = captured[0]
    st = sess.continue_run()
    assert st["status"]["stop_reason"] == "halted"
    r0 = next(r for r in st["registers"] if r["name"] == "r0")
    assert r0["value"] == 5  # valconst (3) + FLAG (2)
    # Little-endian .dw 0x1234 at cells 2 and 3
    assert sess.sim.read("prog[2]") == 0x34
    assert sess.sim.read("prog[3]") == 0x12

    # Modify included file and reload(): assembly flags must be preserved
    inc_file.write_text("ValConst EQU 4\n", encoding="utf-8")
    sess.reload()
    st_after = sess.continue_run()
    assert st_after["status"]["stop_reason"] == "halted"
    r0_after = next(r for r in st_after["registers"] if r["name"] == "r0")
    assert r0_after["value"] == 6  # valconst (4) + FLAG (2)

    # Save a bundle and verify assembly-only options are rejected for .isa.json
    bundle_path = tmp_path / "prog.isa.json"
    sess._program.image.save(bundle_path)

    for bad_flag in (
        ["-I", str(inc_dir)],
        ["-D", "FLAG=1"],
        ["--endian", "big"],
        ["--case-insensitive"],
    ):
        with pytest.raises(SystemExit) as exc:
            gui_cli_main([str(mcu_path), str(bundle_path), *bad_flag])
        assert exc.value.code == 2

    # DebugSession direct API also rejects assembly-only options on .isa.json
    for kwargs in (
        {"include_paths": [inc_dir]},
        {"defines": {"FLAG": 1}},
        {"endian": "little"},
        {"case_sensitive_names": False},
    ):
        with pytest.raises(isa.UsageError):
            DebugSession(mcu_path, bundle_path, **kwargs)

    # Default/empty assembly options are accepted for .isa.json
    bundle_sess = DebugSession(
        mcu_path,
        bundle_path,
        include_paths=(),
        defines={},
        endian=None,
        case_sensitive_names=True,
    )
    assert bundle_sess.continue_run()["status"]["stop_reason"] == "halted"
