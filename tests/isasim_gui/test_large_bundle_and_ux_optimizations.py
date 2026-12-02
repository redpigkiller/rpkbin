"""Tests for Track B GUI backend optimizations (session, server, cli)."""

from __future__ import annotations

import email.message
import io
import json
from pathlib import Path
import sys
import threading

import pytest

from rpkbin import isasim as isa
from rpkbin.app.isasim_gui.cli import build_parser, main as cli_main
from rpkbin.app.isasim_gui.server import DebuggerRequestHandler
from rpkbin.app.isasim_gui.session import DebugSession

ROOT = Path(__file__).resolve().parents[2]
TOY_A = ROOT / "tests" / "isasim" / "toys" / "toy_a.py"


def _write_asm(tmp_path: Path, text: str, name: str = "prog.asm") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _invoke_handler(
    session: DebugSession,
    method: str,
    path: str,
    payload: dict[str, object] | None = None,
    *,
    host: str = "127.0.0.1:8000",
    origin: str | None = "http://127.0.0.1:8000",
    token: str | None = "test-token",
    client_ip: str = "127.0.0.1",
    server_port: int = 8000,
) -> tuple[int, dict[str, object]]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else b""

    class _DummyServer:
        token = "test-token"
        action_lock = threading.Lock()

        def __init__(self, sess: DebugSession, port: int) -> None:
            self.session = sess
            self.server_port = port

    responses: list[tuple[int, dict[str, object]]] = []
    handler = object.__new__(DebuggerRequestHandler)
    handler.server = _DummyServer(session, server_port)
    handler.client_address = (client_ip, 50000)
    handler.path = path
    headers = email.message.Message()
    headers["Host"] = host
    if origin is not None:
        headers["Origin"] = origin
    if method == "POST":
        if token is not None:
            headers["X-Isasim-Token"] = token
        headers["Content-Length"] = str(len(body))
    handler.headers = headers
    handler.rfile = io.BytesIO(body)
    handler.connection = type(
        "_DummyConn",
        (),
        {
            "gettimeout": lambda self: None,
            "settimeout": lambda self, _t: None,
        },
    )()
    handler._json = lambda data, status=200: responses.append((status, data))
    if method == "GET":
        handler.do_GET()
    else:
        handler.do_POST()
    assert len(responses) == 1
    return responses[0]


def test_item1_incremental_files_version_and_reload(tmp_path: Path):
    asm = _write_asm(tmp_path, "K EQU 7\nLDI r0, K\nLDI r1, 2\nHLT\n")
    session = DebugSession(TOY_A, asm)
    main_key = session._program.main

    # Direct Python get_state() without files_version always includes "files" and "constants"
    st_direct = session.get_state()
    assert st_direct["files_unchanged"] is False
    assert "files" in st_direct
    assert st_direct["constants"] == {"K": 7}
    assert st_direct["constants_display"]["K"]["hex"] == "0x7"
    assert st_direct["status"]["files_version"] == 1
    assert st_direct["pc_lines"] == [[main_key, 2]]
    assert st_direct["breakpoints"] == []

    # Matching files_version omits "files" and "constants" and returns files_unchanged=True
    st_cached = session.get_state(files_version=1)
    assert st_cached["files_unchanged"] is True
    assert "files" not in st_cached
    assert "constants" not in st_cached
    assert "constants_display" not in st_cached
    assert st_cached["pc_lines"] == [[main_key, 2]]

    # /api/state?files_version=1 omits "files" and "constants"
    code, body = _invoke_handler(session, "GET", "/api/state?files_version=1")
    assert code == 200
    assert body["files_unchanged"] is True
    assert "files" not in body
    assert "constants" not in body

    # /api/action step_in + breakpoint with files_version=1 updates pc_lines & breakpoints without "files"
    code, body = _invoke_handler(
        session,
        "POST",
        "/api/action",
        {"action": "breakpoint", "file": main_key, "line": 3, "condition": "r0 == 7", "files_version": 1},
    )
    assert code == 200
    assert body["files_unchanged"] is True
    assert "files" not in body
    assert "constants" not in body
    assert body["breakpoints"] == [{"file": main_key, "line": 3, "condition": "r0 == 7"}]

    code, body = _invoke_handler(
        session,
        "POST",
        "/api/action",
        {"action": "step_in", "files_version": 1},
    )
    assert code == 200
    assert body["files_unchanged"] is True
    assert "files" not in body
    assert body["pc_lines"] == [[main_key, 3]]

    # Direct step_in() without client_files_version still includes "files" and "constants"
    st_step = session.step_in()
    assert st_step["files_unchanged"] is False
    assert "files" in st_step
    assert st_step["constants"] == {"K": 7}

    # reload() bumps files_version and sends full "files" + updated "constants"
    asm.write_text("K EQU 9\nLDI r0, K\nLDI r1, 2\nHLT\n", encoding="utf-8")
    code, body = _invoke_handler(
        session,
        "POST",
        "/api/action",
        {"action": "reload", "files_version": 1},
    )
    assert code == 200
    assert body["status"]["files_version"] == 2
    assert body["files_unchanged"] is False
    assert "files" in body
    assert body["constants"] == {"K": 9}
    assert "LDI r0, K" in body["files"][main_key][1]["text"]


