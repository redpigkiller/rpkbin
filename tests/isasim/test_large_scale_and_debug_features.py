"""Tests for COW snapshots, fast initialized_ranges, Device.peek, device_ranges, and thread_selector."""

from __future__ import annotations

import time

import pytest

from rpkbin.isasim import (
    MCU,
    MCUDefinitionError,
    MCUDescription,
    Simulator,
    Snapshot,
    StateAccessError,
    assemble,
)
from rpkbin.isasim.stimulus import Device

from .toys.toy_a import make_mcu as make_toy_a


def _large_mcu(size: int = 65536, *, reset_state: str = "uninitialized") -> MCU:
    mcu = MCU("large_test")
    mcu.space(
        "prog",
        cell_bits=16,
        size=1024,
        access="ro",
        reset_state="initialized",
        init=0,
        is_program=True,
    )
    mcu.space(
        "data",
        cell_bits=8,
        size=size,
        access="rw",
        reset_state=reset_state,
        init=0,
    )
    mcu.reg("pc", bits=16, reset=0, is_pc=True)
    mcu.reg("r0", bits=16, reset=0)
    mcu.reg("r1", bits=16, reset=0)
    mcu.on_undefined_opcode("stop")
    mcu.on_out_of_range("stop")
    mcu.on_write_to_readonly("stop")
    mcu.on_uninitialized_read("allow")

    @mcu.instr("0001 0000 0000 0000", syntax="INC_MEM", cycles=1)
    def inc_mem(st):
        addr = st.reg["r0"]
        st.mem["data"][addr] = (st.mem["data"][addr] + 1) & 0xFF
        st.reg["r0"] = addr + 1

    @mcu.instr("0010 0000 0000 0000", syntax="FAULT_AFTER_WRITE", cycles=1)
    def fault_after_write(st):
        st.mem["data"][600] = 0x5A
        st.fault("boom", "rollback test")

    @mcu.instr("1111 1111 1111 1111", syntax="HLT", cycles=1)
    def hlt(st):
        st.halt("done")

    return mcu


def test_cow_snapshot_page_sharing_and_dirty_tracking(tmp_path):
    mcu = _large_mcu(size=2048)
    sim = Simulator(mcu)
    # Page 0: [0..255], Page 1: [256..511], Page 2: [512..767], ...
    sim.load_cells("prog", {0: 0x1000, 1: 0x1000, 2: 0xFFFF})
    sim.poke("data[10]", 11)
    snap1 = sim.snapshot()

    # Step 1 modifies data[0] (page 0); pages 1..7 are untouched.
    assert sim.step().instructions == 1
    snap2 = sim.snapshot()

    assert snap1._cow is not None
    assert snap2._cow is not None
    assert snap1._cow["mem_pages"]["data"][0] is not snap2._cow["mem_pages"]["data"][0]
    for page_idx in range(1, len(snap1._cow["mem_pages"]["data"])):
        assert (
            snap1._cow["mem_pages"]["data"][page_idx]
            is snap2._cow["mem_pages"]["data"][page_idx]
        )
        assert (
            snap1._cow["init_pages"]["data"][page_idx]
            is snap2._cow["init_pages"]["data"][page_idx]
        )

    # Poke on page 3 only updates page 3.
    sim.poke("data[800]", 0x77)
    snap3 = sim.snapshot()
    assert snap3._cow["mem_pages"]["data"][3] is not snap2._cow["mem_pages"]["data"][3]
    assert snap3._cow["mem_pages"]["data"][1] is snap2._cow["mem_pages"]["data"][1]
    assert snap3._cow["mem_pages"]["data"][2] is snap2._cow["mem_pages"]["data"][2]

    # load_cells on page 4 marks page 4 dirty.
    sim.load_cells("data", {1030: 0x33})
    snap4 = sim.snapshot()
    assert snap4._cow["mem_pages"]["data"][4] is not snap3._cow["mem_pages"]["data"][4]
    assert snap4._cow["mem_pages"]["data"][2] is snap3._cow["mem_pages"]["data"][2]

    # load_bin on page 5 marks page 5 dirty.
    bin_path = tmp_path / "patch.bin"
    bin_path.write_bytes(bytes([0x44, 0x55]))
    sim.load_bin(bin_path, base=1290, space="data")
    snap5 = sim.snapshot()
    assert snap5._cow["mem_pages"]["data"][5] is not snap4._cow["mem_pages"]["data"][5]
    assert sim.read("data[1290]") == 0x44
    assert sim.read("data[1291]") == 0x55

    # Restore back to snap2, then verify state and continued execution.
    sim.restore(snap2)
    assert sim.read("data[0]") == 1
    assert sim.read("data[10]") == 11
    assert sim.read("data[800]") == 0
    assert sim.read("data[1030]") == 0
    assert sim.read("data[1290]") == 0
    assert sim.initialized_ranges("data") == ((0, 1), (10, 11))

    # Continue stepping from snap2 to halt.
    res = sim.run(max_steps=10)
    assert res.stop_reason == "halted"
    assert sim.read("data[1]") == 1

    # Reset invalidates COW pages, and restoring snap1 works from invalidated state.
    sim.reset()
    assert sim._cow_mem_pages is None
    sim.restore(snap1)
    assert sim.read("data[0]") == 0
    assert sim.read("data[10]") == 11
    assert sim.initialized_ranges("data") == ((10, 11),)


