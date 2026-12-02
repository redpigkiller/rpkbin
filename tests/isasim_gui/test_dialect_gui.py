"""GUI DebugSession and CLI integration tests for declarative MCU dialects."""

from __future__ import annotations

from pathlib import Path

import pytest

from rpkbin.app.isasim_gui.cli import main as gui_cli_main
from rpkbin.app.isasim_gui.session import DebugSession
from rpkbin.isasim import AssemblyError


def _write_dialect_mcu(path: Path) -> Path:
    path.write_text(
        """from rpkbin.isasim import MCU, Operand

mcu = MCU("gui_dialect")
mcu.space("prog", cell_bits=8, size=64, access="ro", reset_state="uninitialized", init=0, is_program=True)
mcu.reg("pc", bits=6, reset=0, is_pc=True)
mcu.reg("r0", bits=8, reset=0)
for pol in ("on_undefined_opcode", "on_out_of_range", "on_write_to_readonly", "on_uninitialized_read"):
    getattr(mcu, pol)("stop")

mcu.dialect(
    suffix_radix=True,
    allow_dotless_directives=True,
    comment_prefixes=(";", "//"),
    source_encodings=("utf-8-sig", "cp950"),
    endian="little",
    case_sensitive_names=False,
)

@mcu.instr(
    "0001 iiii",
    syntax=("LDI r0, {i}", "LOAD r0, {i}"),
    cycles=1,
    operands={"i": Operand(scale=2, bias=0)},
)
def ldi(st, i):
    st.reg["r0"] = i * 2

@mcu.instr("1111 0000", syntax="HLT", cycles=1)
def hlt(st):
    st.halt("done")

mcu.pseudo("CLR_AND_ADD {x}", ("LDI r0, 0", "LOAD r0, {x}"))
""",
        encoding="utf-8",
    )
    return path


def test_gui_session_honors_mcu_dialect_defaults_cp950_and_reload(tmp_path: Path):
    mcu_path = _write_dialect_mcu(tmp_path / "dialect_mcu.py")
    asm_path = tmp_path / "prog.asm"
    asm_path.write_bytes(
        (
            "// 繁體中文註解\n"
            "Val EQU 0Ah\n"
            "LDI r0, 2\n"
            "CLR_AND_ADD val\n"
            "HLT\n"
            "DW 0x1234\n"
        ).encode("cp950")
    )

    session = DebugSession(mcu_path, asm_path)
    st = session.get_state()
    assert st["constants"] == {"Val": 10}
    assert session.sim.read("prog[0]") == 0x11
    assert session.sim.read("prog[1]") == 0x10
    assert session.sim.read("prog[2]") == 0x15
    assert session.sim.read("prog[4]") == 0x34
    assert session.sim.read("prog[5]") == 0x12
    assert session.sim.disassemble(0, 4) == [
        (0, "LDI r0, 2", 1),
        (1, "LDI r0, 0", 1),
        (2, "LDI r0, 10", 1),
        (3, "HLT", 1),
    ]

    session.toggle_breakpoint("", 4)
    res = session.continue_run()
    assert res["status"]["stop_reason"] == "breakpoint"
    assert res["status"]["pc"] == 1
    st = session.step_in()
    st = session.step_in()
    r0 = next(r for r in st["registers"] if r["name"] == "r0")
    assert r0["value"] == 10

    # Modify cp950 source and reload
    asm_path.write_bytes(
        (
            "// 繁體中文註解\n"
            "Val EQU 0Ch\n"
            "CLR_AND_ADD val\n"
            "HLT\n"
            "DW 0x1234\n"
        ).encode("cp950")
    )
    reloaded = session.reload()
    assert reloaded["status"]["error"] is None
    assert reloaded["constants"] == {"Val": 12}

    # Explicit case_sensitive_names=True overrides MCU default and fails on Val vs val
    with pytest.raises(AssemblyError, match="unknown name"):
        DebugSession(mcu_path, asm_path, case_sensitive_names=True)


def test_gui_cli_case_sensitive_flag_overrides_mcu_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mcu_path = _write_dialect_mcu(tmp_path / "dialect_mcu.py")
    asm_path = tmp_path / "prog.asm"
    asm_path.write_text("Val EQU 4\nLDI r0, val\nHLT\n", encoding="utf-8")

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
    rc = gui_cli_main([str(mcu_path), str(asm_path)])
    assert rc == 0
    assert captured[0].continue_run()["status"]["stop_reason"] == "halted"

    # --case-sensitive overrides MCU default and fails assembly
    rc_cs = gui_cli_main([str(mcu_path), str(asm_path), "--case-sensitive"])
    assert rc_cs == 2