def test_item2_large_memory_pagination_jump_and_default_filter(tmp_path: Path):
    mcu_path = tmp_path / "big_mem_mcu.py"
    mcu_path.write_text(
        """from rpkbin.isasim import MCU

mcu = MCU("big_mem")
mcu.space("prog", cell_bits=16, size=64, access="ro", reset_state="initialized", init=0, is_program=True)
mcu.space("big", cell_bits=8, size=65536, access="rw", reset_state="initialized", init=0x5A)
mcu.space("small", cell_bits=8, size=1024, access="rw", reset_state="initialized", init=0x11)
mcu.reg("pc", bits=6, reset=0, is_pc=True)
for pol in ("on_undefined_opcode", "on_out_of_range", "on_write_to_readonly", "on_uninitialized_read"):
    getattr(mcu, pol)("stop")

@mcu.instr("1111 1111 1111 1111", syntax="HLT", cycles=1)
def hlt(st):
    st.halt("done")
""",
        encoding="utf-8",
    )
    asm = _write_asm(tmp_path, "HLT\n")
    session = DebugSession(
        mcu_path,
        asm,
        memory_space="big",
        memory_filter="",
    )

    # 64K initialized space auto-paginates to 256 cells
    st0 = session.get_state()
    mem0 = st0["memory"]
    assert mem0["filter"] == ""
    assert mem0["space_size"] == 65536
    assert mem0["truncated"] is True
    assert mem0["total_cells"] == 65536
    assert mem0["page"] == 0
    assert mem0["page_size"] == 256
    assert mem0["total_pages"] == 256
    assert mem0["window_start"] == 0
    assert mem0["window_end"] == 256
    assert len(mem0["cells"]) == 256
    assert mem0["cells"][0]["addr"] == 0
    assert mem0["cells"][-1]["addr"] == 255

    # memory_jump="0x1234" (4660 // 256 == 18, window [4608..4864))
    st_jump = session.get_state(memory_jump="0x1234")
    mem_j = st_jump["memory"]
    assert mem_j["page"] == 0x1234 // 256
    assert mem_j["window_start"] == 18 * 256
    assert mem_j["window_end"] == 19 * 256
    assert any(c["addr"] == 0x1234 for c in mem_j["cells"])

    # hide_uninit=True on 64K initialized space still paginates cleanly
    st_hide = session.get_state(hide_uninit=True, memory_page=2)
    assert st_hide["memory"]["hide_uninit"] is True
    assert st_hide["memory"]["truncated"] is True
    assert st_hide["memory"]["page"] == 2
    assert len(st_hide["memory"]["cells"]) == 256
    assert st_hide["memory"]["cells"][0]["addr"] == 512

    # HTTP /api/state mem_page and mem_jump query params
    code, body = _invoke_handler(session, "GET", "/api/state?space=big&mem_page=3")
    assert code == 200
    assert body["memory"]["page"] == 3
    assert body["memory"]["cells"][0]["addr"] == 768

    # Small space (<= 4096) is NOT paginated
    st_small = session.get_state(memory_space="small")
    assert st_small["memory"]["truncated"] is False
    assert st_small["memory"]["total_pages"] == 1
    assert st_small["memory"]["page"] == 0
    assert len(st_small["memory"]["cells"]) == 1024

    # Default memory_filter supplied at init is reported in memory["filter"]
    filtered_session = DebugSession(
        mcu_path, asm, memory_space="big", memory_filter="0x10..0x1f"
    )
    st_filt = filtered_session.get_state()
    assert st_filt["memory"]["filter"] == "0x10..0x1f"
    assert st_filt["memory"]["truncated"] is False
    assert len(st_filt["memory"]["cells"]) == 16

    # Invalid jump raises ValueError / 400
    code, err = _invoke_handler(session, "GET", "/api/state?space=big&mem_jump=0xZZ")
    assert code == 400
    assert "detail" in err