def test_cow_snapshot_rollback_and_load_assembly_invalidation():
    mcu = _large_mcu(size=1024)
    # Assemble using pattern directly via load_cells for fault_after_write
    sim = Simulator(mcu)
    sim.load_cells("prog", {0: 0x2000, 1: 0xFFFF})
    snap_before = sim.snapshot()

    # Step hits fault after writing data[600] (page 2), triggering _rollback().
    res = sim.step()
    assert res.stop_reason == "fault"
    assert sim.read("data[600]") == 0
    assert sim.initialized_ranges("data") == ()
    # Dirty page tracking from _rollback keeps subsequent snapshots consistent.
    snap_after_rollback = sim.snapshot()
    assert snap_after_rollback._cow["mem_pages"]["data"][2] == snap_before._cow["mem_pages"]["data"][2]
    assert snap_after_rollback._cow["init_pages"]["data"][2] == snap_before._cow["init_pages"]["data"][2]

    # load_assembly invalidates COW cache for the program space.
    mcu2 = MCU("asm_cow")
    mcu2.space("prog", cell_bits=8, size=512, access="ro", reset_state="uninitialized", init=0, is_program=True)
    mcu2.space("data", cell_bits=8, size=512, access="rw", reset_state="initialized", init=0)
    mcu2.reg("pc", bits=16, reset=0, is_pc=True)
    mcu2.on_undefined_opcode("stop")
    mcu2.on_out_of_range("stop")
    mcu2.on_write_to_readonly("stop")
    mcu2.on_uninitialized_read("stop")

    @mcu2.instr("0000 0000", syntax="NOP", cycles=1)
    def nop(st):
        pass

    @mcu2.instr("1111 1111", syntax="END", cycles=1)
    def end(st):
        st.halt("end")

    sim2 = Simulator(mcu2)
    sim2.load_assembly(assemble(mcu2, "NOP\nEND"))
    s_a = sim2.snapshot()
    sim2.load_assembly(assemble(mcu2, "END\nNOP"))
    s_b = sim2.snapshot()
    assert s_a._cow["mem_pages"]["prog"][0] != s_b._cow["mem_pages"]["prog"][0]
    sim2.restore(s_a)
    assert sim2.read("prog[0]") == 0
    assert sim2.read("prog[1]") == 0xFF


def test_cow_snapshot_save_load_flat_compat_and_repr(tmp_path):
    mcu = _large_mcu(size=600)
    sim = Simulator(mcu)
    sim.load_cells("prog", {0: 0x1000, 1: 0xFFFF})
    sim.poke("data[300]", 0xAB)
    sim.step()
    snap = sim.snapshot()
    assert "Snapshot(mcu='large_test', cycle=1, steps=1)" == repr(snap)
    assert snap._raw_data is None

    # Save & load roundtrip via flat Snapshot._data
    path = tmp_path / "cow_roundtrip.json"
    snap.save(path)
    loaded = Snapshot.load(path)
    assert loaded._cow is None
    assert loaded._raw_data is not None
    assert repr(loaded) == repr(snap)

    # Restore loaded flat snapshot onto a fresh simulator with active COW cache
    sim2 = Simulator(mcu)
    sim2.load_cells("prog", {0: 0x1000, 1: 0xFFFF})
    _ = sim2.snapshot()  # populate _cow_mem_pages
    sim2.restore(loaded)
    assert sim2._cow_mem_pages is None
    assert sim2.read("data[0]") == 1
    assert sim2.read("data[300]") == 0xAB
    assert sim2.cycle == 1
    assert sim2.steps_total == 1

    # Direct Snapshot(data) compatibility
    flat_snap = Snapshot(snap._data)
    sim2.poke("data[300]", 0x12)
    sim2.restore(flat_snap)
    assert sim2.read("data[300]") == 0xAB


