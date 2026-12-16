"""Tests for Milestone 1 target, lowering, formcheck, diff, and bridge extensions."""

from rpkbin.isasim import MCU, Operand, Simulator, helpers
from rpkbin.mcucc import CompileConfig, compile_source
from rpkbin.mcucc.bridge import isasim_encoder, isasim_form
from rpkbin.mcucc.diff import run_differential
from rpkbin.mcucc.formcheck import check_forms
from rpkbin.mcucc.target import (
    Abi,
    Alias,
    Cls,
    Flag,
    I,
    M,
    R,
    Reg,
    RegLoc,
    SimBinding,
    SlotLoc,
    Space,
    T,
    Target,
    can_part,
)


def _mini_mcu():
    mcu = MCU("mini_m1")
    mcu.space("prog", cell_bits=8, size=1 << 12, access="ro", reset_state="initialized", init=0, is_program=True)
    mcu.space("data", cell_bits=8, size=1 << 8, access="rw", reset_state="initialized", init=0)
    mcu.reg("prg_ctr", bits=12, reset=0, is_pc=True)
    mcu.reg("stk_ptr", bits=8, reset=0x7F)
    mcu.reg("g2", bits=16, reset=0, fields={"b0": (15, 8), "b1": (7, 0)})
    mcu.reg("g6", bits=16, reset=0)
    mcu.reg("u0", bits=16, reset=0)
    mcu.reg("flg", bits=2, reset=0, fields={"z": 0, "c": 1})
    mcu.alias("b0", "g2.b0")
    mcu.alias("b1", "g2.b1")
    mcu.alias("Z", "flg.z")
    mcu.alias("C", "flg.c")
    mcu.on_undefined_opcode("stop")
    mcu.on_out_of_range("stop")
    mcu.on_write_to_readonly("stop")
    mcu.on_uninitialized_read("stop")
    regs8 = ("b0", "b1")
    regs16 = ("g2", "g6", "u0")
    op8 = Operand(names={"b0": 0, "b1": 1})
    op16 = Operand(names={"g2": 0, "g6": 1, "u0": 2})

    @mcu.instr("0000 0000", syntax="HALT_OP", cycles=1)
    def op_halt(st):
        st.halt()

    @mcu.instr("0001 00ds", syntax="CP8 {d}, {s}", cycles=1, operands={"d": Operand(names={"b0": 0, "b1": 1}), "s": op8})
    def op_cp8(st, d, s):
        st.reg[regs8[d]] = st.reg[regs8[s]]

    @mcu.instr("0010 000d iiiiiiii", syntax="LD8 {d}, #{i:#04x}", cycles=2, operands={"d": Operand(names={"b0": 0, "b1": 1})})
    def op_ld8i(st, d, i):
        st.reg[regs8[d]] = i & 0xFF

    @mcu.instr("0011 ddss", syntax="CP16 {d}, {s}", cycles=1, operands={"d": op16, "s": op16})
    def op_cp16(st, d, s):
        st.reg[regs16[d]] = st.reg[regs16[s]]

    @mcu.instr("0100 0000", syntax="CLR16 u0", cycles=1)
    def op_clr_u0(st):
        st.reg["u0"] = 0

    @mcu.instr("0100 001s", syntax="LOAD_LO u0, {s}", cycles=1, operands={"s": op8})
    def op_load_lo(st, s):
        st.reg["u0"] = (st.reg["u0"] & 0xFF00) | (st.reg[regs8[s]] & 0xFF)

    @mcu.instr("0100 01dd", syntax="TRUNC8 {d}, u0", cycles=1, operands={"d": Operand(names={"b0": 0, "b1": 1})})
    def op_trunc(st, d):
        st.reg[regs8[d]] = st.reg["u0"] & 0xFF

    @mcu.instr("0101 00dd 0000 kkkk", syntax="ASHR16 {d}, #{k:#x}", cycles=1, operands={"d": op16})
    def op_ashr16(st, d, k):
        val = st.reg[regs16[d]]
        signed = val - (1 << 16) if val & (1 << 15) else val
        res = (signed >> k) & ((1 << 16) - 1)
        st.reg[regs16[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("0110 00dd iiiiiiii iiiiiiii", syntax="AND16 {d}, #{i:#06x}", cycles=3, operands={"d": op16})
    def op_and16(st, d, i):
        res = st.reg[regs16[d]] & (i & ((1 << 16) - 1))
        st.reg[regs16[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("0110 01dd iiiiiiii iiiiiiii", syntax="XOR16 {d}, #{i:#06x}", cycles=3, operands={"d": op16})
    def op_xor16i(st, d, i):
        res = st.reg[regs16[d]] ^ (i & ((1 << 16) - 1))
        st.reg[regs16[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("0110 10dd 0000 00ss", syntax="XOR16R {d}, {s}", cycles=2, operands={"d": op16, "s": op16})
    def op_xor16r(st, d, s):
        res = st.reg[regs16[d]] ^ st.reg[regs16[s]]
        st.reg[regs16[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("0110 11dd iiiiiiii iiiiiiii", syntax="CMP16 {d}, #{i:#06x}", cycles=2, operands={"d": op16})
    def op_cmp16i(st, d, i):
        st.reg["Z"] = int(st.reg[regs16[d]] == (i & ((1 << 16) - 1)))

    @mcu.instr("0111 00dd", syntax="PUSH16 {d}", cycles=2, operands={"d": op16})
    def op_push16(st, d):
        sp = st.reg["stk_ptr"]
        val = st.reg[regs16[d]]
        st.mem["data"][(sp + 1) & 0xFF] = (val >> 8) & 0xFF
        st.mem["data"][(sp + 2) & 0xFF] = val & 0xFF
        st.reg["stk_ptr"] = (sp + 2) & 0xFF

    @mcu.instr("1000 00dd", syntax="POP16 {d}", cycles=2, operands={"d": op16})
    def op_pop16(st, d):
        sp = st.reg["stk_ptr"]
        lo = st.mem["data"][sp & 0xFF]
        hi = st.mem["data"][(sp - 1) & 0xFF]
        st.reg["stk_ptr"] = (sp - 2) & 0xFF
        st.reg[regs16[d]] = (hi << 8) | lo

    @mcu.instr("1001 0000 oooooooo", syntax="BR_REL {o:#x}", cycles=2, operands={"o": Operand(signed=True, relative="next_pc")})
    def op_jmp_rel(st, o):
        st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr("1010 0000 aaaaaaaaaaaaaaaa", syntax="J_ABS {a:#06x}", cycles=3, operands={"a": Operand(range=(0, (1 << 12) - 1))})
    def op_jmp_abs(st, a):
        st.next_pc = a

    @mcu.instr("1011 0000 oooooooo", syntax="BR_Z {o:#x}", cycles=2, operands={"o": Operand(signed=True, relative="next_pc")})
    def op_brz(st, o):
        if st.reg["Z"] == 1:
            st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr("1011 0001 oooooooo", syntax="BR_NZ {o:#x}", cycles=2, operands={"o": Operand(signed=True, relative="next_pc")})
    def op_brnz(st, o):
        if st.reg["Z"] == 0:
            st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr("1100 0000 aaaaaaaaaaaaaaaa", syntax="CALL_ABS {a:#06x}", cycles=3, operands={"a": Operand(range=(0, (1 << 12) - 1))}, kind="call")
    def op_call_abs(st, a):
        sp = st.reg["stk_ptr"]
        ret = st.next_pc
        st.mem["data"][(sp + 1) & 0xFF] = (ret >> 8) & 0xFF
        st.mem["data"][(sp + 2) & 0xFF] = ret & 0xFF
        st.reg["stk_ptr"] = (sp + 2) & 0xFF
        st.next_pc = a

    @mcu.instr("1100 0001 oooooooo", syntax="CALL_REL {o:#x}", cycles=2, operands={"o": Operand(signed=True, relative="next_pc")}, kind="call")
    def op_call_rel(st, o):
        sp = st.reg["stk_ptr"]
        ret = st.next_pc
        st.mem["data"][(sp + 1) & 0xFF] = (ret >> 8) & 0xFF
        st.mem["data"][(sp + 2) & 0xFF] = ret & 0xFF
        st.reg["stk_ptr"] = (sp + 2) & 0xFF
        st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr("1101 0000", syntax="RET_OP", cycles=2, kind="return")
    def op_ret(st):
        sp = st.reg["stk_ptr"]
        lo = st.mem["data"][sp & 0xFF]
        hi = st.mem["data"][(sp - 1) & 0xFF]
        st.reg["stk_ptr"] = (sp - 2) & 0xFF
        st.next_pc = ((hi << 8) | lo) & ((1 << 12) - 1)

    @mcu.instr("1110 000d aaaaaaaa", syntax="LDM {d}, {a:#04x}", cycles=2, operands={"d": Operand(names={"b0": 0, "b1": 1})})
    def op_ldm(st, d, a):
        st.reg[regs8[d]] = st.mem["data"][a & 0xFF]

    @mcu.instr("1111 000s aaaaaaaa", syntax="STM {a:#04x}, {s}", cycles=2, operands={"s": op8})
    def op_stm(st, a, s):
        st.mem["data"][a & 0xFF] = st.reg[regs8[s]]

    return mcu


def _mini_target():
    mcu = _mini_mcu()
    classes = {
        "c8": ("b0", "b1"),
        "c16": ("g2", "g6", "u0"),
        "cu0": ("u0",),
    }

    def f(form_id, op, width, operands, bind, asm, **kw):
        return isasim_form(mcu, form_id, op, width, operands, bind, asm, classes=classes, imm_format="hex_pad", **kw)

    forms = (
        f("cp8", "mov", 8, (R("d", "c8"), R("s", "c8")), {"dst": "d", "a": "s"}, "CP8 {d}, {s}"),
        f("ld8i", "const", 8, (R("d", "c8"), I("k", 8)), {"dst": "d", "a": "k"}, "LD8 {d}, #{k}"),
        f("cp16", "mov", 16, (R("d", "c16"), R("s", "c16")), {"dst": "d", "a": "s"}, "CP16 {d}, {s}"),
        f("zext_u0", "zext", 16, (R("d", "cu0"), R("s", "c8")), {"dst": "d", "a": "s"}, "CLR16 {d}\nLOAD_LO {d}, {s}", steps=2),
        f("trunc_u0", "trunc", 8, (R("d", "c8"), R("s", "cu0")), {"dst": "d", "a": "s"}, "TRUNC8 {d}, {s}"),
        f("ashr16", "ashr", 16, (R("d", "c16"), I("k", 4)), {"dst": "d", "a": "d", "b": "k"}, "ASHR16 {d}, #{k}", flags_write={"Z": "zero"}),
        f("and16_i", "and", 16, (R("d", "c16"), I("k", 16)), {"dst": "d", "a": "d", "b": "k"}, "AND16 {d}, #{k}", flags_write={"Z": "zero"}),
        f("xor16_i", "xor", 16, (R("d", "c16"), I("k", 16)), {"dst": "d", "a": "d", "b": "k"}, "XOR16 {d}, #{k}", flags_write={"Z": "zero"}),
        f("xor16_r", "xor", 16, (R("d", "c16"), R("s", "c16")), {"dst": "d", "a": "d", "b": "s"}, "XOR16R {d}, {s}", flags_write={"Z": "zero"}),
        f("cmp16_i", "cmp", 16, (R("d", "c16"), I("k", 16)), {"a": "d", "b": "k"}, "CMP16 {d}, #{k}", flags_write={"Z": "zero"}),
        f("ldm", "ld", 8, (R("d", "c8"), M("a", "data")), {"dst": "d", "a": "a"}, "LDM {d}, {a}"),
        f("stm", "st", 8, (M("a", "data"), R("s", "c8")), {"a": "a", "b": "s"}, "STM {a}, {s}"),
        f("push16", "push", 16, (R("s", "c16"),), {"a": "s"}, "PUSH16 {s}"),
        f("pop16", "pop", 16, (R("d", "c16"),), {"dst": "d"}, "POP16 {d}"),
        f("jrel", "jmp", 0, (T("t", rel_bits=8),), {}, "BR_REL {t}"),
        f("jabs", "jmp", 0, (T("t", abs_bits=12),), {}, "J_ABS {t}"),
        f("brz", "br", 0, (T("t", rel_bits=8),), {}, "BR_Z {t}", flags_read={"Z": 1}),
        f("brnz", "br", 0, (T("t", rel_bits=8),), {}, "BR_NZ {t}", flags_read={"Z": 0}),
        f("call_abs", "call", 0, (T("t", abs_bits=12),), {}, "CALL_ABS {t}"),
        f("call_rel", "call", 0, (T("t", rel_bits=8),), {}, "CALL_REL {t}"),
        f("ret", "ret", 0, (), {}, "RET_OP"),
    )
    target = Target(
        name="mini_m1",
        cell_bits=8,
        spaces=(Space("prog", 12, "program"), Space("data", 8, "data")),
        regs=(Reg("b0", 8), Reg("b1", 8), Reg("g6", 16), Reg("u0", 16)),
        aliases=(Alias("g2", ("b0", "b1")),),
        classes=tuple(Cls(k, v) for k, v in classes.items()),
        flags=(Flag("Z"), Flag("C")),
        forms=forms,
        abi=Abi(arg_locs={8: ("b0", "b1"), 16: ("g2", "g6")}, ret_locs={8: "b0", 16: "g6"}, callee_saved=("g6", "u0")),
        long_branch="invert_over_jump",
        comment=";",
        local_label="__L_{fn}_{n}",
        label_def="{name}:",
        imm_format="hex_pad",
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


def test_atomic_reg_can_part_and_bridge_formcheck():
    mcu, target, binding = _mini_target()
    assert can_part(target, "g2") is True
    assert can_part(target, RegLoc("g2")) is True
    assert can_part(target, "g6") is False
    assert can_part(target, RegLoc("u0")) is False
    assert can_part(target, SlotLoc("vreg", 0, 0, 2)) is True
    assert can_part(target, SlotLoc("vreg", 0, 0, 1)) is False
    failures = check_forms(target, binding, (0,))
    assert failures == []


def test_ashr_lowering_steps_imm_format_and_breakpoint_diff():
    _, target, binding = _mini_target()
    # Exercises branch, ashr lowering, zext steps=2, and hex_pad formatting
    simple = """
@fn(preserves=())
def shr_and_zext(y: u8, x: u16) -> u16:
    a: u16 = x >> 3
    b: u16 = u16(y)
    return a ^ b if a == 0 else a
"""
    config = CompileConfig({"data": (0x40, 0x5F)}, True)
    compiled = compile_source(simple, target, config)
    assert "0x00" in compiled.asm or "0x03" in compiled.asm
    assert "CLR16 u0\n    LOAD_LO u0," in compiled.asm
    report = run_differential(simple, target, binding, config, seeds=(0,), inputs_per_function=20, window=64)
    assert report.checked >= 20
    assert report.failures == ()
    assert report.unsupported == ()


def test_bridge_encoder_caches_by_operands():
    mcu, _, _ = _mini_target()
    enc = isasim_encoder(mcu, "LD8 {d}, #{k}", operands=(R("d", "c8"), I("k", 8)), imm_format="hex_pad")
    assert enc({"d": "b0", "k": 5}) == enc({"d": "b0", "k": 5})
    assert len(enc({"d": "b0", "k": 5})) == 2