def test_item4_peekable_and_unpeekable_devices(tmp_path: Path):
    mcu_path = tmp_path / "dev_mcu.py"
    mcu_path.write_text(
        """from rpkbin.isasim import MCU

mcu = MCU("dev_test")
mcu.space("prog", cell_bits=16, size=32, access="ro", reset_state="uninitialized", init=0, is_program=True)
mcu.space("io", cell_bits=8, size=8, access="rw", reset_state="uninitialized", init=0)
mcu.reg("pc", bits=5, reset=0, is_pc=True)
mcu.reg("r0", bits=8, reset=0)
for pol in ("on_undefined_opcode", "on_out_of_range", "on_write_to_readonly", "on_uninitialized_read"):
    getattr(mcu, pol)("stop")

@mcu.instr("0001 0000 iiiiiiii", syntax="LDI {i}", cycles=1)
def ldi(st, i):
    st.reg["r0"] = i

@mcu.instr("0010 0000 aaaaaaaa", syntax="ST [{a}]", cycles=1)
def st_io(st, a):
    st.mem["io"][a] = st.reg["r0"]

@mcu.instr("1111 1111 1111 1111", syntax="HLT", cycles=1)
def hlt(st):
    st.halt("done")
""",
        encoding="utf-8",
    )
    setup_path = tmp_path / "dev_setup.py"
    setup_path.write_text(
        """from rpkbin.isasim import Device

class PeekableDev(Device):
    def __init__(self):
        self.val = 0x12
        self.read_calls = 0

    def peek(self, addr, now):
        return self.val

    def read(self, addr, now):
        self.read_calls += 1
        return self.val

    def write(self, addr, value, now):
        self.val = value

    def get_state(self):
        return {"val": self.val, "read_calls": self.read_calls}

    def set_state(self, state):
        self.val = state["val"]
        self.read_calls = state["read_calls"]


class OpaqueDev(Device):
    def read(self, addr, now):
        return 0x77

    def write(self, addr, value, now):
        pass

    def get_state(self):
        return {}

    def set_state(self, state):
        pass


def setup(sim):
    sim.attach(PeekableDev(), space="io", lo=0, hi=1)
    sim.attach(OpaqueDev(), space="io", lo=1, hi=2)
    sim.mem_alias("peek_reg", "io[0]", bit_order="msb_first")
    sim.mem_alias("opaque_reg", "io[1]", bit_order="msb_first")
    sim.mem_alias("ram_cell", "io[2]", bit_order="msb_first")
""",
        encoding="utf-8",
    )
    asm = _write_asm(tmp_path, "LDI 0x34\nST [0]\nHLT\n")
    session = DebugSession(mcu_path, asm, script_path=setup_path)

    # Peekable device is visible without calling read(); opaque stays "--"; RAM cell has no "device" key
    st0 = session.get_state(memory_space="io", hide_uninit=False)
    cells0 = st0["memory"]["cells"]
    assert cells0[0]["device"] is True
    assert cells0[0]["initialized"] is True
    assert cells0[0]["value"] == 0x12
    assert cells0[0]["hex"] == "0x12"
    assert cells0[1]["device"] is True
    assert cells0[1]["initialized"] is False
    assert cells0[1]["hex"] == "--"
    assert "device" not in cells0[2]

    ma0 = {m["name"]: m for m in st0["mem_aliases"]}
    assert ma0["peek_reg"]["device"] is True
    assert ma0["peek_reg"]["initialized"] is True
    assert ma0["peek_reg"]["value"] == 0x12
    assert ma0["opaque_reg"]["device"] is True
    assert ma0["opaque_reg"]["initialized"] is False
    assert ma0["opaque_reg"]["hex"] == "--"
    assert "device" not in ma0["ram_cell"]

    # hide_uninit=True keeps peekable device visible and excludes opaque device
    st_hide = session.get_state(memory_space="io", hide_uninit=True)
    assert [c["addr"] for c in st_hide["memory"]["cells"]] == [0]

    # Step LDI 0x34, then ST [0] -> peekable device updates to 0x34 and changed=True
    session.step_in()
    st_write = session.step_in()
    dev = session.sim._device("io", 0)
    assert dev is not None and dev.read_calls == 0
    assert st_write["memory"]["cells"][0]["value"] == 0x34
    assert st_write["memory"]["cells"][0]["changed"] is True
    ma_write = {m["name"]: m for m in st_write["mem_aliases"]}
    assert ma_write["peek_reg"]["value"] == 0x34
    assert ma_write["peek_reg"]["changed"] is True

    # step_back restores peekable device to 0x12 and marks it changed
    st_back = session.step_back()
    assert st_back["memory"]["cells"][0]["value"] == 0x12
    assert st_back["memory"]["cells"][0]["changed"] is True