def test_cow_snapshot_large_scale_performance():
    mcu = _large_mcu(size=65536, reset_state="initialized")
    sim = Simulator(mcu)
    sim.load_cells("prog", {i: 0x1000 for i in range(200)} | {200: 0xFFFF})

    start = time.perf_counter()
    snaps = []
    for _ in range(200):
        sim.step()
        snaps.append(sim.snapshot())
    elapsed = time.perf_counter() - start
    # With COW page sharing, 200 snapshots over 64K memory should complete well under 2s.
    assert elapsed < 5.0
    assert snaps[0]._cow["mem_pages"]["data"][100] is snaps[-1]._cow["mem_pages"]["data"][100]
    sim.restore(snaps[50])
    assert sim.steps_total == 51
    assert sim.read("data[50]") == 1
    assert sim.read("data[51]") == 0


def _slow_initialized_ranges(sim: Simulator, space: str) -> tuple[tuple[int, int], ...]:
    initialized = sim._initialized[space]
    device_ranges = sim.device_ranges(space)
    end = len(initialized)
    ranges = []
    scan_from = 0
    for scan_to, next_start in (*device_ranges, (end, end)):
        start = None
        for addr in range(scan_from, scan_to):
            if initialized[addr]:
                if start is None:
                    start = addr
            elif start is not None:
                ranges.append((start, addr))
                start = None
        if start is not None:
            ranges.append((start, scan_to))
        scan_from = next_start
    return tuple(ranges)


def test_initialized_ranges_fast_path_parity():
    # Empty
    sim_empty = Simulator(_large_mcu(size=512, reset_state="uninitialized"))
    assert sim_empty.initialized_ranges("data") == ()

    # Full
    sim_full = Simulator(_large_mcu(size=512, reset_state="initialized"))
    assert sim_full.initialized_ranges("data") == ((0, 512),)

    # Sparse + device splits (including device at start, adjacent devices, device at end)
    sim = Simulator(_large_mcu(size=1024, reset_state="uninitialized"))
    cells = {
        0: 1,
        1: 1,
        5: 1,
        10: 1,
        11: 1,
        12: 1,
        13: 1,
        50: 1,
        500: 1,
        501: 1,
        1022: 1,
        1023: 1,
    }
    sim.load_cells("data", cells)
    sim.attach(Device(), space="data", lo=11, hi=13)
    sim.attach(Device(), space="data", lo=500, hi=501)
    sim.attach(Device(), space="data", lo=1023, hi=1024)
    assert sim.initialized_ranges("data") == _slow_initialized_ranges(sim, "data")
    assert sim.initialized_ranges("data") == (
        (0, 2),
        (5, 6),
        (10, 11),
        (13, 14),
        (50, 51),
        (501, 502),
        (1022, 1023),
    )

    # Large space sparse parity
    sim_large = Simulator(_large_mcu(size=65536, reset_state="uninitialized"))
    sim_large.load_cells("data", {0: 1, 255: 2, 256: 3, 4096: 4, 65535: 5})
    sim_large.attach(Device(), space="data", lo=256, hi=300)
    assert sim_large.initialized_ranges("data") == _slow_initialized_ranges(
        sim_large, "data"
    )


