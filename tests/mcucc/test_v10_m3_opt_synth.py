"""Tests for Milestone 3 optimizations, fused branches, rewrites, pool overlay, verify_assembly, and synth."""

import pytest

from rpkbin.isasim import MCU, Operand, Simulator, helpers
from rpkbin.mcucc import CompileConfig, compile_source
from rpkbin.mcucc.bridge import isasim_form
from rpkbin.mcucc.cli import _main as cli_main
from rpkbin.mcucc.diff import run_differential, verify_assembly
from rpkbin.mcucc.formcheck import check_forms
from rpkbin.mcucc.peephole import _peephole
from rpkbin.mcucc.synth import probe_flags, superopt, synth
from rpkbin.mcucc.target import Abi, Alias, Cls, Flag, I, M, R, Reg, RewriteRule, SimBinding, Space, T, Target


def _m3_mcu():
    mcu = MCU("mini_m3")
    mcu.space("prog", cell_bits=8, size=1 << 12, access="ro", reset_state="initialized", init=0, is_program=True)
    mcu.space("data", cell_bits=8, size=1 << 8, access="rw", reset_state="initialized", init=0)
    mcu.reg("prg_ctr", bits=12, reset=0, is_pc=True)
    mcu.reg("stk_ptr", bits=8, reset=0xDF)
    for name in ("g0", "g1", "g2", "g3"):
        mcu.reg(name, bits=16, reset=0, fields={"h": (15, 8), "l": (7, 0)})
        mcu.alias(f"{name}h", f"{name}.h")
        mcu.alias(f"{name}l", f"{name}.l")
    mcu.reg("flg", bits=2, reset=0, fields={"z": 0, "c": 1})
    mcu.alias("Z", "flg.z")
    mcu.alias("C", "flg.c")
    regs = ("g0", "g1", "g2", "g3")
    regs8 = tuple(f"{r}{p}" for r in regs for p in ("l", "h"))
    op_r = Operand(names={r: i for i, r in enumerate(regs)})
    op_b = Operand(names={r: i for i, r in enumerate(regs8)})

    @mcu.instr("0000 0000", syntax="NOP", cycles=1)
    def op_nop(st):
        pass

    @mcu.instr("0001 ddss", syntax="CP {d}, {s}", cycles=1, operands={"d": op_r, "s": op_r})
    def op_cp(st, d, s):
        st.reg[regs[d]] = st.reg[regs[s]]

    @mcu.instr("0010 00dd iiiiiiii iiiiiiii", syntax="LDI {d}, #{i:#06x}", cycles=3, operands={"d": op_r})
    def op_ldi(st, d, i):
        st.reg[regs[d]] = i & ((1 << 16) - 1)

    @mcu.instr("0010 01dd", syntax="CLRZ {d}", cycles=1, operands={"d": op_r})
    def op_clrz(st, d):
        st.reg[regs[d]] = 0
        st.reg["Z"] = 1

    @mcu.instr("0011 ddss", syntax="ADD {d}, {s}", cycles=1, operands={"d": op_r, "s": op_r})
    def op_add(st, d, s):
        a, b = st.reg[regs[d]], st.reg[regs[s]]
        res = (a + b) & ((1 << 16) - 1)
        st.reg[regs[d]] = res
        st.reg["Z"] = int(res == 0)
        st.reg["C"] = int(a + b >= (1 << 16))

    @mcu.instr("0100 00dd iiiiiiii iiiiiiii", syntax="ADDI {d}, #{i:#06x}", cycles=3, operands={"d": op_r})
    def op_addi(st, d, i):
        a, b = st.reg[regs[d]], i & ((1 << 16) - 1)
        res = (a + b) & ((1 << 16) - 1)
        st.reg[regs[d]] = res
        st.reg["Z"] = int(res == 0)
        st.reg["C"] = int(a + b >= (1 << 16))

    @mcu.instr("0100 01dd", syntax="INC1 {d}", cycles=1, operands={"d": op_r})
    def op_inc1(st, d):
        a = st.reg[regs[d]]
        res = (a + 1) & ((1 << 16) - 1)
        st.reg[regs[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("0101 ddss", syntax="SUB {d}, {s}", cycles=1, operands={"d": op_r, "s": op_r})
    def op_sub(st, d, s):
        a, b = st.reg[regs[d]], st.reg[regs[s]]
        res = (a - b) & ((1 << 16) - 1)
        st.reg[regs[d]] = res
        st.reg["Z"] = int(res == 0)
        st.reg["C"] = int(a < b)

    @mcu.instr("0110 ddss", syntax="AND {d}, {s}", cycles=1, operands={"d": op_r, "s": op_r})
    def op_and(st, d, s):
        res = st.reg[regs[d]] & st.reg[regs[s]]
        st.reg[regs[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("0111 00dd iiiiiiii iiiiiiii", syntax="ANDI {d}, #{i:#06x}", cycles=3, operands={"d": op_r})
    def op_andi(st, d, i):
        res = st.reg[regs[d]] & (i & ((1 << 16) - 1))
        st.reg[regs[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("0111 01dd iiiiiiii iiiiiiii", syntax="XORI {d}, #{i:#06x}", cycles=3, operands={"d": op_r})
    def op_xori(st, d, i):
        res = st.reg[regs[d]] ^ (i & ((1 << 16) - 1))
        st.reg[regs[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("0111 10dd ssss0000", syntax="XOR {d}, {s}", cycles=1, operands={"d": op_r, "s": op_r})
    def op_xor(st, d, s):
        res = st.reg[regs[d]] ^ st.reg[regs[s]]
        st.reg[regs[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("1000 0ddd aaaaaaaa", syntax="LD8 {d}, @{a:#04x}", cycles=2, operands={"d": op_b})
    def op_ld8(st, d, a):
        st.reg[regs8[d]] = st.mem["data"][a & 0xFF]

    @mcu.instr("1000 1sss aaaaaaaa", syntax="ST8 @{a:#04x}, {s}", cycles=2, operands={"s": op_b})
    def op_st8(st, s, a):
        st.mem["data"][a & 0xFF] = st.reg[regs8[s]] & 0xFF

    @mcu.instr("0000 1ddd sss00000", syntax="CP8 {d}, {s}", cycles=1, operands={"d": op_b, "s": op_b})
    def op_cp8(st, d, s):
        st.reg[regs8[d]] = st.reg[regs8[s]]

    @mcu.instr("1001 00dd ss000000", syntax="CMP {d}, {s}", cycles=1, operands={"d": op_r, "s": op_r})
    def op_cmp(st, d, s):
        a, b = st.reg[regs[d]], st.reg[regs[s]]
        st.reg["Z"] = int(a == b)
        st.reg["C"] = int(a < b)

    op_rel = Operand(signed=True, relative="next_pc")
    op_bit = Operand(range=(0, 15))
    op_abs = Operand(range=(0, (1 << 12) - 1))

    @mcu.instr(
        "1010 00dd iiiiiiii oooooooo",
        syntax="BNEI {d}, #{i:#04x}, {o:#06x}",
        cycles=2,
        operands={"d": op_r, "o": op_rel},
    )
    def op_bnei(st, d, i, o):
        if st.reg[regs[d]] != (i & 0xFF):
            st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr(
        "1010 01dd 0000bbbb oooooooo",
        syntax="BIT1 {d}, {b}, {o:#06x}",
        cycles=2,
        operands={"d": op_r, "b": op_bit, "o": op_rel},
    )
    def op_bit1(st, d, b, o):
        if (st.reg[regs[d]] >> b) & 1:
            st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr(
        "1010 10dd 0000bbbb oooooooo",
        syntax="BIT0 {d}, {b}, {o:#06x}",
        cycles=2,
        operands={"d": op_r, "b": op_bit, "o": op_rel},
    )
    def op_bit0(st, d, b, o):
        if not ((st.reg[regs[d]] >> b) & 1):
            st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr("1011 0000 oooooooo", syntax="JREL {o:#06x}", cycles=1, operands={"o": op_rel})
    def op_jrel(st, o):
        st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr("1011 0001 aaaaaaaaaaaaaaaa", syntax="JABS {a:#06x}", cycles=2, operands={"a": op_abs})
    def op_jabs(st, a):
        st.next_pc = a & ((1 << 12) - 1)

    @mcu.instr("1011 0010 oooooooo", syntax="BZR {o:#06x}", cycles=1, operands={"o": op_rel})
    def op_bzr(st, o):
        if st.reg["Z"] == 1:
            st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr("1011 0011 oooooooo", syntax="BNZR {o:#06x}", cycles=1, operands={"o": op_rel})
    def op_bnzr(st, o):
        if st.reg["Z"] == 0:
            st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr("1011 0100 oooooooo", syntax="BCR {o:#06x}", cycles=1, operands={"o": op_rel})
    def op_bcr(st, o):
        if st.reg["C"] == 1:
            st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr("1011 0101 oooooooo", syntax="BNCR {o:#06x}", cycles=1, operands={"o": op_rel})
    def op_bncr(st, o):
        if st.reg["C"] == 0:
            st.next_pc = (st.next_pc + helpers.to_signed(o, 8)) & ((1 << 12) - 1)

    @mcu.instr("1100 00dd", syntax="PSH {d}", cycles=2, operands={"d": op_r})
    def op_psh(st, d):
        sp_val = st.reg["stk_ptr"]
        v = st.reg[regs[d]]
        st.mem["data"][(sp_val + 1) & 0xFF] = (v >> 8) & 0xFF
        st.mem["data"][(sp_val + 2) & 0xFF] = v & 0xFF
        st.reg["stk_ptr"] = (sp_val + 2) & 0xFF

    @mcu.instr("1100 01dd", syntax="PP {d}", cycles=2, operands={"d": op_r})
    def op_pp(st, d):
        sp_val = st.reg["stk_ptr"]
        lo = st.mem["data"][sp_val & 0xFF]
        hi = st.mem["data"][(sp_val - 1) & 0xFF]
        st.reg["stk_ptr"] = (sp_val - 2) & 0xFF
        st.reg[regs[d]] = (hi << 8) | lo

    @mcu.instr("1101 0000 aaaaaaaaaaaaaaaa", syntax="CALL {a:#06x}", cycles=3, operands={"a": op_abs}, kind="call")
    def op_call(st, a):
        sp_val = st.reg["stk_ptr"]
        ret = st.next_pc
        st.mem["data"][(sp_val + 1) & 0xFF] = (ret >> 8) & 0xFF
        st.mem["data"][(sp_val + 2) & 0xFF] = ret & 0xFF
        st.reg["stk_ptr"] = (sp_val + 2) & 0xFF
        st.next_pc = a

    @mcu.instr("1101 0001", syntax="RET", cycles=2, kind="return")
    def op_ret(st):
        sp_val = st.reg["stk_ptr"]
        lo = st.mem["data"][sp_val & 0xFF]
        hi = st.mem["data"][(sp_val - 1) & 0xFF]
        st.reg["stk_ptr"] = (sp_val - 2) & 0xFF
        st.next_pc = ((hi << 8) | lo) & ((1 << 12) - 1)

    mcu.on_undefined_opcode("stop")
    mcu.on_out_of_range("stop")
    mcu.on_write_to_readonly("stop")
    mcu.on_uninitialized_read("stop")
    return mcu


def _m3_target(*, rewrites=(), branch_rel_bits=8, auto_abi=False, arg_locs=None, ret_locs=None):
    mcu = _m3_mcu()
    bytes8 = tuple(f"{r}{p}" for r in ("g0", "g1", "g2", "g3") for p in ("l", "h"))
    classes = {"cls_g": ("g0", "g1", "g2", "g3"), "cls_b": bytes8}
    f = lambda *a, **kw: isasim_form(mcu, *a, **kw, classes=classes, imm_format="hex_pad")
    forms = (
        f("cp", "mov", 16, (R("d", "cls_g"), R("s", "cls_g")), {"dst": "d", "a": "s"}, "CP {d}, {s}"),
        f("cp8", "mov", 8, (R("d", "cls_b"), R("s", "cls_b")), {"dst": "d", "a": "s"}, "CP8 {d}, {s}"),
        f("clrz", "const", 16, (R("d", "cls_g"), I("k", 16, values=(0,))), {"dst": "d", "a": "k"}, "CLRZ {d}", flags_write={"z": "zero"}),
        f("ldi", "const", 16, (R("d", "cls_g"), I("k", 16)), {"dst": "d", "a": "k"}, "LDI {d}, #{k}"),
        f("add", "add", 16, (R("d", "cls_g"), R("s", "cls_g")), {"dst": "d", "a": "d", "b": "s"}, "ADD {d}, {s}", flags_write={"z": "zero", "c": "carry"}),
        f("inc1", "add", 16, (R("d", "cls_g"), I("k", 16, values=(1,))), {"dst": "d", "a": "d", "b": "k"}, "INC1 {d}", flags_write={"z": "zero"}),
        f("addi", "add", 16, (R("d", "cls_g"), I("k", 16)), {"dst": "d", "a": "d", "b": "k"}, "ADDI {d}, #{k}", flags_write={"z": "zero", "c": "carry"}),
        f("sub", "sub", 16, (R("d", "cls_g"), R("s", "cls_g")), {"dst": "d", "a": "d", "b": "s"}, "SUB {d}, {s}", flags_write={"z": "zero", "c": "borrow"}),
        f("and", "and", 16, (R("d", "cls_g"), R("s", "cls_g")), {"dst": "d", "a": "d", "b": "s"}, "AND {d}, {s}", flags_write={"z": "zero"}),
        f("andi", "and", 16, (R("d", "cls_g"), I("k", 16)), {"dst": "d", "a": "d", "b": "k"}, "ANDI {d}, #{k}", flags_write={"z": "zero"}),
        f("xori", "xor", 16, (R("d", "cls_g"), I("k", 16)), {"dst": "d", "a": "d", "b": "k"}, "XORI {d}, #{k}", flags_write={"z": "zero"}),
        f("xor", "xor", 16, (R("d", "cls_g"), R("s", "cls_g")), {"dst": "d", "a": "d", "b": "s"}, "XOR {d}, {s}", flags_write={"z": "zero"}),
        f("ld8", "ld", 8, (R("d", "cls_b"), M("a", "data")), {"dst": "d", "a": "a"}, "LD8 {d}, @{a}"),
        f("st8", "st", 8, (M("a", "data"), R("s", "cls_b")), {"a": "a", "b": "s"}, "ST8 @{a}, {s}"),
        f("cmp", "cmp", 16, (R("d", "cls_g"), R("s", "cls_g")), {"a": "d", "b": "s"}, "CMP {d}, {s}", flags_write={"z": "zero", "c": "borrow"}),
        f("bnei", "br_cmp", 16, (R("d", "cls_g"), I("k", 8), T("t", rel_bits=branch_rel_bits)), {"a": "d", "b": "k"}, "BNEI {d}, #{k}, {t}", cond="ne"),
        f("bit1", "br_bit", 16, (R("d", "cls_g"), I("k", 4), T("t", rel_bits=branch_rel_bits)), {"a": "d", "b": "k"}, "BIT1 {d}, {k}, {t}", cond="bit1"),
        f("bit0", "br_bit", 16, (R("d", "cls_g"), I("k", 4), T("t", rel_bits=branch_rel_bits)), {"a": "d", "b": "k"}, "BIT0 {d}, {k}, {t}", cond="bit0"),
        f("jrel", "jmp", 0, (T("t", rel_bits=8),), {}, "JREL {t}"),
        f("jabs", "jmp", 0, (T("t", abs_bits=12),), {}, "JABS {t}"),
        f("bzr", "br", 0, (T("t", rel_bits=8),), {}, "BZR {t}", flags_read={"z": 1}),
        f("bnzr", "br", 0, (T("t", rel_bits=8),), {}, "BNZR {t}", flags_read={"z": 0}),
        f("bcr", "br", 0, (T("t", rel_bits=8),), {}, "BCR {t}", flags_read={"c": 1}),
        f("bncr", "br", 0, (T("t", rel_bits=8),), {}, "BNCR {t}", flags_read={"c": 0}),
        f("psh", "push", 16, (R("s", "cls_g"),), {"a": "s"}, "PSH {s}"),
        f("pp", "pop", 16, (R("d", "cls_g"),), {"dst": "d"}, "PP {d}"),
        f("call", "call", 0, (T("t", abs_bits=12),), {}, "CALL {t}"),
        f("ret", "ret", 0, (), {}, "RET"),
    )
    abi_args = arg_locs if arg_locs is not None else {16: ("g0", "g1", "g2")}
    abi_ret = ret_locs if ret_locs is not None else {16: "g0"}
    target = Target(
        name="mini_m3",
        cell_bits=8,
        spaces=(Space("prog", 12, "program"), Space("data", 8, "data")),
        regs=tuple(Reg(n, 8) for n in bytes8),
        aliases=tuple(Alias(r, (f"{r}h", f"{r}l")) for r in ("g0", "g1", "g2", "g3")),
        classes=(Cls("cls_g", classes["cls_g"]), Cls("cls_b", classes["cls_b"])),
        flags=(Flag("z"), Flag("c")),
        forms=forms,
        abi=Abi(arg_locs=abi_args, ret_locs=abi_ret, callee_saved=("g2", "g3")),
        long_branch="invert_over_jump",
        comment=";",
        local_label="__L_{fn}_{n}",
        label_def="{name}:",
        imm_format="hex_pad",
        rewrites=rewrites,
        auto_abi=auto_abi,
    )
    binding = SimBinding(
        make_sim=lambda: Simulator(mcu),
        program_space="prog",
        pc="prg_ctr",
        halt_cells=(),
        names={"z": "Z", "c": "C"},
        init=lambda sim: sim.poke("stk_ptr", 0xDF),
        stack_bounds={"data": (0xE0, 0xFF)},
    )
    return mcu, target, binding


def test_fused_branches_check_forms_and_long_relaxation():
    _, target, binding = _m3_target()
    failures = check_forms(target, binding, (0,))
    assert not failures

    short_src = """
def fused_short(x: u16) -> u16:
    if (x & 0x0400) != 0:
        return x ^ 0x1111
    if x == 5:
        return 99
    return x
"""
    cfg = CompileConfig({"data": (0x20, 0x4F)}, True)
    short_res = compile_source(short_src, target, cfg)
    assert any(m.form and m.form.op == "br_bit" for m in short_res.functions["fused_short"].mir)
    assert any(m.form and m.form.op == "br_cmp" for m in short_res.functions["fused_short"].mir)
    assert short_res.functions["fused_short"].verified is True
    short_rep = run_differential(short_src, target, binding, cfg, seeds=(0,), inputs_per_function=20, window=128)
    assert short_rep.failures == () and short_rep.unsupported == ()

    # Tight branch range (rel_bits=4 -> -8..+7 bytes) forces relaxation of BOTH br_bit (invert+jabs) and br_cmp (trampoline).
    _, long_tgt, long_bind = _m3_target(branch_rel_bits=4)
    long_src = """
def fused_long_bit(x: u16, y: u16) -> u16:
    if (x & 0x0080) == 0:
        a: u16 = x ^ 0x1111
        a = a + y
        a = a ^ 0x2222
        return a + 1
    b: u16 = y ^ 0x3333
    b = b + x
    b = b ^ 0x4444
    return b + 2

def fused_long_cmp(x: u16, y: u16) -> u16:
    if x == 12:
        a: u16 = y ^ 0x1111
        a = a + 3
        a = a ^ 0x2222
        return a + x
    b: u16 = x ^ 0x3333
    b = b + 5
    b = b ^ 0x4444
    return b + y
"""
    long_res = compile_source(long_src, long_tgt, cfg)
    assert any(m.form and m.form.id == "jabs" for m in long_res.functions["fused_long_bit"].mir)
    assert any(m.form and m.form.op == "br_cmp" for m in long_res.functions["fused_long_cmp"].mir)
    for fn in long_res.functions.values():
        assert fn.verified is True
    long_rep = run_differential(long_src, long_tgt, long_bind, cfg, seeds=(0,), inputs_per_function=20, window=128)
    assert long_rep.failures == () and long_rep.unsupported == ()

    # Direct _relax test on br_cmp without opposite form (forces trampoline: bnei -> jrel -> jabs)
    from rpkbin.mcucc.expand import MInstr
    from rpkbin.mcucc.layout import _relax
    forms_l = {f.id: f for f in long_tgt.forms}
    mir = (
        MInstr(None, {}, _block=0, _label="tramp_fn", _target=long_tgt),
        MInstr(forms_l["bnei"], {"d": "g0", "k": 12, "t": "__L_tramp_fn_1"}, _block=0, _target=long_tgt),
        *(MInstr(forms_l["xori"], {"d": "g0", "k": 1}, _block=0, _target=long_tgt) for _ in range(4)),
        MInstr(forms_l["ret"], {}, _block=0, _target=long_tgt, _abi={"args": ("g0",), "ret": "g0", "preserves": ()}),
        MInstr(None, {}, _block=1, _label="__L_tramp_fn_1", _target=long_tgt),
        MInstr(forms_l["ldi"], {"d": "g0", "k": 99}, _block=1, _target=long_tgt),
        MInstr(forms_l["ret"], {}, _block=1, _target=long_tgt, _abi={"args": ("g0",), "ret": "g0", "preserves": ()}),
    )
    relaxed = _relax(mir, long_tgt, "tramp_fn")
    assert [m.form.id for m in relaxed if m.form][:2] == ["bnei", "jrel"]
    assert any(m.form and m.form.id == "jabs" for m in relaxed)


def test_declarative_rewrites_and_mov_back_elim():
    rules = (
        RewriteRule(
            "addi2_to_two_inc1",
            ({"form": "addi", "dst": "$d", "b": 2},),
            (("inc1", {"d": "$d", "k": 1}), ("inc1", {"d": "$d", "k": 1})),
            dead_flags=True,
        ),
    )
    _, t_opt, binding = _m3_target(rewrites=rules)
    _, t_raw, _ = _m3_target(rewrites=())
    src2 = """
def inc_two(x: u16, pick: u16) -> u16:
    if pick == 0:
        return x + 2
    return x + 1
"""
    res_raw = compile_source(src2, t_opt, CompileConfig({}, True, apply_rewrites=False))
    res_opt = compile_source(src2, t_opt, CompileConfig({}, True, apply_rewrites=True))
    assert res_opt.functions["inc_two"].bytes < res_raw.functions["inc_two"].bytes
    assert res_opt.asm.count("INC1") >= 3
    assert res_opt.functions["inc_two"].verified is True
    rep = run_differential(src2, t_opt, binding, CompileConfig({}, True, apply_rewrites=True), seeds=(0,), inputs_per_function=20, window=128)
    assert rep.failures == () and rep.unsupported == ()

    # Rule 10 (mov_back_elim): CP g1, g0; CP g0, g1; RET -> drop second CP
    forms = {f.id: f for f in t_raw.forms}
    from rpkbin.mcucc.expand import MInstr
    mir = (
        MInstr(None, {}, _block=0, _label="f", _target=t_raw),
        MInstr(forms["cp"], {"d": "g1", "s": "g0"}, _block=0, _target=t_raw),
        MInstr(forms["cp"], {"d": "g0", "s": "g1"}, _block=0, _target=t_raw),
        MInstr(forms["ret"], {}, _block=0, _target=t_raw, _abi={"args": ("g0",), "ret": ("g0", "g1"), "preserves": ()}),
    )
    cleaned = _peephole(mir, t_raw, "f")
    assert [m.form.id for m in cleaned if m.form] == ["cp", "ret"]


def test_pool_overlay_and_split_live_ranges():
    mcu, target, binding = _m3_target()
    # Force spill via live expressions across call on mini_m3 (3 ABI args).
    src_valid = """
@extern(args=("g0",), ret="g0", preserves=("g2",), clobbers=("g1", "g3"))
def bump(x: u16) -> u16:
    return u16((int(x) + 7) & 0xFFFF)

def live_across_call(a: u16, b: u16, c: u16) -> u16:
    v1: u16 = a + 3
    v2: u16 = b + 5
    v3: u16 = c + 9
    v4: u16 = a ^ b
    r: u16 = bump(v1)
    k1: u16 = r + v2 + v3 + v4
    t1: u16 = k1 + 11
    t2: u16 = k1 ^ 0x1234
    t3: u16 = r + 13
    t4: u16 = t1 + t2 + t3
    return t4 + 1
"""
    cfg_plain = CompileConfig({"data": (0x10, 0x3F)}, True, pool_overlay=False, split_live_ranges=False)
    cfg_opt = CompileConfig({"data": (0x10, 0x3F)}, True, pool_overlay=True, split_live_ranges=True)
    plain = compile_source(src_valid, target, cfg_plain)
    overlaid = compile_source(src_valid, target, cfg_opt)
    assert overlaid.functions["live_across_call"].verified in (True, "partial: call semantics are abstract; boundary moves checked")
    plain_cells = sum(n for _, _, n in plain.functions["live_across_call"].slots)
    opt_cells = sum(n for _, _, n in overlaid.functions["live_across_call"].slots)
    assert opt_cells <= plain_cells
    from rpkbin.isasim.assembler import assemble
    stubs = {"bump": lambda base: tuple(assemble(mcu, f".ORG 0x{base:x}\n    ADDI g0, #0x0007\n    RET\n").cells.values())}
    report = run_differential(src_valid, target, binding, cfg_opt, stubs=stubs, seeds=(0,), inputs_per_function=20, window=128)
    assert report.failures == () and report.unsupported == ()


def test_verify_assembly_and_synth_tools(tmp_path):
    mcu, target, binding = _m3_target()
    # 1. verify_assembly
    good_asm = """
sum2:
    ADD g0, g1
    RET
"""
    abi = {"args": ("g0", "g1"), "ret": "g0", "preserves": ("g2", "g3")}
    ok_rep = verify_assembly(
        good_asm, target, binding, mcu=mcu, fn_name="sum2", abi=abi,
        arg_widths=(16, 16), ret_width=16,
        expected_fn=lambda args, _mem: (args[0] + args[1]) & ((1 << 16) - 1),
        window=128, inputs_per_function=15,
    )
    assert ok_rep.failures == () and ok_rep.checked >= 15

    bad_asm = """
sum2:
    SUB g0, g1
    RET
"""
    bad_rep = verify_assembly(
        bad_asm, target, binding, mcu=mcu, fn_name="sum2", abi=abi,
        arg_widths=(16, 16), ret_width=16,
        expected_fn=lambda args, _mem: (args[0] + args[1]) & ((1 << 16) - 1),
        window=128, inputs_per_function=8,
    )
    assert len(bad_rep.failures) >= 1

    # 2. probe_flags, superopt, synth
    probed = probe_flags(target, binding, form_ids=("add", "sub", "ldi"))
    assert probed["add"] == {"z": "zero", "c": "carry"}
    assert probed["sub"] == {"z": "zero", "c": "borrow"}
    assert probed["ldi"] == {}

    found = superopt(
        target, binding, spec_fn=lambda x: x + 1, width=16,
        in_regs=("g0",), out_reg="g0", max_len=1,
    )
    assert found and found[0]["bytes"] == 1 and "INC1 g0" in found[0]["asm"][0]

    discovered = synth(target, binding, form_ids=("addi", "inc1", "ldi", "clrz"))
    rule_ids = {r.id for r in discovered}
    assert any("addi_k1_to_inc1" in rid for rid in rule_ids)
    assert any("ldi_k0_to_clrz" in rid for rid in rule_ids)

    # 3. CLI subcommands via temp target file
    target_path = tmp_path / "m3_tgt.py"
    target_path.write_text(
        "from test_v10_m3_opt_synth import _m3_target\n_, TARGET, SIM = _m3_target()\n",
        encoding="utf-8",
    )
    assert cli_main(["probe-flags", str(target_path), "--form", "add"]) == 0
    assert cli_main(["superopt", str(target_path), "--width", "16", "--in-regs", "g0", "--out-reg", "g0", "--expr", "g0 + 1", "--max-len", "1"]) == 0
    assert cli_main(["synth", str(target_path)]) == 0


def test_auto_abi_search_pinning_tie_breaking_and_propagation():
    import pytest
    from rpkbin.mcucc.errors import TargetError

    # Asymmetric Target where g1 has a dedicated 1-byte INC1 form and g2 does not, or use ptr/special form:
    mcu, base_target, binding = _m3_target(
        auto_abi=True,
        arg_locs={16: ("g2", "g1", "g0", "g3")},
        ret_locs={16: "g2"},
    )
    # 1. Default Target(auto_abi=False) leaves report unchanged; auto_abi=True emits abi comment & report.
    with pytest.raises(TargetError):
        Target(
            name=base_target.name, cell_bits=base_target.cell_bits, spaces=base_target.spaces,
            regs=base_target.regs, aliases=base_target.aliases, classes=base_target.classes,
            flags=base_target.flags, forms=base_target.forms, abi=base_target.abi,
            long_branch=base_target.long_branch, comment=base_target.comment,
            local_label=base_target.local_label, label_def=base_target.label_def,
            auto_abi="yes",
        )

    # Custom target where g0 is last in arg_locs (g2 > g1 > g0) AND returning in g2 ties g0 in bytes,
    # while a 1-arg callee returning a+1 with only g0-only inc would move to g0!
    m_asym = _m3_mcu()
    bytes8 = tuple(f"{r}{p}" for r in ("g0", "g1", "g2", "g3") for p in ("l", "h"))
    asym_classes = {"cls_g": ("g0", "g1", "g2", "g3"), "cls_g0": ("g0",)}
    af = lambda *a, **kw: isasim_form(m_asym, *a, **kw, classes=asym_classes, imm_format="hex_pad")
    asym_forms = (
        af("cp", "mov", 16, (R("d", "cls_g"), R("s", "cls_g")), {"dst": "d", "a": "s"}, "CP {d}, {s}"),
        af("ldi", "const", 16, (R("d", "cls_g"), I("k", 16)), {"dst": "d", "a": "k"}, "LDI {d}, #{k}"),
        af("add", "add", 16, (R("d", "cls_g"), R("s", "cls_g")), {"dst": "d", "a": "d", "b": "s"}, "ADD {d}, {s}", flags_write={"z": "zero", "c": "carry"}),
        af("inc_g0", "add", 16, (R("d", "cls_g0"), I("k", 16, values=(1,))), {"dst": "d", "a": "d", "b": "k"}, "INC1 {d}", flags_write={"z": "zero"}),
        af("addi", "add", 16, (R("d", "cls_g"), I("k", 16)), {"dst": "d", "a": "d", "b": "k"}, "ADDI {d}, #{k}", flags_write={"z": "zero", "c": "carry"}),
        af("xor", "xor", 16, (R("d", "cls_g"), R("s", "cls_g")), {"dst": "d", "a": "d", "b": "s"}, "XOR {d}, {s}", flags_write={"z": "zero"}),
        af("cmp", "cmp", 16, (R("d", "cls_g"), R("s", "cls_g")), {"a": "d", "b": "s"}, "CMP {d}, {s}", flags_write={"z": "zero", "c": "borrow"}),
        af("jrel", "jmp", 0, (T("t", rel_bits=8),), {}, "JREL {t}"),
        af("jabs", "jmp", 0, (T("t", abs_bits=12),), {}, "JABS {t}"),
        af("bzr", "br", 0, (T("t", rel_bits=8),), {}, "BZR {t}", flags_read={"z": 1}),
        af("bnzr", "br", 0, (T("t", rel_bits=8),), {}, "BNZR {t}", flags_read={"z": 0}),
        af("psh", "push", 16, (R("s", "cls_g"),), {"a": "s"}, "PSH {s}"),
        af("pp", "pop", 16, (R("d", "cls_g"),), {"dst": "d"}, "PP {d}"),
        af("call", "call", 0, (T("t", abs_bits=12),), {}, "CALL {t}"),
        af("ret", "ret", 0, (), {}, "RET"),
    )
    asym_target = Target(
        name="mini_asym",
        cell_bits=8,
        spaces=(Space("prog", 12, "program"), Space("data", 8, "data")),
        regs=tuple(Reg(n, 8) for n in bytes8),
        aliases=tuple(Alias(r, (f"{r}h", f"{r}l")) for r in ("g0", "g1", "g2", "g3")),
        classes=(Cls("cls_g", asym_classes["cls_g"]), Cls("cls_g0", asym_classes["cls_g0"])),
        flags=(Flag("z"), Flag("c")),
        forms=asym_forms,
        abi=Abi(arg_locs={16: ("g3", "g1", "g0", "g2")}, ret_locs={16: "g3"}, callee_saved=("g1", "g2")),
        long_branch="invert_over_jump",
        comment=";",
        local_label="__L_{fn}_{n}",
        label_def="{name}:",
        imm_format="hex_pad",
        auto_abi=True,
    )
    asym_bind = SimBinding(
        make_sim=lambda: Simulator(m_asym),
        program_space="prog",
        pc="prg_ctr",
        halt_cells=(),
        names={"z": "Z", "c": "C"},
        init=lambda sim: sim.poke("stk_ptr", 0xDF),
        stack_bounds={"data": (0xE0, 0xFF)},
    )
    src = """
def add_one(x: u16) -> u16:
    return x + 1

def tie_pair(a: u16, b: u16) -> u16:
    return a ^ b

@fn(auto_abi=False)
def pinned_default(a: u16, b: u16) -> u16:
    return a + b

@fn(args=("g1",), preserves=("g2",))
def pin_args_only(x: u16) -> u16:
    return x + 1

def top(a: u16, b: u16) -> u16:
    return add_one(a) + tie_pair(a, b)
"""
    cfg = CompileConfig({}, True)
    res = compile_source(src, asym_target, cfg)
    rep_json = res.report()["functions"]
    # add_one picks g0 over g3 because INC1 g0 is 1 byte (smaller than ADDI g3, #1)
    assert res.functions["add_one"].abi["args"] == ("g0",)
    assert res.functions["add_one"].abi["ret"] == "g0"
    assert "; abi: args=(g0) ret=g0 preserves=(g1, g2)" in res.asm
    assert rep_json["add_one"]["abi"] == {"args": ["g0"], "ret": "g0", "preserves": ["g1", "g2"]}
    # tie_pair breaks byte ties by arg_locs priority (g3 > g1 > g0 > g2), with g3 ret avoiding extra moves
    assert res.functions["tie_pair"].abi["args"] == ("g3", "g1")
    assert res.functions["tie_pair"].abi["ret"] == "g3"
    # pinned_default disables auto_abi and omits auto abi report/comment
    assert res.functions["pinned_default"].abi["args"] == ("g3", "g1")
    assert res.functions["pinned_default"].abi["ret"] == "g3"
    assert "abi" not in rep_json["pinned_default"]
    # pin_args_only keeps args=("g1",) and avoids preserves=("g2",) for ret, staying on non-g2 ret
    assert res.functions["pin_args_only"].abi["args"] == ("g1",)
    assert res.functions["pin_args_only"].abi["ret"] != "g2"
    # Full differential verification ensures caller 'top' tracks add_one & tie_pair's auto-chosen ABIs!
    diff_rep = run_differential(src, asym_target, asym_bind, cfg, seeds=(0,), inputs_per_function=15, window=128)
    assert diff_rep.failures == () and diff_rep.unsupported == ()


def test_empty_pool_skips_private_retry_auto_abi_pigeonhole_and_cli_flags(tmp_path, monkeypatch):
    import rpkbin.mcucc.compiler as comp_mod
    from rpkbin.mcucc.errors import AllocationError

    # 1. _compile_variant does not retry pool_private=True when spill_pool is empty.
    _, target_fixed, _ = _m3_target(auto_abi=False)
    calls = 0
    orig_compile_fn = comp_mod._compile_function

    def counting_compile(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_compile_fn(*args, **kwargs)

    monkeypatch.setattr(comp_mod, "_compile_function", counting_compile)
    heavy_src = """
def heavy(a: u16, b: u16, c: u16) -> u16:
    t1: u16 = a + 3
    t2: u16 = b + 5
    t3: u16 = c + 7
    t4: u16 = a ^ b
    t5: u16 = b ^ c
    return t1 + t2 + t3 + t4 + t5
"""
    with pytest.raises(AllocationError, match=r"\[private-pool mode\]$"):
        compile_source(heavy_src, target_fixed, CompileConfig({}, False))
    assert calls == 1

    # 2. _compile_auto_abi exits after 1 trial when live values exceed total register capacity.
    _, target_auto, _ = _m3_target(auto_abi=True, arg_locs={16: ("g0", "g1", "g2", "g3")})
    calls = 0
    with pytest.raises(AllocationError):
        compile_source(heavy_src, target_auto, CompileConfig({}, False))
    assert calls == 1

    # 3. rpkbin.mcucc CLI exposes --pool-overlay and --split-live-ranges on compile & verify.
    prog_path = tmp_path / "cli_opt.py"
    prog_path.write_text("def add_k(a: u16, b: u16) -> u16:\n    return a + b\n", encoding="utf-8")
    tgt_path = tmp_path / "cli_tgt.py"
    tgt_path.write_text("from test_v10_m3_opt_synth import _m3_target\n_, TARGET, SIM = _m3_target()\n", encoding="utf-8")
    assert cli_main([
        "compile", str(prog_path), "--target", str(tgt_path),
        "--spill-pool", "data:0x10-0x2f", "--pool-overlay", "--split-live-ranges",
    ]) == 0
    assert cli_main([
        "verify", str(prog_path), "--target", str(tgt_path),
        "--spill-pool", "data:0x10-0x2f", "--pool-overlay", "--split-live-ranges",
        "--inputs", "5", "--window", "128",
    ]) == 0