def test_item5_multithreaded_step_over_and_step_out(tmp_path: Path):
    mcu_path = tmp_path / "mt_mcu.py"
    mcu_path.write_text(
        """from rpkbin.isasim import MCU

mcu = MCU("barrel2")
mcu.space("prog", cell_bits=16, size=64, access="ro", reset_state="uninitialized", init=0, is_program=True)
mcu.reg("pc", bits=6, reset=0, is_pc=True)
mcu.reg("pc0", bits=6, reset=0)
mcu.reg("pc1", bits=6, reset=0x20)
mcu.reg("lr0", bits=6, reset=0)
mcu.reg("lr1", bits=6, reset=0)
mcu.reg("r0", bits=8, reset=0)
mcu.reg("r1", bits=8, reset=0)
mcu.reg("status", bits=4, reset=0, fields={"tid": 0})
mcu.thread_selector("status.tid")
for pol in ("on_undefined_opcode", "on_out_of_range", "on_write_to_readonly", "on_uninitialized_read"):
    getattr(mcu, pol)("stop")

def _swap_thread(st):
    tid = st.reg["status.tid"]
    if tid == 0:
        st.reg["pc0"] = st.next_pc
        st.next_pc = st.reg["pc1"]
        st.reg["status.tid"] = 1
    else:
        st.reg["pc1"] = st.next_pc
        st.next_pc = st.reg["pc0"]
        st.reg["status.tid"] = 0

@mcu.instr("0001 0000 iiiiiiii", syntax="LDI0 {i}", cycles=1)
def ldi0(st, i):
    st.reg["r0"] = i
    _swap_thread(st)

@mcu.instr("0010 0000 iiiiiiii", syntax="LDI1 {i}", cycles=1)
def ldi1(st, i):
    st.reg["r1"] = i
    _swap_thread(st)

@mcu.instr("0011 0000 00aaaaaa", syntax="CALL {a}", cycles=1, kind="call")
def call(st, a):
    if st.reg["status.tid"] == 0:
        st.reg["lr0"] = st.next_pc
    else:
        st.reg["lr1"] = st.next_pc
    st.next_pc = a
    _swap_thread(st)

@mcu.instr("0100 0000 00000000", syntax="RET", cycles=1, kind="return")
def ret(st):
    st.next_pc = st.reg["lr0"] if st.reg["status.tid"] == 0 else st.reg["lr1"]
    _swap_thread(st)

@mcu.instr("1111 1111 1111 1111", syntax="HLT", cycles=1)
def hlt(st):
    st.halt("done")
""",
        encoding="utf-8",
    )
    asm = _write_asm(
        tmp_path,
        """
.org 0x00
CALL 0x10
LDI0 0x42
HLT

.org 0x10
LDI0 0x11
RET

.org 0x20
CALL 0x28
LDI1 0x99
HLT

.org 0x28
LDI1 0x88
RET
""",
    )
    session = DebugSession(mcu_path, asm)
    st0 = session.get_state()
    assert st0["status"]["thread_selector"] == "status.tid"
    assert st0["status"]["thread_id"] == 0

    # Thread 0 step_over on CALL 0x10 executes Thread 0's subroutine AND ignores Thread 1's CALL/RET
    st_over = session.step_over()
    assert st_over["status"]["thread_id"] == 0
    assert st_over["status"]["pc"] == 1  # LDI0 0x42
    r0 = next(r for r in st_over["registers"] if r["name"] == "r0")
    assert r0["value"] == 0x11

    # Reset and test step_out from inside Thread 0's subroutine
    session.reset()
    session.step_in()  # Thread 0 CALL 0x10 -> swaps to Thread 1 (pc=0x20)
    session.step_in()  # Thread 1 CALL 0x28 -> swaps to Thread 0 (pc=0x10)
    assert session.sim.read("status.tid") == 0
    assert session.sim.state.pc == 0x10
    st_out = session.step_out()
    assert st_out["status"]["thread_id"] == 0
    assert st_out["status"]["pc"] == 1

    # Explicit session/CLI thread_selector override works and rejects invalid selectors
    session_override = DebugSession(mcu_path, asm, thread_selector="status.tid")
    assert session_override.get_state()["status"]["thread_selector"] == "status.tid"
    with pytest.raises(isa.UsageError):
        DebugSession(mcu_path, asm, thread_selector="pc")
    with pytest.raises(isa.UsageError):
        DebugSession(mcu_path, asm, thread_selector="missing_reg")


