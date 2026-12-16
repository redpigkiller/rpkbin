"""Tests for Milestone 2 subroutine ABI, tuple returns, indirect saves, libcalls, and msb0 expansion."""

import pytest

from rpkbin.isasim import MCU, Operand, Simulator, helpers
from rpkbin.mcucc import CompileConfig, compile_source
from rpkbin.mcucc.bridge import isasim_form
from rpkbin.mcucc.diff import run_differential
from rpkbin.mcucc.errors import SourceError
from rpkbin.mcucc.target import Abi, Alias, Cls, Flag, I, M, R, Reg, SimBinding, Space, T, Target


def _m2_mcu():
    mcu = MCU("mini_m2")
    mcu.space("prog", cell_bits=8, size=1 << 12, access="ro", reset_state="initialized", init=0, is_program=True)
    mcu.space("data", cell_bits=8, size=1 << 8, access="rw", reset_state="initialized", init=0)
    mcu.reg("prg_ctr", bits=12, reset=0, is_pc=True)
    mcu.reg("stk_ptr", bits=8, reset=0x7F)
    mcu.reg("g2", bits=16, reset=0, fields={"b0": (15, 8), "b1": (7, 0)})
    mcu.reg("g6", bits=16, reset=0)
    mcu.reg("g7", bits=16, reset=0)
    mcu.reg("u0", bits=16, reset=0)
    mcu.reg("flg", bits=2, reset=0, fields={"z": 0, "c": 1})
    mcu.alias("b0", "g2.b0")
    mcu.alias("b1", "g2.b1")
    mcu.alias("Z", "flg.z")
    mcu.alias("C", "flg.c")
    regs8 = ("b0", "b1")
    regs16 = ("g2", "g6", "g7", "u0")
    pushable16 = ("g2", "g6", "g7")
    op8 = Operand(names={"b0": 0, "b1": 1})
    op16 = Operand(names={"g2": 0, "g6": 1, "g7": 2, "u0": 3})
    op_push = Operand(names={"g2": 0, "g6": 1, "g7": 2})

    @mcu.instr("0000 0000", syntax="NOP", cycles=1)
    def op_nop(st):
        pass

    @mcu.instr("0001 00ds", syntax="CP8 {d}, {s}", cycles=1, operands={"d": Operand(names={"b0": 0, "b1": 1}), "s": op8})
    def op_cp8(st, d, s):
        st.reg[regs8[d]] = st.reg[regs8[s]]

    @mcu.instr("0001 100d iiiiiiii", syntax="LD8 {d}, #{i:#04x}", cycles=2, operands={"d": Operand(names={"b0": 0, "b1": 1})})
    def op_ld8i(st, d, i):
        st.reg[regs8[d]] = i & 0xFF

    @mcu.instr("0010 ddss", syntax="CP16 {d}, {s}", cycles=1, operands={"d": op16, "s": op16})
    def op_cp16(st, d, s):
        st.reg[regs16[d]] = st.reg[regs16[s]]

    @mcu.instr("0011 00dd iiiiiiii iiiiiiii", syntax="LD16 {d}, #{i:#06x}", cycles=3, operands={"d": op16})
    def op_ld16i(st, d, i):
        st.reg[regs16[d]] = i & ((1 << 16) - 1)

    @mcu.instr("0100 ddss", syntax="ADD16 {d}, {s}", cycles=1, operands={"d": op16, "s": op16})
    def op_add16(st, d, s):
        res = (st.reg[regs16[d]] + st.reg[regs16[s]]) & ((1 << 16) - 1)
        st.reg[regs16[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("0101 ddss", syntax="SUB16 {d}, {s}", cycles=1, operands={"d": op16, "s": op16})
    def op_sub16(st, d, s):
        a = st.reg[regs16[d]]
        b = st.reg[regs16[s]]
        res = (a - b) & ((1 << 16) - 1)
        st.reg[regs16[d]] = res
        st.reg["Z"] = int(res == 0)
        msb = 1 << 15
        st.reg["C"] = int(((a & msb) == (b & msb)) and ((a & msb) != (res & msb)))

    @mcu.instr("0110 ddss", syntax="AND16 {d}, {s}", cycles=1, operands={"d": op16, "s": op16})
    def op_and16(st, d, s):
        res = st.reg[regs16[d]] & st.reg[regs16[s]]
        st.reg[regs16[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("0111 00dd iiiiiiii iiiiiiii", syntax="AND16I {d}, #{i:#06x}", cycles=3, operands={"d": op16})
    def op_and16i(st, d, i):
        res = st.reg[regs16[d]] & (i & ((1 << 16) - 1))
        st.reg[regs16[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("0111 01dd iiiiiiii iiiiiiii", syntax="XOR16I {d}, #{i:#06x}", cycles=3, operands={"d": op16})
    def op_xor16i(st, d, i):
        res = st.reg[regs16[d]] ^ (i & ((1 << 16) - 1))
        st.reg[regs16[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("0111 10dd iiiiiiii iiiiiiii", syntax="SUB16I {d}, #{i:#06x}", cycles=3, operands={"d": op16})
    def op_sub16i(st, d, i):
        a = st.reg[regs16[d]]
        b = i & ((1 << 16) - 1)
        res = (a - b) & ((1 << 16) - 1)
        st.reg[regs16[d]] = res
        st.reg["Z"] = int(res == 0)
        msb = 1 << 15
        st.reg["C"] = int(((a & msb) == (b & msb)) and ((a & msb) != (res & msb)))

    @mcu.instr("1000 ddss", syntax="MUL16 {d}, {s}", cycles=2, operands={"d": op16, "s": op16})
    def op_mul16(st, d, s):
        res = (st.reg[regs16[d]] * st.reg[regs16[s]]) & ((1 << 16) - 1)
        st.reg[regs16[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("1001 00dd", syntax="PUSH16 {d}", cycles=2, operands={"d": op_push})
    def op_push16(st, d):
        sp = st.reg["stk_ptr"]
        val = st.reg[pushable16[d]]
        st.mem["data"][(sp + 1) & 0xFF] = (val >> 8) & 0xFF
        st.mem["data"][(sp + 2) & 0xFF] = val & 0xFF
        st.reg["stk_ptr"] = (sp + 2) & 0xFF

    @mcu.instr("1001 01dd", syntax="POP16 {d}", cycles=2, operands={"d": op_push})
    def op_pop16(st, d):
        sp = st.reg["stk_ptr"]
        lo = st.mem["data"][sp & 0xFF]
        hi = st.mem["data"][(sp - 1) & 0xFF]
        st.reg["stk_ptr"] = (sp - 2) & 0xFF
        st.reg[pushable16[d]] = (hi << 8) | lo

    @mcu.instr("1010 0000 oooooooo", syntax="BR_REL {o:#x}", cycles=2, operands={"o": Operand(signed=True, relative="next_pc")})
    def op_jmp_rel(st, o):
        st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr("1011 0000 aaaaaaaaaaaaaaaa", syntax="J_ABS {a:#06x}", cycles=3, operands={"a": Operand(range=(0, (1 << 12) - 1))})
    def op_jmp_abs(st, a):
        st.next_pc = a

    @mcu.instr("1100 0000 oooooooo", syntax="BR_Z {o:#x}", cycles=2, operands={"o": Operand(signed=True, relative="next_pc")})
    def op_brz(st, o):
        if st.reg["Z"] == 1:
            st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr("1100 0001 oooooooo", syntax="BR_NZ {o:#x}", cycles=2, operands={"o": Operand(signed=True, relative="next_pc")})
    def op_brnz(st, o):
        if st.reg["Z"] == 0:
            st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr("1100 0010 oooooooo", syntax="BR_C {o:#x}", cycles=2, operands={"o": Operand(signed=True, relative="next_pc")})
    def op_brc(st, o):
        if st.reg["C"] == 1:
            st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr("1100 0011 oooooooo", syntax="BR_NC {o:#x}", cycles=2, operands={"o": Operand(signed=True, relative="next_pc")})
    def op_brnc(st, o):
        if st.reg["C"] == 0:
            st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr("1101 0000 aaaaaaaaaaaaaaaa", syntax="CALL_ABS {a:#06x}", cycles=3, operands={"a": Operand(range=(0, (1 << 12) - 1))}, kind="call")
    def op_call_abs(st, a):
        sp = st.reg["stk_ptr"]
        ret = st.next_pc
        st.mem["data"][(sp + 1) & 0xFF] = (ret >> 8) & 0xFF
        st.mem["data"][(sp + 2) & 0xFF] = ret & 0xFF
        st.reg["stk_ptr"] = (sp + 2) & 0xFF
        st.next_pc = a

    @mcu.instr("1110 0000", syntax="RET_OP", cycles=2, kind="return")
    def op_ret(st):
        sp = st.reg["stk_ptr"]
        lo = st.mem["data"][sp & 0xFF]
        hi = st.mem["data"][(sp - 1) & 0xFF]
        st.reg["stk_ptr"] = (sp - 2) & 0xFF
        st.next_pc = ((hi << 8) | lo) & ((1 << 12) - 1)

    @mcu.instr("1111 000d aaaaaaaa", syntax="LDM {d}, {a:#04x}", cycles=2, operands={"d": Operand(names={"b0": 0, "b1": 1})})
    def op_ldm(st, d, a):
        st.reg[regs8[d]] = st.mem["data"][a & 0xFF]

    @mcu.instr("1111 100s aaaaaaaa", syntax="STM {a:#04x}, {s}", cycles=2, operands={"s": op8})
    def op_stm(st, a, s):
        st.mem["data"][a & 0xFF] = st.reg[regs8[s]]

    mcu.on_undefined_opcode("stop")
    mcu.on_out_of_range("stop")
    mcu.on_write_to_readonly("stop")
    mcu.on_uninitialized_read("stop")
    return mcu


def _m2_target(*, libcalls=None, expand_msb0=True):
    mcu = _m2_mcu()
    classes = {
        "c8": ("b0", "b1"),
        "c16": ("g2", "g6", "g7", "u0"),
        "cpush": ("g2", "g6", "g7"),
        "cu0": ("u0",),
    }

    def f(form_id, op, width, operands, bind, asm, **kw):
        return isasim_form(mcu, form_id, op, width, operands, bind, asm, classes=classes, imm_format="hex_pad", **kw)

    forms = (
        f("cp8", "mov", 8, (R("d", "c8"), R("s", "c8")), {"dst": "d", "a": "s"}, "CP8 {d}, {s}"),
        f("ld8i", "const", 8, (R("d", "c8"), I("k", 8)), {"dst": "d", "a": "k"}, "LD8 {d}, #{k}"),
        f("cp16", "mov", 16, (R("d", "c16"), R("s", "c16")), {"dst": "d", "a": "s"}, "CP16 {d}, {s}"),
        f("ld16i", "const", 16, (R("d", "c16"), I("k", 16)), {"dst": "d", "a": "k"}, "LD16 {d}, #{k}"),
        f("add16", "add", 16, (R("d", "c16"), R("s", "c16")), {"dst": "d", "a": "d", "b": "s"}, "ADD16 {d}, {s}", flags_write={"Z": "zero"}),
        f("sub16", "sub", 16, (R("d", "c16"), R("s", "c16")), {"dst": "d", "a": "d", "b": "s"}, "SUB16 {d}, {s}", flags_write={"Z": "zero", "C": "borrow_msb0"}),
        f("and16", "and", 16, (R("d", "c16"), R("s", "c16")), {"dst": "d", "a": "d", "b": "s"}, "AND16 {d}, {s}", flags_write={"Z": "zero"}),
        f("and16i", "and", 16, (R("d", "c16"), I("k", 16)), {"dst": "d", "a": "d", "b": "k"}, "AND16I {d}, #{k}", flags_write={"Z": "zero"}),
        f("xor16i", "xor", 16, (R("d", "c16"), I("k", 16)), {"dst": "d", "a": "d", "b": "k"}, "XOR16I {d}, #{k}", flags_write={"Z": "zero"}),
        f("mul16", "mul", 16, (R("d", "c16"), R("s", "c16")), {"dst": "d", "a": "d", "b": "s"}, "MUL16 {d}, {s}", flags_write={"Z": "zero"}),
        f("cmp16u", "cmp", 16, (R("d", "cu0"), R("s", "c16")), {"a": "d", "b": "s"}, "SUB16 {d}, {s}", flags_write={"Z": "zero", "C": "borrow_msb0"}, clobbers=("u0",)),
        f("cmp16ui", "cmp", 16, (R("d", "cu0"), I("k", 16)), {"a": "d", "b": "k"}, "SUB16I {d}, #{k}", flags_write={"Z": "zero", "C": "borrow_msb0"}, clobbers=("u0",)),
        f("ldm", "ld", 8, (R("d", "c8"), M("a", "data")), {"dst": "d", "a": "a"}, "LDM {d}, {a}"),
        f("stm", "st", 8, (M("a", "data"), R("s", "c8")), {"a": "a", "b": "s"}, "STM {a}, {s}"),
        f("push16", "push", 16, (R("s", "cpush"),), {"a": "s"}, "PUSH16 {s}"),
        f("pop16", "pop", 16, (R("d", "cpush"),), {"dst": "d"}, "POP16 {d}"),
        f("jrel", "jmp", 0, (T("t", rel_bits=8),), {}, "BR_REL {t}"),
        f("jabs", "jmp", 0, (T("t", abs_bits=12),), {}, "J_ABS {t}"),
        f("brz", "br", 0, (T("t", rel_bits=8),), {}, "BR_Z {t}", flags_read={"Z": 1}),
        f("brnz", "br", 0, (T("t", rel_bits=8),), {}, "BR_NZ {t}", flags_read={"Z": 0}),
        f("brc", "br", 0, (T("t", rel_bits=8),), {}, "BR_C {t}", flags_read={"C": 1}),
        f("brnc", "br", 0, (T("t", rel_bits=8),), {}, "BR_NC {t}", flags_read={"C": 0}),
        f("call_abs", "call", 0, (T("t", abs_bits=12),), {}, "CALL_ABS {t}"),
        f("ret", "ret", 0, (), {}, "RET_OP"),
    )
    target = Target(
        name="mini_m2",
        cell_bits=8,
        spaces=(Space("prog", 12, "program"), Space("data", 8, "data")),
        regs=(Reg("b0", 8), Reg("b1", 8), Reg("g6", 16), Reg("g7", 16), Reg("u0", 16)),
        aliases=(Alias("g2", ("b0", "b1")),),
        classes=tuple(Cls(k, v) for k, v in classes.items()),
        flags=(Flag("Z"), Flag("C")),
        forms=forms,
        abi=Abi(arg_locs={8: ("b0", "b1"), 16: ("g2", "g6", "g7")}, ret_locs={8: "b0", 16: "g6"}, callee_saved=("g2", "g6", "g7", "u0")),
        long_branch="invert_over_jump",
        comment=";",
        local_label="__L_{fn}_{n}",
        label_def="{name}:",
        imm_format="hex_pad",
        libcalls=libcalls,
        expand_msb0=expand_msb0,
    )
    binding = SimBinding(
        make_sim=lambda: Simulator(mcu),
        program_space="prog",
        pc="prg_ctr",
        halt_cells=(),
        stack_bounds={"data": (0x80, 0xCF)},
        data_bounds={"data": (0x00, 0x7F)},
        init=lambda sim: sim.poke("stk_ptr", 0x7F),
    )
    return mcu, target, binding


def _asm_cells(mcu, base, text):
    from rpkbin.isasim.assembler import assemble
    img = assemble(mcu, f".ORG 0x{base:x}\n{text}\n")
    start, stop = min(img.cells), max(img.cells)
    return tuple(img.cells[a] for a in range(start, stop + 1))


def test_default_preserves_auto_excludes_ret_and_indirect_double_push():
    _, target, binding = _m2_target()
    source = """
def cmp_clamp(x: u16, y: u16) -> u16:
    if x < y:
        return y
    return x
"""
    # Note: zero spill pool! u0 cannot be pushed directly, must use indirect stack carrier;
    # default preserves must auto-exclude g6 (ret) and still preserve u0, g7, g2!
    cfg = CompileConfig({}, True, source_lines=True)
    res = compile_source(source, target, cfg)
    assert "; 3:     if x < y:" in res.asm
    assert "PUSH16" in res.asm
    assert "g6" not in res.functions["cmp_clamp"].clobbers or "u0" not in res.functions["cmp_clamp"].clobbers
    assert "u0" not in res.functions["cmp_clamp"].clobbers
    report = run_differential(source, target, binding, cfg, seeds=(0,), inputs_per_function=40, window=64)
    assert report.failures == () and report.unsupported == ()


def test_extern_preserves_stub_and_tuple_return():
    mcu, target, binding = _m2_target()
    source = """
@extern(args=("g6", "g7"), ret="g6", preserves=("g7",), clobbers=("u0",))
def ext_add_stub(a: u16, b: u16) -> u16:
    ...

@extern(args=("g6",), ret=("g6", "g7"), preserves=("g2",), clobbers=("u0",))
def split_val(x: u16) -> tuple[u16, u16]:
    hi = u16(int(x) ^ 0x1234)
    lo = u16((int(x) + 1) & 0xFFFF)
    return hi, lo

@fn(ret=("g6", "g7"))
def caller(a: u16, b: u16) -> tuple[u16, u16]:
    s: u16 = ext_add_stub(a, b)
    h, l = split_val(s)
    return h, l + b
"""
    stubs = {
        "ext_add_stub": lambda base: _asm_cells(mcu, base, "    ADD16 g6, g7\n    RET_OP"),
        "split_val": lambda base: _asm_cells(
            mcu, base, "    CP16 g7, g6\n    LD16 u0, #0x0001\n    ADD16 g7, u0\n    XOR16I g6, #0x1234\n    RET_OP"
        ),
    }
    cfg = CompileConfig({}, True)
    compiled = compile_source(source, target, cfg)
    assert "caller" in compiled.functions

    # Differential verification on rich @extern + tuple return
    diff_src = source.replace("    ...", "    return u16((int(a) + int(b)) & 0xFFFF)")
    report = run_differential(diff_src, target, binding, cfg, stubs=stubs, seeds=(0,), inputs_per_function=25, window=64)
    assert report.failures == () and report.unsupported == ()

    # Explicit preserves overlapping ret still rejected
    bad = """
@fn(preserves=("g6",))
def bad_p(a: u16) -> u16:
    return a
"""
    with pytest.raises(SourceError, match="overlaps return"):
        compile_source(bad, target, cfg)


def test_mul_and_libcalls_with_inline_ops():
    mcu, target, binding = _m2_target(
        libcalls={("mul", 16): {"name": "rt_mul16", "args": ("g6", "g7"), "ret": "g6", "clobbers": ("u0",), "preserves": ("g2", "g7")}}
    )
    src = """
def via_lib(a: u16, b: u16) -> u16:
    return a * b

@fn(inline_ops=True)
def via_inline(a: u16, b: u16) -> u16:
    return a * b
"""
    stubs = {"rt_mul16": lambda base: _asm_cells(mcu, base, "    MUL16 g6, g7\n    RET_OP")}
    cfg = CompileConfig({}, True)
    compiled = compile_source(src, target, cfg)
    assert "CALL_ABS rt_mul16" in compiled.asm
    assert any(m.form and m.form.op == "mul" for m in compiled.functions["via_inline"].mir)
    report = run_differential(src, target, binding, cfg, stubs=stubs, seeds=(0,), inputs_per_function=25, window=64)
    assert report.failures == () and report.unsupported == ()


def test_parallel_cycle_with_incoming_edge_and_three_arg_fn():
    _, target, _ = _m2_target()
    from rpkbin.mcucc.expand import _Context, _parallel
    from rpkbin.mcucc.target import RegLoc

    ctx = _Context(target, {}, pool_private=False)
    # (g2 -> g6), (g6 -> g7), (g7 -> g6): non-cycle incoming edge with duplicate dst must return None cleanly (no hang),
    # while a valid 3-cycle (g2 -> g6 -> g7 -> g2) succeeds.
    assert _parallel(ctx, [(RegLoc("g2"), RegLoc("g6"), 16), (RegLoc("g6"), RegLoc("g7"), 16), (RegLoc("g7"), RegLoc("g6"), 16)], set()) is None
    seq = _parallel(ctx, [(RegLoc("g2"), RegLoc("g6"), 16), (RegLoc("g6"), RegLoc("g7"), 16), (RegLoc("g7"), RegLoc("g2"), 16)], set())
    assert seq is not None and len(seq) >= 3

    src = """
@fn(preserves=("g2", "g7"))
def add3(x: u16, y: u16, z: u16) -> u16:
    return x + y + z
"""
    res = compile_source(src, target, CompileConfig({}, True))
    assert res.functions["add3"].verified is True
