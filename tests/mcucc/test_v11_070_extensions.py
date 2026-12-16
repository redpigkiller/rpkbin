"""Comprehensive tests for mcucc 0.7.0 generic extensions."""

from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys

import pytest

from rpkbin.isasim import MCU, Operand, Simulator, helpers
from rpkbin.mcucc import CompileConfig, compile_source
from rpkbin.mcucc.bridge import isasim_form
from rpkbin.mcucc.diff import run_differential
from rpkbin.mcucc.errors import ConfigError, SourceError, UnsupportedError
from rpkbin.mcucc.formcheck import check_forms
from rpkbin.mcucc.lang import i8, i16, run_reference, u8, u16
from rpkbin.mcucc.synth import probe_flags
from rpkbin.mcucc.target import (
    Abi,
    Alias,
    Cls,
    Flag,
    Form,
    I,
    M,
    P,
    R,
    Reg,
    RewriteRule,
    SimBinding,
    Space,
    T,
    Target,
)


ROOT = Path(__file__).resolve().parents[2]


def _v7_mcu():
    mcu = MCU("generic_v7")
    mcu.space("prog", cell_bits=8, size=1 << 12, access="ro", reset_state="initialized", init=0, is_program=True)
    mcu.space("data", cell_bits=8, size=1 << 8, access="rw", reset_state="initialized", init=0)
    mcu.reg("prg_ctr", bits=12, reset=0, is_pc=True)
    mcu.reg("stk_ptr", bits=8, reset=0x3F)
    mcu.reg("w0", bits=16, reset=0, fields={"g1": (15, 8), "g0": (7, 0)})
    mcu.reg("w1", bits=16, reset=0, fields={"g3": (15, 8), "g2": (7, 0)})
    mcu.reg("flg", bits=3, reset=0, fields={"z": 0, "b": 1, "s": 2})
    for a, target in (("g0", "w0.g0"), ("g1", "w0.g1"), ("g2", "w1.g2"), ("g3", "w1.g3"),
                      ("Z", "flg.z"), ("B", "flg.b"), ("S", "flg.s")):
        mcu.alias(a, target)
    for fn in (mcu.on_undefined_opcode, mcu.on_out_of_range, mcu.on_write_to_readonly, mcu.on_uninitialized_read):
        fn("stop")

    r8_names = ("g0", "g1", "g2", "g3")
    r16_names = ("w0", "w1")
    op8 = Operand(names={"g0": 0, "g1": 1, "g2": 2, "g3": 3})
    op16 = Operand(names={"w0": 0, "w1": 1})

    def _set_cmp_flags(st, a, b, w):
        mask = (1 << w) - 1
        a &= mask
        b &= mask
        res = (a - b) & mask
        st.reg["Z"] = int(res == 0)
        st.reg["B"] = int(a < b)
        sa = a - (1 << w) if a & (1 << (w - 1)) else a
        sb = b - (1 << w) if b & (1 << (w - 1)) else b
        st.reg["S"] = int(sa < sb)

    @mcu.instr("0000 0000", syntax="STOP", cycles=1)
    def op_halt(st):
        st.halt("halted")

    @mcu.instr("0001 00dd 00ss 0000", syntax="MV8 {d}, {s}", cycles=1, operands={"d": op8, "s": op8})
    def op_mv8(st, d, s):
        st.reg[r8_names[d]] = st.reg[r8_names[s]]

    @mcu.instr("0001 01dd kkkkkkkk", syntax="LI8 {d}, {k}", cycles=2, operands={"d": op8})
    def op_li8(st, d, k):
        st.reg[r8_names[d]] = k & 0xFF

    @mcu.instr("0001 10dd mmmmmmmm", syntax="LD8 {d}, [{m}]", cycles=2, operands={"d": op8})
    def op_ld8(st, d, m):
        st.reg[r8_names[d]] = st.mem["data"][m]

    @mcu.instr("0001 11ss mmmmmmmm", syntax="ST8 [{m}], {s}", cycles=2, operands={"s": op8})
    def op_st8(st, s, m):
        st.mem["data"][m] = st.reg[r8_names[s]]

    @mcu.instr("0010 00dd 00pp 0000", syntax="LDI8 {d}, [{p}]", cycles=2, operands={"d": op8, "p": op8})
    def op_ldi8(st, d, p):
        st.reg[r8_names[d]] = st.mem["data"][st.reg[r8_names[p]]]

    @mcu.instr("0010 01pp 00ss 0000", syntax="STI8 [{p}], {s}", cycles=2, operands={"p": op8, "s": op8})
    def op_sti8(st, p, s):
        st.mem["data"][st.reg[r8_names[p]]] = st.reg[r8_names[s]]

    @mcu.instr("0010 100d 0000 000s", syntax="MV16 {d}, {s}", cycles=1, operands={"d": op16, "s": op16})
    def op_mv16(st, d, s):
        st.reg[r16_names[d]] = st.reg[r16_names[s]]

    @mcu.instr("0010 110d kkkkkkkk kkkkkkkk", syntax="LI16 {d}, {k}", cycles=3, operands={"d": op16})
    def op_li16(st, d, k):
        st.reg[r16_names[d]] = k & ((1 << 16) - 1)

    def _alu8(opc, name, fn, zflag=True):
        def _handler(fn=fn, zflag=zflag):
            def _op(st, d, s):
                res = fn(st.reg[r8_names[d]], st.reg[r8_names[s]]) & 0xFF
                st.reg[r8_names[d]] = res
                if zflag:
                    st.reg["Z"] = int(res == 0)
            return _op
        mcu.instr(f"0011 {opc:04b} ddss 0000", syntax=f"{name}8 {{d}}, {{s}}", name=f"alu8_{name.lower()}", cycles=1, operands={"d": op8, "s": op8})(_handler())

    _alu8(0, "ADD", lambda a, b: a + b)
    _alu8(1, "SUB", lambda a, b: a - b)
    _alu8(2, "AND", lambda a, b: a & b)
    _alu8(3, "OR", lambda a, b: a | b)
    _alu8(4, "XOR", lambda a, b: a ^ b)
    _alu8(5, "SHLV", lambda a, b: 0 if b >= 8 else a << b)
    _alu8(6, "SHRV", lambda a, b: 0 if b >= 8 else a >> b)

    @mcu.instr("0011 0111 ddss 0000", syntax="ASHRV8 {d}, {s}", cycles=1, operands={"d": op8, "s": op8})
    def op_ashrv8(st, d, s):
        a = st.reg[r8_names[d]]
        b = st.reg[r8_names[s]]
        sa = a - (1 << 8) if a & 0x80 else a
        res = (0xFF if a & 0x80 else 0) if b >= 8 else ((sa >> b) & 0xFF)
        st.reg[r8_names[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("0011 1000 ddss 0000", syntax="CMP8 {d}, {s}", cycles=1, operands={"d": op8, "s": op8})
    def op_cmp8(st, d, s):
        _set_cmp_flags(st, st.reg[r8_names[d]], st.reg[r8_names[s]], 8)

    @mcu.instr("0011 1001 dd00 0kkk", syntax="BSET8 {d}, {k}", cycles=1, operands={"d": op8})
    def op_bset8(st, d, k):
        res = (st.reg[r8_names[d]] | (1 << k)) & 0xFF
        st.reg[r8_names[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("0011 1010 dd00 0kkk", syntax="BCLR8 {d}, {k}", cycles=1, operands={"d": op8})
    def op_bclr8(st, d, k):
        res = (st.reg[r8_names[d]] & ~(1 << k)) & 0xFF
        st.reg[r8_names[d]] = res
        st.reg["Z"] = int(res == 0)

    @mcu.instr("0011 1011 dd00 0kkk", syntax="SHLI8 {d}, {k}", cycles=1, operands={"d": op8})
    def op_shli8(st, d, k):
        st.reg[r8_names[d]] = (st.reg[r8_names[d]] << k) & 0xFF

    @mcu.instr("0011 1100 dd00 0kkk", syntax="SHRI8 {d}, {k}", cycles=1, operands={"d": op8})
    def op_shri8(st, d, k):
        st.reg[r8_names[d]] = (st.reg[r8_names[d]] >> k) & 0xFF

    @mcu.instr("0011 1101 dd00 0kkk", syntax="ASHRI8 {d}, {k}", cycles=1, operands={"d": op8})
    def op_ashri8(st, d, k):
        a = st.reg[r8_names[d]]
        sa = a - (1 << 8) if a & 0x80 else a
        st.reg[r8_names[d]] = (sa >> k) & 0xFF

    @mcu.instr("0011 1110 ddss 0000", syntax="SEXT16 {d}, {s}", cycles=1, operands={"d": op16, "s": op8})
    def op_sext(st, d, s):
        v = st.reg[r8_names[s]] & 0xFF
        st.reg[r16_names[d]] = (v | 0xFF00) if v & 0x80 else v

    @mcu.instr("0011 1111 ddss 0000", syntax="BSWAP16 {d}, {s}", cycles=1, operands={"d": op16, "s": op16})
    def op_bswap(st, d, s):
        v = st.reg[r16_names[s]]
        st.reg[r16_names[d]] = ((v & 0xFF) << 8) | ((v >> 8) & 0xFF)

    def _alu16(opc, name, fn):
        def _handler(fn=fn):
            def _op(st, d, s):
                res = fn(st.reg[r16_names[d]], st.reg[r16_names[s]]) & ((1 << 16) - 1)
                st.reg[r16_names[d]] = res
                st.reg["Z"] = int(res == 0)
            return _op
        mcu.instr(f"0100 {opc:04b} 000d 000s", syntax=f"{name}16 {{d}}, {{s}}", name=f"alu16_{name.lower()}", cycles=1, operands={"d": op16, "s": op16})(_handler())

    _alu16(0, "ADD", lambda a, b: a + b)
    _alu16(1, "SUB", lambda a, b: a - b)
    _alu16(2, "AND", lambda a, b: a & b)
    _alu16(3, "OR", lambda a, b: a | b)
    _alu16(4, "XOR", lambda a, b: a ^ b)

    @mcu.instr("0100 0101 000d 000s", syntax="CMP16 {d}, {s}", cycles=1, operands={"d": op16, "s": op16})
    def op_cmp16(st, d, s):
        _set_cmp_flags(st, st.reg[r16_names[d]], st.reg[r16_names[s]], 16)

    @mcu.instr("0100 0110 000d kkkk", syntax="SHLI16 {d}, {k}", cycles=1, operands={"d": op16})
    def op_shli16(st, d, k):
        st.reg[r16_names[d]] = (st.reg[r16_names[d]] << k) & ((1 << 16) - 1)

    @mcu.instr("0100 0111 000d kkkk", syntax="SHRI16 {d}, {k}", cycles=1, operands={"d": op16})
    def op_shri16(st, d, k):
        st.reg[r16_names[d]] = (st.reg[r16_names[d]] >> k) & ((1 << 16) - 1)

    @mcu.instr("0100 1000 000d kkkk", syntax="ASHRI16 {d}, {k}", cycles=1, operands={"d": op16})
    def op_ashri16(st, d, k):
        a = st.reg[r16_names[d]]
        sa = a - (1 << 16) if a & (1 << 15) else a
        st.reg[r16_names[d]] = (sa >> k) & ((1 << 16) - 1)

    @mcu.instr("0100 1001 000d kkkk", syntax="BSET16 {d}, {k}", cycles=1, operands={"d": op16})
    def op_bset16(st, d, k):
        st.reg[r16_names[d]] = (st.reg[r16_names[d]] | (1 << k)) & ((1 << 16) - 1)

    @mcu.instr("0100 1010 000d kkkk", syntax="BCLR16 {d}, {k}", cycles=1, operands={"d": op16})
    def op_bclr16(st, d, k):
        st.reg[r16_names[d]] = (st.reg[r16_names[d]] & ~(1 << k)) & ((1 << 16) - 1)

    @mcu.instr("0101 00dd tttttttt", syntax="DECBNZ8 {d}, {t}", cycles=2, operands={"d": op8, "t": Operand(signed=True, relative="next_pc")})
    def op_decbnz8(st, d, t):
        res = (st.reg[r8_names[d]] - 1) & 0xFF
        st.reg[r8_names[d]] = res
        if res != 0:
            st.next_pc = (st.next_pc + helpers.to_signed(t, 8)) & ((1 << 12) - 1)

    @mcu.instr("0101 0100 tttttttt", syntax="JREL {t}", cycles=2, operands={"t": Operand(signed=True, relative="next_pc")})
    def op_jrel(st, t):
        st.next_pc = (st.next_pc + helpers.to_signed(t, 8)) & ((1 << 12) - 1)

    @mcu.instr("0101 0101 tttttttttttttttt", syntax="JABS {t}", cycles=3, operands={"t": Operand(range=(0, (1 << 12) - 1))})
    def op_jabs(st, t):
        st.next_pc = t

    for opc, name, flag, wanted in ((0, "BZ", "Z", 1), (1, "BNZ", "Z", 0),
                                    (2, "BB", "B", 1), (3, "BNB", "B", 0),
                                    (4, "BS", "S", 1), (5, "BNS", "S", 0)):
        def _br_handler(flag=flag, wanted=wanted):
            def _br(st, t):
                if st.reg[flag] == wanted:
                    st.next_pc = (st.next_pc + helpers.to_signed(t, 8)) & ((1 << 12) - 1)
            return _br
        mcu.instr(f"0110 {opc:04b} tttttttt", syntax=f"{name} {{t}}", name=f"br_{name.lower()}", cycles=2,
                  operands={"t": Operand(signed=True, relative="next_pc")})(_br_handler())

    @mcu.instr("0111 0000 tttttttttttttttt", syntax="CALLABS {t}", cycles=3, operands={"t": Operand(range=(0, (1 << 12) - 1))}, kind="call")
    def op_call(st, t):
        sp = st.reg["stk_ptr"]
        ret = st.next_pc
        st.mem["data"][(sp + 1) & 0xFF] = (ret >> 8) & 0xFF
        st.mem["data"][(sp + 2) & 0xFF] = ret & 0xFF
        st.reg["stk_ptr"] = (sp + 2) & 0xFF
        st.next_pc = t

    @mcu.instr("0111 0001", syntax="RET", cycles=2, kind="return")
    def op_ret(st):
        sp = st.reg["stk_ptr"]
        lo = st.mem["data"][sp & 0xFF]
        hi = st.mem["data"][(sp - 1) & 0xFF]
        st.reg["stk_ptr"] = (sp - 2) & 0xFF
        st.next_pc = (hi << 8) | lo

    @mcu.instr("0111 0010 0000 00ss", syntax="PUSH8 {s}", cycles=2, operands={"s": op8})
    def op_push8(st, s):
        sp = (st.reg["stk_ptr"] + 1) & 0xFF
        st.mem["data"][sp] = st.reg[r8_names[s]]
        st.reg["stk_ptr"] = sp

    @mcu.instr("0111 0011 0000 00dd", syntax="POP8 {d}", cycles=2, operands={"d": op8})
    def op_pop8(st, d):
        sp = st.reg["stk_ptr"]
        st.reg[r8_names[d]] = st.mem["data"][sp]
        st.reg["stk_ptr"] = (sp - 1) & 0xFF

    @mcu.instr("0111 010s", syntax="PUSH16 {s}", cycles=2, operands={"s": op16})
    def op_push16(st, s):
        sp = st.reg["stk_ptr"]
        v = st.reg[r16_names[s]]
        st.mem["data"][(sp + 1) & 0xFF] = (v >> 8) & 0xFF
        st.mem["data"][(sp + 2) & 0xFF] = v & 0xFF
        st.reg["stk_ptr"] = (sp + 2) & 0xFF

    @mcu.instr("0111 011d", syntax="POP16 {d}", cycles=2, operands={"d": op16})
    def op_pop16(st, d):
        sp = st.reg["stk_ptr"]
        lo = st.mem["data"][sp & 0xFF]
        hi = st.mem["data"][(sp - 1) & 0xFF]
        st.reg["stk_ptr"] = (sp - 2) & 0xFF
        st.reg[r16_names[d]] = (hi << 8) | lo

    return mcu


def _v7_target(
    mcu,
    *,
    include_sext=True,
    include_var_shift=True,
    include_signed_flags=True,
    include_bit_ops=True,
    include_br_dec=True,
    include_bswap=True,
    signed_libcalls=True,
    dec_rel_bits=8,
):
    classes = {"b8": ("g0", "g1", "g2", "g3"), "p8": ("g0", "g1", "g2", "g3"), "w16": ("w0", "w1")}
    def mf(fid, op, w, operands, bind, asm, **kw):
        return isasim_form(mcu, fid, op, w, operands, bind, asm, classes=classes, **kw)

    forms = [
        mf("mv8", "mov", 8, (R("d", "b8"), R("s", "b8")), {"dst": "d", "a": "s"}, "MV8 {d}, {s}"),
        mf("li8", "const", 8, (R("d", "b8"), I("k", 8)), {"dst": "d", "a": "k"}, "LI8 {d}, {k}"),
        mf("ld8", "ld", 8, (R("d", "b8"), M("m", "data")), {"dst": "d", "a": "m"}, "LD8 {d}, [{m}]"),
        mf("st8", "st", 8, (M("m", "data"), R("s", "b8")), {"a": "m", "b": "s"}, "ST8 [{m}], {s}"),
        mf("ldi8", "ld_ind", 8, (R("d", "b8"), P("p", "p8", "data")), {"dst": "d", "a": "p"}, "LDI8 {d}, [{p}]"),
        mf("sti8", "st_ind", 8, (P("p", "p8", "data"), R("s", "b8")), {"a": "p", "b": "s"}, "STI8 [{p}], {s}"),
        mf("mv16", "mov", 16, (R("d", "w16"), R("s", "w16")), {"dst": "d", "a": "s"}, "MV16 {d}, {s}"),
        mf("li16", "const", 16, (R("d", "w16"), I("k", 16)), {"dst": "d", "a": "k"}, "LI16 {d}, {k}"),
        mf("add8", "add", 8, (R("d", "b8"), R("s", "b8")), {"dst": "d", "a": "d", "b": "s"}, "ADD8 {d}, {s}", flags_write={"z": "zero"}),
        mf("sub8", "sub", 8, (R("d", "b8"), R("s", "b8")), {"dst": "d", "a": "d", "b": "s"}, "SUB8 {d}, {s}", flags_write={"z": "zero"}),
        mf("and8", "and", 8, (R("d", "b8"), R("s", "b8")), {"dst": "d", "a": "d", "b": "s"}, "AND8 {d}, {s}", flags_write={"z": "zero"}),
        mf("or8", "or", 8, (R("d", "b8"), R("s", "b8")), {"dst": "d", "a": "d", "b": "s"}, "OR8 {d}, {s}", flags_write={"z": "zero"}),
        mf("xor8", "xor", 8, (R("d", "b8"), R("s", "b8")), {"dst": "d", "a": "d", "b": "s"}, "XOR8 {d}, {s}", flags_write={"z": "zero"}),
        mf("shli8", "shl", 8, (R("d", "b8"), I("k", 3)), {"dst": "d", "a": "d", "b": "k"}, "SHLI8 {d}, {k}"),
        mf("shri8", "shr", 8, (R("d", "b8"), I("k", 3)), {"dst": "d", "a": "d", "b": "k"}, "SHRI8 {d}, {k}"),
        mf("ashri8", "ashr", 8, (R("d", "b8"), I("k", 3)), {"dst": "d", "a": "d", "b": "k"}, "ASHRI8 {d}, {k}"),
        mf("cmp8", "cmp", 8, (R("d", "b8"), R("s", "b8")), {"a": "d", "b": "s"}, "CMP8 {d}, {s}",
           flags_write={"z": "zero", "b": "borrow", "s": "borrow_signed" if include_signed_flags else "undef"}),
        mf("add16", "add", 16, (R("d", "w16"), R("s", "w16")), {"dst": "d", "a": "d", "b": "s"}, "ADD16 {d}, {s}", flags_write={"z": "zero"}),
        mf("sub16", "sub", 16, (R("d", "w16"), R("s", "w16")), {"dst": "d", "a": "d", "b": "s"}, "SUB16 {d}, {s}", flags_write={"z": "zero"}),
        mf("and16", "and", 16, (R("d", "w16"), R("s", "w16")), {"dst": "d", "a": "d", "b": "s"}, "AND16 {d}, {s}", flags_write={"z": "zero"}),
        mf("or16", "or", 16, (R("d", "w16"), R("s", "w16")), {"dst": "d", "a": "d", "b": "s"}, "OR16 {d}, {s}", flags_write={"z": "zero"}),
        mf("xor16", "xor", 16, (R("d", "w16"), R("s", "w16")), {"dst": "d", "a": "d", "b": "s"}, "XOR16 {d}, {s}", flags_write={"z": "zero"}),
        mf("shli16", "shl", 16, (R("d", "w16"), I("k", 4)), {"dst": "d", "a": "d", "b": "k"}, "SHLI16 {d}, {k}"),
        mf("shri16", "shr", 16, (R("d", "w16"), I("k", 4)), {"dst": "d", "a": "d", "b": "k"}, "SHRI16 {d}, {k}"),
        mf("ashri16", "ashr", 16, (R("d", "w16"), I("k", 4)), {"dst": "d", "a": "d", "b": "k"}, "ASHRI16 {d}, {k}"),
        mf("cmp16", "cmp", 16, (R("d", "w16"), R("s", "w16")), {"a": "d", "b": "s"}, "CMP16 {d}, {s}",
           flags_write={"z": "zero", "b": "borrow", "s": "borrow_signed" if include_signed_flags else "undef"}),
        mf("jrel", "jmp", 0, (T("t", rel_bits=8),), {}, "JREL {t}"),
        mf("jabs", "jmp", 0, (T("t", abs_bits=12),), {}, "JABS {t}"),
        mf("bz", "br", 0, (T("t", rel_bits=8),), {}, "BZ {t}", flags_read={"z": 1}),
        mf("bnz", "br", 0, (T("t", rel_bits=8),), {}, "BNZ {t}", flags_read={"z": 0}),
        mf("bb", "br", 0, (T("t", rel_bits=8),), {}, "BB {t}", flags_read={"b": 1}),
        mf("bnb", "br", 0, (T("t", rel_bits=8),), {}, "BNB {t}", flags_read={"b": 0}),
        mf("callabs", "call", 0, (T("t", abs_bits=12),), {}, "CALLABS {t}", flags_write={"z": "undef", "b": "undef", "s": "undef"}),
        mf("ret", "ret", 0, (), {}, "RET"),
        mf("push8", "push", 8, (R("s", "b8"),), {"a": "s"}, "PUSH8 {s}"),
        mf("pop8", "pop", 8, (R("d", "b8"),), {"dst": "d"}, "POP8 {d}"),
        mf("push16", "push", 16, (R("s", "w16"),), {"a": "s"}, "PUSH16 {s}"),
        mf("pop16", "pop", 16, (R("d", "w16"),), {"dst": "d"}, "POP16 {d}"),
    ]
    if include_signed_flags:
        forms.extend([
            mf("bs", "br", 0, (T("t", rel_bits=8),), {}, "BS {t}", flags_read={"s": 1}),
            mf("bns", "br", 0, (T("t", rel_bits=8),), {}, "BNS {t}", flags_read={"s": 0}),
        ])
    if include_sext:
        forms.append(mf("sext16", "sext", 16, (R("d", "w16"), R("s", "b8")), {"dst": "d", "a": "s"}, "SEXT16 {d}, {s}"))
    if include_var_shift:
        forms.extend([
            mf("shlv8", "shl", 8, (R("d", "b8"), R("s", "b8")), {"dst": "d", "a": "d", "b": "s"}, "SHLV8 {d}, {s}", flags_write={"z": "zero"}),
            mf("shrv8", "shr", 8, (R("d", "b8"), R("s", "b8")), {"dst": "d", "a": "d", "b": "s"}, "SHRV8 {d}, {s}", flags_write={"z": "zero"}),
            mf("ashrv8", "ashr", 8, (R("d", "b8"), R("s", "b8")), {"dst": "d", "a": "d", "b": "s"}, "ASHRV8 {d}, {s}", flags_write={"z": "zero"}),
        ])
    if include_bit_ops:
        forms.extend([
            mf("bset8", "bset", 8, (R("d", "b8"), I("k", 3)), {"dst": "d", "a": "d", "b": "k"}, "BSET8 {d}, {k}", flags_write={"z": "zero"}),
            mf("bclr8", "bclr", 8, (R("d", "b8"), I("k", 3)), {"dst": "d", "a": "d", "b": "k"}, "BCLR8 {d}, {k}", flags_write={"z": "zero"}),
            mf("bset16", "bset", 16, (R("d", "w16"), I("k", 4)), {"dst": "d", "a": "d", "b": "k"}, "BSET16 {d}, {k}"),
            mf("bclr16", "bclr", 16, (R("d", "w16"), I("k", 4)), {"dst": "d", "a": "d", "b": "k"}, "BCLR16 {d}, {k}"),
        ])
    if include_br_dec:
        if dec_rel_bits == 8:
            forms.append(mf("decbnz8", "br_dec", 8, (R("d", "b8"), T("t", rel_bits=8)),
                            {"dst": "d", "a": "d"}, "DECBNZ8 {d}, {t}", cond="nz"))
        else:
            # Tiny relative range to exercise long-branch trampoline relaxation.
            base = mf("decbnz8", "br_dec", 8, (R("d", "b8"), T("t", rel_bits=8)),
                      {"dst": "d", "a": "d"}, "DECBNZ8 {d}, {t}", cond="nz")
            forms.append(replace(base, operands=(R("d", "b8"), T("t", rel_bits=dec_rel_bits))))
    if include_bswap:
        forms.append(mf("bswap16", "bswap", 16, (R("d", "w16"), R("s", "w16")), {"dst": "d", "a": "s"}, "BSWAP16 {d}, {s}"))

    libcalls = None
    if signed_libcalls:
        libcalls = {
            ("sdiv", 8): {"name": "__sdiv8", "args": ("g0", "g1"), "ret": "g0", "clobbers": ("g2",)},
            ("smod", 8): {"name": "__smod8", "args": ("g0", "g1"), "ret": "g0", "clobbers": ("g2",)},
        }

    target = Target(
        "generic_v7",
        8,
        (Space("prog", 12, "program"), Space("data", 8, "data")),
        (Reg("g0", 8), Reg("g1", 8), Reg("g2", 8), Reg("g3", 8)),
        (Alias("w0", ("g1", "g0")), Alias("w1", ("g3", "g2"))),
        (Cls("b8", ("g0", "g1", "g2", "g3")), Cls("p8", ("g0", "g1", "g2", "g3")), Cls("w16", ("w0", "w1"))),
        (Flag("z"), Flag("b"), Flag("s")),
        tuple(forms),
        Abi({8: ("g0", "g1", "g2", "g3"), 16: ("w0", "w1")}, {8: "g0", 16: "w0"}, ("g3",)),
        "invert_over_jump",
        ";",
        ".L_{fn}_{n}",
        "{name}:",
        libcalls=libcalls,
        auto_abi=False,
    )
    sim = SimBinding(
        lambda: Simulator(mcu),
        "prog",
        "prg_ctr",
        (0,),
        names={"z": "Z", "b": "B", "s": "S"},
        init=lambda sim: sim.poke("stk_ptr", 0x3F),
        stack_bounds={"data": (0x40, 0x6F)},
        data_bounds={"data": (0x00, 0x3F)},
    )
    return target, sim


def test_070_check_forms_new_ops():
    mcu = _v7_mcu()
    target, sim = _v7_target(mcu)
    failures = check_forms(target, sim, seeds=(0,))
    assert failures == []


def test_070_signed_types_arithmetic_sext_comparisons_and_libcalls():
    assert int(i8(-128)) == -128
    assert int(i8(127) + 1) == -128
    assert int(i8(-128) - 1) == 127
    assert int(i8(-4) >> 1) == -2
    assert int(i8(-1) >> u8(8)) == -1
    assert int(i16(-1) << u8(16)) == 0

    src = """from rpkbin.mcucc.lang import i8, i16, u8, u16

def signed_ops(a: i8, b: i8) -> i16:
    x: i16 = i16(a)
    y: i16 = i16(b)
    if a < b:
        return x + y
    if a <= i8(0) and b > i8(-5):
        return (x - y) >> 1
    if a >= i8(10):
        return -x
    return i16(u8(a))
"""
    mcu = _v7_mcu()
    cfg = CompileConfig({"data": (0xB0, 0xCF)}, False)
    # 1. Native sext + native signed flags
    target_nat, sim = _v7_target(mcu, include_sext=True, include_signed_flags=True)
    res_nat = compile_source(src, target_nat, cfg)
    assert "SEXT16" in res_nat.asm
    rep_nat = run_differential(src, target_nat, sim, cfg, seeds=(0,), inputs_per_function=10, window=256)
    assert rep_nat.checked > 0 and not rep_nat.failures

    # 2. Software sext + MSB-flip signed comparison fallback
    target_sw, sim = _v7_target(mcu, include_sext=False, include_signed_flags=False)
    res_sw = compile_source(src, target_sw, cfg)
    assert "SEXT16" not in res_sw.asm
    rep_sw = run_differential(src, target_sw, sim, cfg, seeds=(0,), inputs_per_function=10, window=256)
    assert rep_sw.checked > 0 and not rep_sw.failures

    # 3. Signed division/modulo libcall lowering vs UnsupportedError when missing
    sdiv_src = "from rpkbin.mcucc.lang import i8\ndef sdiv_fn(a: i8, b: i8) -> i8:\n    return (a // b) + (a % b)\n"
    res_div = compile_source(sdiv_src, target_nat, cfg)
    assert "CALLABS __sdiv8" in res_div.asm and "CALLABS __smod8" in res_div.asm
    target_nodiv, _ = _v7_target(mcu, signed_libcalls=False)
    with pytest.raises(UnsupportedError):
        compile_source(sdiv_src, target_nodiv, cfg)

    # 4. Reject implicit i8/u8 mix
    with pytest.raises(SourceError):
        compile_source("from rpkbin.mcucc.lang import i8, u8\ndef bad(a: i8, b: u8) -> i8:\n    return a + b\n", target_nat, cfg)


def test_070_variable_shifts_native_and_loop_fallback_with_saturation():
    src = """from rpkbin.mcucc.lang import i8, i16, u8, u16

def var_u8(x: u8, k: u8) -> u8:
    return (x << k) ^ (x >> k)

def var_i8(x: i8, k: u8) -> i8:
    return (x << k) + (x >> k)

def var_i16(x: i16, k: u8) -> i16:
    return x >> k

def var_u16(x: u16, k: u16) -> u16:
    return x << k
"""
    mcu = _v7_mcu()
    cfg = CompileConfig({"data": (0xB0, 0xCF)}, False)

    # Native 8-bit variable shift + 16-bit software loop
    target_nat, sim = _v7_target(mcu, include_var_shift=True)
    res_nat = compile_source(src, target_nat, cfg)
    assert "SHLV8" in res_nat.asm and "ASHRV8" in res_nat.asm
    rep_nat = run_differential(src, target_nat, sim, cfg, seeds=(0,), inputs_per_function=10, window=256)
    assert rep_nat.checked > 0 and not rep_nat.failures

    # Pure software loop fallback (no native variable shift forms at all)
    target_loop, sim = _v7_target(mcu, include_var_shift=False)
    res_loop = compile_source(src, target_loop, cfg)
    assert "SHLV8" not in res_loop.asm and "ASHRV8" not in res_loop.asm
    rep_loop = run_differential(src, target_loop, sim, cfg, seeds=(0,), inputs_per_function=10, window=256)
    assert rep_loop.checked > 0 and not rep_loop.failures

    # Explicit boundary checks for k >= width saturation
    assert int(run_reference(src, "var_i8", (-64, 8), {}, addr_bits={})[0]) == -1
    assert int(run_reference(src, "var_i8", (-64, 200), {}, addr_bits={})[0]) == -1
    assert int(run_reference(src, "var_u8", (0xAB, 8), {}, addr_bits={})[0]) == 0
    assert int(run_reference(src, "var_u16", (0x1234, 16), {}, addr_bits={})[0]) == 0


def test_070_bset_bclr_br_dec_bswap_and_trampoline_relaxation():
    src = """from rpkbin.mcucc.lang import u8, u16

def bit_twiddle(x: u8, w: u16) -> u16:
    a: u8 = (x | 0x08) & 0xfe
    b: u16 = (w | 0x0200) & 0xfffe
    sw: u16 = ((b >> 8) | (b << 8))
    return sw + u16(a)

def sum_down(n: u8, s: u8) -> u8:
    while n != 0:
        s += n
        n -= 1
    return s
"""
    mcu = _v7_mcu()
    cfg = CompileConfig({"data": (0xB0, 0xCF)}, False)
    target, sim = _v7_target(mcu)
    res = compile_source(src, target, cfg)
    assert "BSET8" in res.asm and "BCLR8" in res.asm
    assert "BSET16" in res.asm and "BCLR16" in res.asm
    assert "BSWAP16" in res.asm
    assert "DECBNZ8" in res.asm
    rep = run_differential(src, target, sim, cfg, seeds=(0,), inputs_per_function=12, window=256)
    assert rep.checked > 0 and not rep.failures

    # Force out-of-range br_dec with rel_bits=4 so trampoline relaxation kicks in cleanly.
    long_loop_src = """from rpkbin.mcucc.lang import u8

def long_dec(n: u8, s: u8) -> u8:
    while n != 0:
        s = (s + n) ^ 0x55
        s = (s + 3) ^ 0x12
        n -= 1
    return s
"""
    target_short_dec, sim = _v7_target(mcu, dec_rel_bits=4)
    res_tramp = compile_source(long_loop_src, target_short_dec, cfg)
    assert "DECBNZ8" in res_tramp.asm and "JABS" in res_tramp.asm
    rep_tramp = run_differential(long_loop_src, target_short_dec, sim, cfg, seeds=(0,), inputs_per_function=8, window=256)
    assert rep_tramp.checked > 0 and not rep_tramp.failures

    # Too-narrow rel_bits=2 cannot reach even a trampoline jump and must fail cleanly instead of looping.
    target_tiny_dec, _ = _v7_target(mcu, dec_rel_bits=2)
    with pytest.raises(UnsupportedError):
        compile_source(long_loop_src, target_tiny_dec, cfg)


def test_070_inline_functions_mem_branches_multiple_returns_and_errors():
    src = """from rpkbin.mcucc.lang import Ptr, fn, i16, mem, u8, u16

P = Ptr("data")

@fn(inline=True)
def read_u16_be(p: P) -> u16:
    hi: u8 = mem.data[p]
    lo: u8 = mem.data[p + P(1)]
    return (u16(hi) << 8) | u16(lo)

@fn(inline=True)
def write_u16_be(p: P, v: u16):
    mem.data[p] = u8(v >> 8)
    mem.data[p + P(1)] = u8(v)

@fn(inline=True)
def clamp_i16(x: i16, lo: i16, hi: i16) -> i16:
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x

def process(p: P, delta: i16) -> i16:
    raw: u16 = read_u16_be(p)
    clamped: i16 = clamp_i16(i16(raw) + delta, i16(-100), i16(100))
    write_u16_be(p, u16(clamped))
    return clamped
"""
    mcu = _v7_mcu()
    target, sim = _v7_target(mcu)
    cfg = CompileConfig({"data": (0xB0, 0xDF)}, True, source_lines=True)
    res = compile_source(src, target, cfg)
    assert list(res.functions) == ["process"]
    assert "CALLABS" not in res.asm
    rep = run_differential(src, target, sim, cfg, seeds=(0,), inputs_per_function=10,
                           window={"data": (0x00, 0xFF)} if False else 256)
    assert rep.checked > 0 and not rep.failures

    # Reject recursion in @fn(inline=True), @extern(inline=True), and ABI + inline=True
    with pytest.raises(SourceError):
        compile_source(
            "from rpkbin.mcucc.lang import fn, u8\n@fn(inline=True)\ndef rec(a: u8) -> u8:\n    return rec(a)\ndef f(a: u8) -> u8:\n    return rec(a)\n",
            target, cfg,
        )
    with pytest.raises(SourceError):
        compile_source(
            "from rpkbin.mcucc.lang import extern, u8\n@extern(args=('g0',), ret='g0', clobbers=(), inline=True)\ndef ext(a: u8) -> u8:\n    return a\n",
            target, cfg,
        )
    with pytest.raises(SourceError):
        compile_source(
            "from rpkbin.mcucc.lang import fn, u8\n@fn(inline=True, args=('g0',))\ndef bad(a: u8) -> u8:\n    return a\n",
            target, cfg,
        )


def test_070_disabled_forms_and_cli(tmp_path):
    mcu = _v7_mcu()
    target, sim = _v7_target(mcu)
    orig_count = len(target.forms)

    src = """from rpkbin.mcucc.lang import u8, u16

def demo(n: u8, w: u16) -> u16:
    x: u8 = n | 0x04
    while n != 0:
        x += 1
        n -= 1
    return ((w >> 8) | (w << 8)) + u16(x)
"""
    cfg_all = CompileConfig({"data": (0xB0, 0xCF)}, False)
    res_all = compile_source(src, target, cfg_all)
    assert "BSET8" in res_all.asm and "DECBNZ8" in res_all.asm and "BSWAP16" in res_all.asm

    # Disable by op and form id without mutating original target
    cfg_dis = CompileConfig({"data": (0xB0, 0xCF)}, False, disabled_forms=("bset8", "br_dec", "bswap"))
    res_dis = compile_source(src, target, cfg_dis)
    assert len(target.forms) == orig_count
    assert "BSET8" not in res_dis.asm and "DECBNZ8" not in res_dis.asm and "BSWAP16" not in res_dis.asm
    rep_dis = run_differential(src, target, sim, cfg_dis, seeds=(0,), inputs_per_function=8, window=256)
    assert rep_dis.checked > 0 and not rep_dis.failures

    # Unknown disabled form raises ConfigError; disabling required op raises UnsupportedError
    with pytest.raises(ConfigError):
        compile_source(src, target, CompileConfig({"data": (0xB0, 0xCF)}, False, disabled_forms=("nonexistent_form",)))
    with pytest.raises(UnsupportedError):
        compile_source("from rpkbin.mcucc.lang import u8\ndef f(a: u8) -> u8:\n    return a\n",
                       target, CompileConfig({"data": (0xB0, 0xCF)}, False, disabled_forms=("ret",)))

    # CLI --disable-form integration
    prog_file = tmp_path / "prog.py"
    prog_file.write_text("from rpkbin.mcucc.lang import u8\ndef f(a: u8) -> u8:\n    return a | 0x04\n", encoding="utf-8")
    tgt_file = tmp_path / "tgt.py"
    tgt_file.write_text((ROOT / "rpkbin" / "mcucc" / "examples" / "target.py.txt").read_text(encoding="utf-8"), encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8")
    bad_cli = subprocess.run(
        [sys.executable, "-B", "-m", "rpkbin.mcucc", "compile", str(prog_file),
         "--target", str(tgt_file), "--spill-pool", "data:0x60-0x6f", "--disable-form", "no_such_form"],
        capture_output=True, encoding="utf-8", env=env, timeout=30,
    )
    assert bad_cli.returncode == 2
    assert "disabled_forms" in bad_cli.stderr


@pytest.fixture(scope="module")
def v7_mcu_fixture():
    return _v7_mcu()


def test_070_edge_cases_and_fallbacks(v7_mcu_fixture):
    cfg = CompileConfig({"data": (0xB0, 0xCF)}, False)

    # 1. Negated module constant and constant-propagated out-of-range variable shift
    const_src = """from rpkbin.mcucc.lang import i8, u8

LIMIT = 128

def edge_ops(a: i8, x: u8) -> i8:
    k: u8 = 200
    lo: i8 = -LIMIT
    if a == lo:
        return (a >> k) + i8(x << k)
    return a >> k
"""
    target_nat, sim = _v7_target(v7_mcu_fixture)
    res_nat = compile_source(const_src, target_nat, cfg)
    assert "SUB8" not in res_nat.asm  # No 200-iteration software shift loop emitted
    rep_nat = run_differential(const_src, target_nat, sim, cfg, seeds=(0,), inputs_per_function=8, window=256)
    assert rep_nat.checked > 0 and not rep_nat.failures

    # 2. 8-bit-only sext fallback (no sext16, xor16, sub16) and branchless software ashr fallback (no ashri8/ashrv8)
    sw_src = """from rpkbin.mcucc.lang import i8, i16

def sw_ext_shift(a: i8) -> i16:
    s: i8 = a >> 2
    return i16(s)
"""
    cfg_sw = CompileConfig({"data": (0xB0, 0xCF)}, False, disabled_forms=("sext16", "xor16", "sub16", "ashri8", "ashrv8"))
    res_sw = compile_source(sw_src, target_nat, cfg_sw)
    assert "SEXT16" not in res_sw.asm and "ASHRI8" not in res_sw.asm
    rep_sw = run_differential(sw_src, target_nat, sim, cfg_sw, seeds=(0,), inputs_per_function=8, window=256)
    assert rep_sw.checked > 0 and not rep_sw.failures

    # 3. Signed/unsigned comparison via borrow_msb0-only target + expand_msb0=True + bclr
    msb0_forms = tuple(
        replace(f, flags_write={"z": "zero", "b": "borrow_msb0", "s": "undef"}) if f.op == "cmp" else f
        for f in target_nat.forms
        if f.id not in ("bs", "bns")
    )
    target_msb0 = replace(target_nat, forms=msb0_forms, expand_msb0=True)
    cmp_src = """from rpkbin.mcucc.lang import i16, u8, u16
def scmp_16(a: i16, b: i16) -> u8:
    return u8(1) if a < b else u8(0)
def ucmp_16(a: u16, b: u16) -> u8:
    return u8(1) if a > b else u8(0)
"""
    res_msb0 = compile_source(cmp_src, target_msb0, cfg)
    assert "BCLR16" in res_msb0.asm
    rep_msb0 = run_differential(cmp_src, target_msb0, sim, cfg, seeds=(0,), inputs_per_function=8, window=256)
    assert rep_msb0.checked > 0 and not rep_msb0.failures

    # 4. disabled_forms cleanly drops RewriteRules referencing disabled form IDs, and probe_flags skips br_dec
    rule = RewriteRule("r_bset", ({"form": "bset8", "d": "$d", "k": 0},), (("mv8", {"d": "$d", "s": "$d"}),))
    target_rw = replace(target_nat, rewrites=(rule,))
    res_rw = compile_source("from rpkbin.mcucc.lang import u8\ndef f(x: u8) -> u8:\n    return x | 1\n",
                            target_rw, CompileConfig({"data": (0xB0, 0xCF)}, False, disabled_forms=("bset8",)))
    assert "OR8" in res_rw.asm
    probed = probe_flags(target_nat, sim, form_ids=("cmp8", "decbnz8"), seeds=(0,))
    assert "cmp8" in probed and "decbnz8" not in probed