def test_item6_reload_and_reset_refresh_script_helper_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.syspath_prepend(str(tmp_path))
    helper = tmp_path / "mock_device_mod.py"
    helper.write_text("VALUE = 11\n", encoding="utf-8")
    setup = tmp_path / "setup.py"
    setup.write_text(
        "import mock_device_mod\n"
        "def setup(sim):\n"
        "    sim.poke('r0', mock_device_mod.VALUE)\n",
        encoding="utf-8",
    )
    asm = _write_asm(tmp_path, "HLT\n")

    session = DebugSession(TOY_A, asm, script_path=setup)
    assert session.sim.read("r0") == 11

    # Modify helper module (same byte length & same second) -> reset() picks up new VALUE
    helper.write_text("VALUE = 22\n", encoding="utf-8")
    session.reset()
    assert session.sim.read("r0") == 22

    # Modify helper module -> reload() picks up new VALUE
    helper.write_text("VALUE = 33\n", encoding="utf-8")
    session.reload()
    assert session.sim.read("r0") == 33

    # Broken helper module on reload() reports error and restores previous module cache
    old_mod = sys.modules["mock_device_mod"]
    helper.write_text("def broken(:\n", encoding="utf-8")
    st_err = session.reload()
    assert st_err["status"]["error"]
    assert sys.modules.get("mock_device_mod") is old_mod
    assert session.sim.read("r0") == 33


def test_item7_storage_key_max_steps_and_cli_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mcu = isa.load_mcu(TOY_A)
    asm_src = "LDI r0, 1\nJMP 0\n"
    image = isa.assemble(mcu, asm_src, filename="bundle_main.asm")
    bundle_path = tmp_path / "app.isa.json"
    image.save(bundle_path)

    # Bundle defaults storage_key to main_key; explicit program_id overrides it
    s_default = DebugSession(TOY_A, bundle_path)
    assert s_default.get_state()["status"]["storage_key"] == "bundle_main.asm"
    assert s_default.get_state()["status"]["max_steps"] == 50000

    s_custom = DebugSession(TOY_A, bundle_path, program_id="proj-42", max_steps=7)
    st_custom = s_custom.get_state()
    assert st_custom["status"]["storage_key"] == "proj-42"
    assert st_custom["status"]["max_steps"] == 7

    # continue_run uses session.max_steps by default, and /api/continue payload overrides it
    st_cont = s_custom.continue_run()
    assert st_cont["status"]["steps"] == 7
    assert st_cont["status"]["stop_reason"] == "max_steps"

    s_custom.reset()
    code, body = _invoke_handler(
        s_custom, "POST", "/api/continue", {"max_steps": 3}
    )
    assert code == 200
    assert body["status"]["steps"] == 3

    # CLI flags parse and forward to DebugSession
    parser = build_parser()
    args = parser.parse_args(
        [
            str(TOY_A),
            str(bundle_path),
            "--max-steps",
            "123",
            "--program-id",
            "cli-proj",
            "--memory-filter",
            "0x00..0x0f",
        ]
    )
    assert args.max_steps == 123
    assert args.program_id == "cli-proj"
    assert args.memory_filter == "0x00..0x0f"

    captured_sessions: list[DebugSession] = []

    class _StopServer:
        server_port = 8000

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    def fake_create_server(sess, *, host="127.0.0.1", port=8000):
        captured_sessions.append(sess)
        return _StopServer()

    monkeypatch.setattr("rpkbin.app.isasim_gui.cli.create_server", fake_create_server)
    rc = cli_main(
        [
            str(TOY_A),
            str(bundle_path),
            "--max-steps",
            "123",
            "--program-id",
            "cli-proj",
            "--memory-filter",
            "0x00..0x0f",
        ]
    )
    assert rc == 0
    assert len(captured_sessions) == 1
    cli_st = captured_sessions[0].get_state()
    assert cli_st["status"]["max_steps"] == 123
    assert cli_st["status"]["storage_key"] == "cli-proj"
    assert cli_st["memory"]["filter"] == "0x00..0x0f"

    with pytest.raises(SystemExit) as exc:
        cli_main([str(TOY_A), str(bundle_path), "--max-steps", "0"])
    assert exc.value.code == 2