def test_device_peek_and_device_ranges():
    class PeekDevice(Device):
        def __init__(self, initial: int = 0x2A):
            self.value = initial
            self.read_calls = 0
            self.peek_calls = 0

        def read(self, addr: int, now: int) -> int:
            self.read_calls += 1
            self.value += 1
            return self.value

        def peek(self, addr: int, now: int) -> int | None:
            self.peek_calls += 1
            return self.value

        def write(self, addr: int, value: int, now: int) -> None:
            self.value = value

        def get_state(self):
            return {"value": self.value}

        def set_state(self, state):
            self.value = state["value"]

    class NonePeekDevice(Device):
        def read(self, addr: int, now: int) -> int:
            return 1

        def peek(self, addr: int, now: int) -> int | None:
            return None

        def write(self, addr: int, value: int, now: int) -> None:
            pass

    class NotImplPeekDevice(Device):
        def read(self, addr: int, now: int) -> int:
            return 1

        def peek(self, addr: int, now: int) -> int | None:
            raise NotImplementedError

        def write(self, addr: int, value: int, now: int) -> None:
            pass

    class BadPeekDevice(Device):
        def read(self, addr: int, now: int) -> int:
            return 1

        def peek(self, addr: int, now: int) -> int | None:
            return "not_an_int"  # type: ignore[return-value]

        def write(self, addr: int, value: int, now: int) -> None:
            pass

    class BoolPeekDevice(Device):
        def read(self, addr: int, now: int) -> int:
            return 1

        def peek(self, addr: int, now: int) -> int | None:
            return True  # type: ignore[return-value]

        def write(self, addr: int, value: int, now: int) -> None:
            pass

    class PlainPeek:
        def read(self, addr: int, now: int) -> int:
            return 9

        def peek(self, addr: int, now: int) -> int:
            return 0x1FF  # Masked to cell width (16-bit here, or 8-bit in 8-bit space)

        def write(self, addr: int, value: int, now: int) -> None:
            pass

    mcu = make_toy_a()
    mcu.space("io8", cell_bits=8, size=16, access="rw", reset_state="initialized", init=0)
    sim = Simulator(mcu)
    dev = PeekDevice(0x1234)
    sim.attach(dev, space="data", lo=10, hi=12)
    sim.attach(NonePeekDevice(), space="data", lo=20, hi=21)
    sim.attach(NotImplPeekDevice(), space="data", lo=21, hi=22)
    sim.attach(BadPeekDevice(), space="data", lo=22, hi=23)
    sim.attach(BoolPeekDevice(), space="data", lo=23, hi=24)
    sim.attach(Device(), space="data", lo=24, hi=25)
    sim.attach(PlainPeek(), space="io8", lo=2, hi=4)

    # device_ranges returns sorted half-open plain int tuples.
    assert sim.device_ranges("data") == (
        (10, 12),
        (20, 21),
        (21, 22),
        (22, 23),
        (23, 24),
        (24, 25),
    )
    assert sim.device_ranges("io8") == ((2, 4),)
    assert sim.device_ranges("prog") == ()
    with pytest.raises(StateAccessError, match="unknown space"):
        sim.device_ranges("missing")

    # Side-effect-free peek reads via sim.read, sim.state.mem, mem_alias, sim.evaluate
    sim.mem_alias("dev_cell", "data[10]", bit_order="msb_first")
    sim.mem_alias("dev_low_byte", "data[10][7:0]", bit_order="msb_first")
    assert sim.read("data[10]") == 0x1234
    assert sim.state.mem["data"][10] == 0x1234
    assert sim.read("dev_cell") == 0x1234
    assert sim.read("dev_low_byte") == 0x34
    assert sim.evaluate("m.data[10] + m.dev_low_byte") == 0x1234 + 0x34
    assert dev.read_calls == 0
    assert dev.peek_calls == 6
    assert sim.recent_events(10) == []

    # Value masked to cell_bits on 8-bit space
    assert sim.read("io8[2]") == 0xFF

    # Fallbacks & errors
    for addr in (20, 21, 24):
        with pytest.raises(StateAccessError, match="cannot peek device"):
            sim.read(f"data[{addr}]")
    for addr in (22, 23):
        with pytest.raises(StateAccessError, match="non-int"):
            sim.read(f"data[{addr}]")


def test_mcu_thread_selector_declaration_and_validation():
    def base_mcu() -> MCU:
        mcu = MCU("ts_mcu")
        mcu.space(
            "prog",
            cell_bits=8,
            size=16,
            access="ro",
            reset_state="initialized",
            init=0,
            is_program=True,
        )
        mcu.reg("pc", bits=8, reset=0, is_pc=True, fields={"lo": (3, 0)})
        mcu.reg("ctrl", bits=8, reset=0, fields={"tid": (1, 0)})
        mcu.reg("tid_reg", bits=2, reset=0)
        mcu.alias("tid_alias", "ctrl.tid")
        mcu.alias("ctrl_alias", "ctrl")
        mcu.on_undefined_opcode("stop")
        mcu.on_out_of_range("stop")
        mcu.on_write_to_readonly("stop")
        mcu.on_uninitialized_read("stop")

        @mcu.instr("1111 1111", syntax="HLT", cycles=1)
        def hlt(st):
            st.halt("done")

        return mcu

    # Default None
    m0 = base_mcu()
    desc0 = Simulator(m0).describe()
    assert isinstance(desc0, MCUDescription)
    assert desc0.thread_selector is None

    # Valid register, reg.field, alias, and alias.field
    for target in ("tid_reg", "ctrl.tid", "tid_alias", "ctrl_alias.tid", "  ctrl.tid  "):
        m = base_mcu()
        m.thread_selector(target)
        desc = Simulator(m).describe()
        assert desc.thread_selector == target.strip()

    # Empty/non-str rejected immediately
    m_bad = base_mcu()
    for bad in ("", "   ", 123, None):
        with pytest.raises(MCUDefinitionError):
            m_bad.thread_selector(bad)  # type: ignore[arg-type]

    # Invalid targets & PC rejected on validation
    for invalid in ("pc", "pc.lo", "unknown", "ctrl.missing", "tid_alias.extra", "prog[0]"):
        m = base_mcu()
        m.thread_selector(invalid)
        with pytest.raises(MCUDefinitionError, match="thread_selector"):
            Simulator(m)

    # Re-validation catches post-validation invalidation
    m_reval = base_mcu()
    m_reval.thread_selector("tid_reg")
    assert Simulator(m_reval).describe().thread_selector == "tid_reg"
    m_reval.thread_selector("pc")
    with pytest.raises(MCUDefinitionError, match="validat"):
        m_reval.describe()
    with pytest.raises(MCUDefinitionError, match="thread_selector"):
        Simulator(m_reval)