def test_item8_ssh_forwarded_loopback_host_and_origin_validation(tmp_path: Path):
    asm = _write_asm(tmp_path, "HLT\n")
    session = DebugSession(TOY_A, asm)

    # Local server runs on port 8000, SSH tunnel forwards remote port 18000 -> 127.0.0.1:8000
    assert (
        _invoke_handler(
            session,
            "GET",
            "/api/state",
            host="127.0.0.1:18000",
            origin="http://127.0.0.1:18000",
            server_port=8000,
        )[0]
        == 200
    )
    assert (
        _invoke_handler(
            session,
            "POST",
            "/api/step_in",
            {},
            host="localhost:18000",
            origin="http://localhost:18000",
            server_port=8000,
        )[0]
        == 200
    )
    # Port 80 omitted in Origin
    assert (
        _invoke_handler(
            session,
            "POST",
            "/api/step_in",
            {},
            host="127.0.0.1:80",
            origin="http://127.0.0.1",
            server_port=8000,
        )[0]
        == 200
    )

    # Reject cross-port Origin mismatch
    assert (
        _invoke_handler(
            session,
            "POST",
            "/api/step_in",
            {},
            host="127.0.0.1:18000",
            origin="http://127.0.0.1:8000",
            server_port=8000,
        )[0]
        == 403
    )
    # Reject Host/Origin host-label mismatch (localhost vs 127.0.0.1)
    assert (
        _invoke_handler(
            session,
            "POST",
            "/api/step_in",
            {},
            host="localhost:8000",
            origin="http://127.0.0.1:8000",
            server_port=8000,
        )[0]
        == 403
    )
    # Reject non-loopback Host and invalid ports
    for bad_host in ("evil.example:8000", "127.0.0.1:0", "127.0.0.1:99999", "127.0.0.1:08000"):
        assert (
            _invoke_handler(
                session,
                "GET",
                "/api/state",
                host=bad_host,
                origin=f"http://{bad_host}",
                server_port=8000,
            )[0]
            == 403
        )
    # Reject missing/bad token on mutating POST
    assert (
        _invoke_handler(
            session,
            "POST",
            "/api/step_in",
            {},
            host="127.0.0.1:18000",
            origin="http://127.0.0.1:18000",
            token="wrong-token",
        )[0]
        == 403
    )
    assert (
        _invoke_handler(
            session,
            "POST",
            "/api/step_in",
            {},
            host="127.0.0.1:18000",
            origin="http://127.0.0.1:18000",
            token=None,
        )[0]
        == 403
    )


def test_device_peek_scaling_and_mem_jump_validation(tmp_path: Path):
    mcu_path = tmp_path / "large_dev_mcu.py"
    mcu_path.write_text(
        """from rpkbin.isasim import MCU

mcu = MCU("large_dev")
mcu.space("prog", cell_bits=16, size=32, access="ro", reset_state="uninitialized", init=0, is_program=True)
mcu.space("io", cell_bits=8, size=10000, access="rw", reset_state="uninitialized", init=0)
mcu.space("big", cell_bits=8, size=8192, access="rw", reset_state="initialized", init=0x11)
mcu.reg("pc", bits=5, reset=0, is_pc=True)
mcu.reg("r0", bits=8, reset=0)
for pol in ("on_undefined_opcode", "on_out_of_range", "on_write_to_readonly", "on_uninitialized_read"):
    getattr(mcu, pol)("stop")

@mcu.instr("0001 0000 iiiiiiii", syntax="LDI {i}", cycles=1)
def ldi(st, i):
    st.reg["r0"] = i

@mcu.instr("1111 1111 1111 1111", syntax="HLT", cycles=1)
def hlt(st):
    st.halt("done")
""",
        encoding="utf-8",
    )
    setup_path = tmp_path / "large_dev_setup.py"
    setup_path.write_text(
        """from rpkbin.isasim import Device

class LargeOpaque(Device):
    def read(self, addr, now):
        return 0
    def write(self, addr, value, now):
        pass
    def get_state(self):
        return {}
    def set_state(self, state):
        pass

class LargePeekable(Device):
    def __init__(self):
        self.peek_calls = 0
        self.val = 0x10

    def peek(self, addr, now):
        self.peek_calls += 1
        return self.val

    def tick(self, cycles, now):
        self.val = (self.val + cycles) & 0xFF

    def read(self, addr, now):
        return self.val

    def write(self, addr, value, now):
        self.val = value

    def get_state(self):
        return {"val": self.val, "peek_calls": self.peek_calls}

    def set_state(self, state):
        self.val = state["val"]
        self.peek_calls = state["peek_calls"]

def setup(sim):
    sim.attach(LargeOpaque(), space="io", lo=0, hi=4096)
    sim.attach(LargePeekable(), space="io", lo=4096, hi=9096)
    sim.mem_alias("io_reg", "io[4096]", bit_order="msb_first")
    sim.mem_alias("big_reg", "big[0:1]", endian="little", bit_order="msb_first")
""",
        encoding="utf-8",
    )
    asm = _write_asm(tmp_path, "LDI 1\nLDI 2\nHLT\n")
    session = DebugSession(
        mcu_path,
        asm,
        script_path=setup_path,
        memory_space="prog",
        memory_page_size=64,
    )
    dev = session.sim._device("io", 4096)
    assert dev is not None
    # Session startup only reads io[4096] once for io_reg mem_alias, never 4096/8192 cells.
    assert dev.peek_calls <= 1

    # Stepping while viewing prog space must NOT scan io[4096:8192] (only io_reg alias pre/post reads).
    dev.peek_calls = 0
    session.step_in()
    assert dev.peek_calls <= 2

    # Viewing io page with hide_uninit=True peeks only the 64 displayed cells (+ alias).
    dev.peek_calls = 0
    st_io = session.get_state(memory_space="io", hide_uninit=True, memory_page_size=64)
    assert len(st_io["memory"]["cells"]) == 64
    assert dev.peek_calls <= 65

    # Stepping again with memory_space="io": only get_state peeks the visible 64 cells (+ alias reads).
    dev.peek_calls = 0
    st_step = session.step_in()
    assert dev.peek_calls <= 66
    assert st_step["memory"]["cells"][0]["changed"] is True
    # Repeated get_state() in same epoch keeps changed=True on tick-mutated peekable device.
    st_again = session.get_state(memory_space="io", hide_uninit=True, memory_page_size=64)
    assert st_again["memory"]["cells"][0]["changed"] is True

    # Invalid mem_jump must fail BEFORE executing side-effecting actions on /api/action.
    pc_before = session.sim.state.pc
    steps_before = session.sim.steps_total
    hist_before = len(session._history)
    code, err = _invoke_handler(
        session,
        "POST",
        "/api/action",
        {"action": "step_in", "mem_jump": "0x999999"},
    )
    assert code == 400
    assert "detail" in err
    assert session.sim.state.pc == pc_before
    assert session.sim.steps_total == steps_before
    assert len(session._history) == hist_before

    # hide_uninit=False and _snapshot_mem_aliases avoid calling initialized_ranges().
    init_calls = 0
    orig_init_ranges = session.sim.initialized_ranges

    def _counting_initialized_ranges(space: str):
        nonlocal init_calls
        init_calls += 1
        return orig_init_ranges(space)

    session.sim.initialized_ranges = _counting_initialized_ranges  # type: ignore[method-assign]
    session.get_state(memory_space="big", hide_uninit=False)
    assert init_calls == 0
