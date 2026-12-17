"""Tests for declarative assembler, operand, and dialect extensions."""

from __future__ import annotations

import json

import pytest

from rpkbin import isasim as isa
from rpkbin.isasim.assembler import _assemble_file, _isa_hash
from rpkbin.isasim.cli import main as cli_main


def _base_mcu(name: str = "dialect_demo", *, cell_bits: int = 8, size: int = 128) -> isa.MCU:
    mcu = isa.MCU(name)
    mcu.space(
        "prog",
        cell_bits=cell_bits,
        size=size,
        access="ro",
        reset_state="uninitialized",
        init=0,
        is_program=True,
    )
    mcu.reg("pc", bits=16, reset=0, is_pc=True)
    mcu.reg("v", bits=16, reset=0)
    for policy in (
        "on_undefined_opcode",
        "on_out_of_range",
        "on_write_to_readonly",
        "on_uninitialized_read",
    ):
        getattr(mcu, policy)("stop")
    return mcu


def test_multi_syntax_aliases_dedup_ambiguity_and_disassembly(tmp_path):
    mcu = _base_mcu()

    @mcu.instr(
        "0001 rrrr",
        syntax=("MOV {r}, {imm}", "LOAD {r}, {imm}", "MOV {r},{imm}"),
        cycles=1,
        operands={
            "r": isa.Operand(names={"r0.0": 0, "r0.1": 1}),
            "imm": isa.Operand(fixed=0),
        },
    )
    def mov_zero(st, r):
        st.reg["v"] = r

    @mcu.instr("1111 0000", syntax=("HLT", "STOP"), cycles=1)
    def hlt(st):
        st.halt("done")

    img = isa.assemble(mcu, "LOAD r0.1, 0\nMOV r0.0, 0\nSTOP\n", filename="alias.asm")
    assert img.cells == {0: 0x11, 1: 0x10, 2: 0xF0}

    bundle = tmp_path / "alias.isa.json"
    img.save(bundle)
    loaded = isa.Assembly.load(mcu, bundle)
    assert loaded.cells == img.cells

    sim = isa.Simulator(mcu)
    sim.load_assembly(loaded)
    assert sim.disassemble(0, 3) == [
        (0, "MOV r0.1, 0", 1),
        (1, "MOV r0.0, 0", 1),
        (2, "HLT", 1),
    ]
    res = sim.run(max_steps=10)
    assert res.stop_reason == "halted"
    events = sim.recent_events(4)
    assert events[0].text == "MOV 1, 0"

    # Two syntax aliases of the same instruction with different operand bindings must fail.
    ambig = _base_mcu("ambig")

    @ambig.instr("0001 0000 aaaa bbbb", syntax=("SW {a}, {b}", "SW {b}, {a}"), cycles=1)
    def sw(st, a, b):
        st.reg["v"] = a + b

    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*found 2"):
        isa.assemble(ambig, "SW 1, 2", filename="bad.asm")

    # Different syntax alias order must change _isa_hash and reject bundle load.
    mcu2 = _base_mcu()

    @mcu2.instr(
        "0001 rrrr",
        syntax=("LOAD {r}, {imm}", "MOV {r}, {imm}"),
        cycles=1,
        operands={
            "r": isa.Operand(names={"r0.0": 0, "r0.1": 1}),
            "imm": isa.Operand(fixed=0),
        },
    )
    def mov_zero2(st, r):
        st.reg["v"] = r

    @mcu2.instr("1111 0000", syntax=("HLT", "STOP"), cycles=1)
    def hlt2(st):
        st.halt("done")

    mcu2._validate()
    assert _isa_hash(mcu) != _isa_hash(mcu2)
    with pytest.raises(isa.LoadError):
        isa.Assembly.load(mcu2, bundle)


@pytest.mark.parametrize("bad_syntax", ["", (), ("",), ("OK {a}", "")])
def test_multi_syntax_validation_errors(bad_syntax):
    mcu = _base_mcu()

    @mcu.instr("0001 aaaa", syntax=bad_syntax, cycles=1)
    def op(st, a):
        pass

    with pytest.raises(isa.MCUDefinitionError):
        isa.Simulator(mcu)


def test_zero_width_fixed_and_ignored_operands(tmp_path):
    mcu = _base_mcu()

    @mcu.instr(
        "0001 rrrr",
        syntax="CLR {r}, {z}, {tag}",
        cycles=1,
        operands={
            "r": isa.Operand(names={"slot0": 0, "slot1": 1}),
            "z": isa.Operand(fixed=0),
            "tag": isa.Operand(ignored=True, names={"hint": 7, "alt": 7}),
        },
    )
    def clr(st, r):
        st.reg["v"] = r

    @mcu.instr(
        "0010 aaaa",
        syntax=("LD {a}, {base}", "LD0 {a}"),
        cycles=1,
        operands={"base": isa.Operand(fixed=16)},
    )
    def ld_base(st, a):
        st.reg["v"] = a

    @mcu.instr(
        "0011 aaaa",
        syntax="IGN {a}, {expr}",
        cycles=1,
        operands={"expr": isa.Operand(ignored=True)},
    )
    def ign_expr(st, a):
        st.reg["v"] = a

    @mcu.instr(
        "0100 aaaa",
        syntax="FIXN {a}, {z}",
        cycles=1,
        operands={"z": isa.Operand(fixed=0, names={"zero": 0, "z0": 0})},
    )
    def fixn(st, a):
        st.reg["v"] = a

    @mcu.instr("1111 0000", syntax="HLT", cycles=1)
    def hlt(st):
        st.halt("done")

    src = (
        "CLR slot1, 1 - 1, alt\n"
        "LD 5, 16\n"
        "LD0 6\n"
        "IGN 3, 10 + 20\n"
        "FIXN 2, z0\n"
        "FIXN 4, zero\n"
        "HLT\n"
    )
    img = isa.assemble(mcu, src, filename="zw.asm")
    assert img.cells == {
        0: 0x11,
        1: 0x25,
        2: 0x26,
        3: 0x33,
        4: 0x42,
        5: 0x44,
        6: 0xF0,
    }

    bundle = tmp_path / "zw.isa.json"
    img.save(bundle)
    loaded = isa.Assembly.load(mcu, bundle)
    sim = isa.Simulator(mcu)
    sim.load_assembly(loaded)
    assert sim.disassemble(0, 7) == [
        (0, "CLR slot1, 0, hint", 1),
        (1, "LD 5, 16", 1),
        (2, "LD 6, 16", 1),
        (3, "IGN 3, 0", 1),
        (4, "FIXN 2, zero", 1),
        (5, "FIXN 4, zero", 1),
        (6, "HLT", 1),
    ]
    assert sim.run(max_steps=10).stop_reason == "halted"

    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*equal 0"):
        isa.assemble(mcu, "CLR slot0, 1, hint", filename="bad.asm")
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*not a declared name"):
        isa.assemble(mcu, "CLR slot0, 0, bogus", filename="bad.asm")
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*unknown name"):
        isa.assemble(mcu, "IGN 1, missing_sym", filename="bad.asm")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"fixed": 0, "ignored": True},
        {"fixed": 0, "range": (0, 1)},
        {"fixed": 0, "signed": True},
        {"ignored": True, "relative": "pc"},
        {"fixed": 0, "names": {"a": 1}},
    ],
)
def test_zero_width_operand_rejects_invalid_combinations(kwargs):
    with pytest.raises(isa.MCUDefinitionError):
        isa.Operand(**kwargs)


def test_zero_width_operand_validation_on_mcu():
    mcu = _base_mcu()

    @mcu.instr(
        "0001 aaaa",
        syntax="OP {a}",
        cycles=1,
        operands={"a": isa.Operand(fixed=0)},
    )
    def op_on_letter(st, a):
        pass

    with pytest.raises(isa.MCUDefinitionError):
        isa.Simulator(mcu)

    mcu2 = _base_mcu()

    @mcu2.instr(
        "0001 aaaa",
        syntax="OP {a}",
        cycles=1,
        operands={"unused": isa.Operand(fixed=0)},
    )
    def op_unused(st, a):
        pass

    with pytest.raises(isa.MCUDefinitionError):
        isa.Simulator(mcu2)


def test_relaxed_names_dotted_keys_and_many_to_one_aliases(tmp_path):
    mcu = _base_mcu()

    @mcu.instr(
        "0001 rrrr",
        syntax="BIT {r}",
        cycles=1,
        operands={
            "r": isa.Operand(
                names={
                    "sr.cy": 0,
                    "carry": 0,
                    "p1.0": 1,
                    "r0.3": 3,
                    "[ix+0]": 4,
                }
            )
        },
    )
    def bit_op(st, r):
        st.reg["v"] = r

    @mcu.instr("1111 0000", syntax="HLT", cycles=1)
    def hlt(st):
        st.halt("done")

    img = isa.assemble(mcu, "BIT carry\nBIT sr.cy\nBIT p1.0\nBIT r0.3\nBIT [ix+0]\nHLT")
    assert img.cells == {0: 0x10, 1: 0x10, 2: 0x11, 3: 0x13, 4: 0x14, 5: 0xF0}
    sim = isa.Simulator(mcu)
    sim.load_assembly(img)
    assert sim.disassemble(0, 5) == [
        (0, "BIT sr.cy", 1),
        (1, "BIT sr.cy", 1),
        (2, "BIT p1.0", 1),
        (3, "BIT r0.3", 1),
        (4, "BIT [ix+0]", 1),
    ]

    bundle = tmp_path / "names.isa.json"
    img.save(bundle)
    assert isa.Assembly.load(mcu, bundle).cells == img.cells

    with pytest.raises(isa.MCUDefinitionError):
        isa.Operand(names={"bad key": 0})
    with pytest.raises(isa.MCUDefinitionError):
        isa.Operand(names={"a,b": 0})


def test_operand_scale_and_bias_with_signed_and_relative(tmp_path):
    mcu = _base_mcu(cell_bits=16, size=64)

    @mcu.instr(
        "0001 0000 0000 iiii",
        syntax="ADJ {i}",
        cycles=1,
        operands={"i": isa.Operand(scale=2, bias=4, range=(4, 18))},
    )
    def adj(st, i):
        st.reg["v"] = i * 2 + 4

    @mcu.instr(
        "0010 0000 0000 rrrr",
        syntax="BR {r}",
        cycles=1,
        operands={"r": isa.Operand(signed=True, relative="next_pc", scale=2)},
    )
    def br(st, r):
        st.next_pc += isa.helpers.to_signed(r, 4) * 2

    @mcu.instr(
        "0011 0000 0000 rrrr",
        syntax="BRPC {r}",
        cycles=1,
        operands={"r": isa.Operand(signed=True, relative="pc", scale=2)},
    )
    def br_pc(st, r):
        st.next_pc = st.pc + isa.helpers.to_signed(r, 4) * 2

    @mcu.instr("1111 0000 0000 0000", syntax="HLT", cycles=1)
    def hlt(st):
        st.halt("done")

    src = "ADJ 4\nADJ 18\nBR target\nHLT\nHLT\ntarget: HLT\n"
    img = isa.assemble(mcu, src, filename="scale.asm")
    assert img.cells == {
        0: 0x1000,
        1: 0x1007,
        2: 0x2001,  # target(5) - next_pc(3) = 2 -> encoded 2 // 2 = 1
        3: 0xF000,
        4: 0xF000,
        5: 0xF000,
    }
    bundle = tmp_path / "scale.isa.json"
    img.save(bundle)
    loaded = isa.Assembly.load(mcu, bundle)
    sim = isa.Simulator(mcu)
    sim.load_assembly(loaded)
    assert sim.disassemble(0, 3) == [
        (0, "ADJ 4", 1),
        (1, "ADJ 18", 1),
        (2, "BR 5", 1),
    ]
    res = sim.run(max_steps=10)
    assert (res.stop_reason, res.pc) == ("halted", 6)

    # Negative backward displacement with relative="pc" and scale=2
    back_img = isa.assemble(mcu, "back: HLT\nHLT\nBRPC back\n")
    assert back_img.cells == {0: 0xF000, 1: 0xF000, 2: 0x300F}
    sim.load_assembly(back_img)
    assert sim.disassemble(2, 1) == [(2, "BRPC 0", 1)]

    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*range"):
        isa.assemble(mcu, "ADJ 5", filename="bad.asm")
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*align"):
        isa.assemble(mcu, "BR odd\nHLT\nodd: HLT", filename="bad.asm")
    with pytest.raises(isa.MCUDefinitionError):
        isa.Operand(scale=0)
    with pytest.raises(isa.MCUDefinitionError):
        isa.Operand(bias=1.5)  # type: ignore[arg-type]

    mcu_bad = _base_mcu(cell_bits=16, size=64)

    @mcu_bad.instr(
        "0001 0000 0000 iiii",
        syntax="ADJ {i}",
        cycles=1,
        operands={"i": isa.Operand(scale=2, bias=4, names={"odd": 5})},
    )
    def adj_bad(st, i):
        pass

    with pytest.raises(isa.MCUDefinitionError):
        isa.Simulator(mcu_bad)


def test_pseudo_instructions_1_to_n_nested_and_errors(tmp_path):
    mcu = _base_mcu()

    @mcu.instr(
        "0001 rr ii",
        syntax="MOVI r{r}, {i}",
        cycles=1,
        operands={"r": isa.Operand(range=(0, 3))},
    )
    def movi(st, r, i):
        st.reg["v"] = (st.reg["v"] & ~0xF) | (r << 2) | (i & 3)

    @mcu.instr("0010 00 rr", syntax="INC r{r}", cycles=1)
    def inc(st, r):
        st.reg["v"] += 1

    @mcu.instr("1111 0000", syntax="HLT", cycles=1)
    def hlt(st):
        st.halt("done")

    mcu.pseudo(
        "CLR {dst}",
        "MOVI {dst}, 0",
        operands={"dst": isa.Operand(names={"r0": 0, "r1": 1})},
    )
    mcu.pseudo("CLR2 {dst}", ("CLR {dst}", "INC {dst}"))

    src = "CLR r1\nCLR2 r0\nHLT\n"
    img = isa.assemble(mcu, src, filename="pseudo.asm")
    assert img.cells == {0: 0x14, 1: 0x10, 2: 0x20, 3: 0xF0}
    records = img.records()
    assert [(r.addr, r.line, r.cells) for r in records] == [
        (0, 1, (0x14,)),
        (1, 2, (0x10, 0x20)),
        (3, 3, (0xF0,)),
    ]
    assert "pseudo.asm:2" in img.listing()

    bundle = tmp_path / "pseudo.isa.json"
    img.save(bundle)
    loaded = isa.Assembly.load(mcu, bundle)
    sim = isa.Simulator(mcu)
    sim.load_assembly(loaded)
    assert sim.disassemble(0, 4) == [
        (0, "MOVI r1, 0", 1),
        (1, "MOVI r0, 0", 1),
        (2, "INC r0", 1),
        (3, "HLT", 1),
    ]
    assert sim.disassemble("pseudo.asm:2") == [(1, "MOVI r0, 0", 1)]
    assert sim.source_line(1) == ("pseudo.asm", 2)
    assert sim.source_line(2) == ("pseudo.asm", 2)
    bp = sim.add_breakpoint("pseudo.asm:2")
    assert bp == 1
    assert sim.run(max_steps=10).pc == 1
    # Continuing from a 1-to-N pseudo breakpoint must NOT hit sub-instruction 2 at pc=2.
    cont = sim.run(max_steps=10)
    assert cont.stop_reason == "halted"
    assert cont.pc == 4
    assert cont.instructions == 3

    # Negative: pseudo operand rejection
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*not a declared name"):
        isa.assemble(mcu, "CLR r2", filename="bad.asm")

    # Negative: pseudo recursion limit
    rec_mcu = _base_mcu("rec")

    @rec_mcu.instr("1111 0000", syntax="HLT", cycles=1)
    def r_hlt(st):
        st.halt("done")

    rec_mcu.pseudo("LOOP {x}", "LOOP {x}")
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*depth exceeds 16"):
        isa.assemble(rec_mcu, "LOOP 1", filename="bad.asm")

    # Negative: ambiguity between pseudo and real instruction
    amb_mcu = _base_mcu("amb_pseudo")

    @amb_mcu.instr("1111 0000", syntax="HLT", cycles=1)
    def a_hlt(st):
        st.halt("done")

    amb_mcu.pseudo("HLT", "HLT")
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*ambiguous"):
        isa.assemble(amb_mcu, "HLT", filename="bad.asm")

    # Negative: invalid pseudo declaration
    bad_mcu = _base_mcu("bad_pseudo")

    @bad_mcu.instr("1111 0000", syntax="HLT", cycles=1)
    def b_hlt(st):
        st.halt("done")

    bad_mcu.pseudo("BAD {x}", "HLT {y}")
    with pytest.raises(isa.MCUDefinitionError):
        isa.Simulator(bad_mcu)


def test_dialect_numeric_literals_and_hash_const(tmp_path):
    mcu = _base_mcu()
    mcu.dialect(
        suffix_radix=True,
        prefix_radix=True,
        char_literals=True,
        allow_const_hash_prefix=True,
    )

    @mcu.instr("1111 0000", syntax="HLT", cycles=1)
    def hlt(st):
        st.halt("done")

    src = (
        "C1 EQU #10h\n"
        "C2 = #0bh\n"
        "C3 = #0B0h\n"
        ".if 0FFh == $FF && 1010b == %1010 && 77o == 0o77 && 'A' == 65\n"
        ".cell C1, C2, C3, 10d, 10 % %11, '\\n', '\\\\', '\\'', '\\x41'\n"
        ".endif\n"
        "HLT\n"
    )
    # Note: && requires conditional, let's check both && and numeric literals here!
    img = isa.assemble(mcu, src, filename="lit.asm")
    assert img.cells == {
        0: 16,
        1: 11,
        2: 0xB0,
        3: 10,
        4: 1,
        5: 10,
        6: 92,
        7: 39,
        8: 65,
        9: 0xF0,
    }

    bundle = tmp_path / "lit.isa.json"
    img.save(bundle)
    assert isa.Assembly.load(mcu, bundle).cells == img.cells

    # Opt-in check: disabled by default on plain MCU
    plain = _base_mcu("plain")

    @plain.instr("1111 0000", syntax="HLT", cycles=1)
    def p_hlt(st):
        st.halt("done")

    for bad in (".cell 10h", ".cell $10", ".cell %10", ".cell 'A'", "C EQU #1\nHLT"):
        with pytest.raises(isa.AssemblyError, match=r"plain\.asm:1:"):
            isa.assemble(plain, bad, filename="plain.asm")


def test_preprocessor_elsif_elif_logic_defined_comments_and_labels(tmp_path):
    mcu = _base_mcu()
    mcu.dialect(
        allow_double_eq_const=True,
        comment_prefixes=(";", "//"),
        char_literals=True,
    )

    @mcu.instr("0001 iiii", syntax="ADD {i}", cycles=1)
    def add(st, i):
        st.reg["v"] += i

    @mcu.instr("1111 0000", syntax="HLT", cycles=1)
    def hlt(st):
        st.halt("done")

    inc = tmp_path / "part;one.inc"
    inc.write_text("INC_VAL == 3 // included const\n.cell INC_VAL\n", encoding="utf-8")

    src = (
        "FLAG == 1 // double eq const\n"
        ".if(0)\n"
        ".cell 99\n"
        ".elsif(defined(FLAG) && (FLAG == 2 || FLAG == 1))\n"
        ".include 'part;one.inc' // comment after quoted include\n"
        ".elif(1)\n"
        ".cell 88\n"
        ".endif\n"
        "start:: // exported label\n"
        "next : ADD ';' & 0x0F ; char literal semicolon before comment\n"
        "tail :: HLT // space and double colon\n"
    )
    img = isa.assemble(
        mcu, src, filename=str(tmp_path / "main.asm"), include_paths=[tmp_path]
    )
    assert img.cells == {0: 3, 1: 0x1B, 2: 0xF0}
    assert img.symbols == {"start": 1, "next": 1, "tail": 2}
    assert img.constants == {"FLAG": 1, "INC_VAL": 3}

    # Unmatched apostrophe in comment/token must not swallow line comment
    assert isa.assemble(mcu, "ADD 1 ; AF' note\nHLT").cells == {0: 0x11, 1: 0xF0}

    # Bundle replay after deleting include file
    bundle = tmp_path / "pre.isa.json"
    img.save(bundle)
    inc.unlink()
    assert isa.Assembly.load(mcu, bundle).cells == img.cells

    # == const disabled by default
    plain = _base_mcu("plain")

    @plain.instr("1111 0000", syntax="HLT", cycles=1)
    def p_hlt(st):
        st.halt("done")

    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:"):
        isa.assemble(plain, "A == 1\nHLT", filename="bad.asm")

    with pytest.raises(isa.MCUDefinitionError):
        isa.AssemblerDialect(comment_prefixes=("bad prefix",))
    with pytest.raises(isa.MCUDefinitionError):
        isa.AssemblerDialect(comment_prefixes=("'",))


def test_set_reassignment_dotless_directives_and_encodings(tmp_path):
    mcu = _base_mcu()
    mcu.dialect(
        allow_dotless_directives=True,
        source_encodings=("utf-8-sig", "cp950"),
    )

    @mcu.instr("0001 iiii", syntax="ADD {i}", cycles=1)
    def add(st, i):
        st.reg["v"] += i

    @mcu.instr("1111 0000", syntax="HLT", cycles=1)
    def hlt(st):
        st.halt("done")

    inc_path = tmp_path / "cp950.inc"
    inc_path.write_bytes("; 繁體中文 Big5 註解\n.set STEP, 2\nDB STEP\n".encode("cp950"))

    main_path = tmp_path / "main.asm"
    main_text = (
        "; 繁體中文主檔註解\n"
        "ORG 2\n"
        'INCLUDE "cp950.inc"\n'
        "IF defined(STEP) && STEP == 2\n"
        "STEP SET STEP + 3\n"
        "ELSIF 1\n"
        "DB 99\n"
        "ELSE\n"
        "DB 77\n"
        "ENDIF\n"
        "else: ADD STEP\n"
        "org : HLT\n"
    )
    main_path.write_bytes(main_text.encode("cp950"))

    img = _assemble_file(mcu, main_path)
    assert img.cells == {2: 2, 3: 0x15, 4: 0xF0}
    assert img.symbols == {"else": 3, "org": 4}
    assert img.constants == {"STEP": 5}

    bundle = tmp_path / "cp950.isa.json"
    img.save(bundle)
    inc_path.unlink()
    main_path.unlink()
    restored = isa.Assembly.load(mcu, bundle)
    assert restored.cells == img.cells

    # .set Pass 1/2 snapshot isolation across reassigned instructions
    snap_img = isa.assemble(mcu, ".set X, 1\nADD X\n.set X, 2\nADD X\nHLT")
    assert snap_img.cells == {0: 0x11, 1: 0x12, 2: 0xF0}
    assert snap_img.constants == {"X": 2}

    # .set cannot overwrite immutable EQU or label
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:2:.*duplicate"):
        isa.assemble(mcu, "C EQU 1\n.set C, 2\nHLT", filename="bad.asm")
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:2:.*duplicate"):
        isa.assemble(mcu, "L: HLT\nL SET 2", filename="bad.asm")
    # Immutable EQU cannot read mutable .set
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:2:"):
        isa.assemble(mcu, ".set S, 1\nC EQU S\nHLT", filename="bad.asm")

    with pytest.raises(isa.MCUDefinitionError):
        isa.AssemblerDialect(source_encodings=("no_such_codec_xyz",))


def test_slash_division_current_addr_low_high_and_data_directives(tmp_path):
    mcu = _base_mcu(size=64)
    mcu.dialect(
        allow_slash_division=True,
        current_addr_symbol="$",
        endian="little",
    )

    @mcu.instr("0001 iiii", syntax="ADD {i}", cycles=1)
    def add(st, i):
        st.reg["v"] += i

    @mcu.instr("1111 0000", syntax="HLT", cycles=1)
    def hlt(st):
        st.halt("done")

    src = (
        "START:\n"
        ".byte \"OK\", 0\n"
        "LEN EQU $ - START\n"
        ".align 4, 0xAA\n"
        ".word 0x1234\n"
        ".cell low(TARGET), high(TARGET), (7 / 2), (-7 / 2) & 0xFF, (-7 // 2) & 0xFF\n"
        ".org 0x30\n"
        "TARGET: HLT\n"
    )
    img = isa.assemble(mcu, src, filename="expr.asm")
    assert img.cells == {
        0: ord("O"),
        1: ord("K"),
        2: 0,
        3: 0xAA,  # aligned from 3 to 4
        4: 0x34,  # .word 0x1234 little-endian
        5: 0x12,
        6: 0x30,  # low(0x0030)
        7: 0x00,  # high(0x0030)
        8: 3,  # 7 / 2
        9: 0xFD,  # -7 / 2 == -3 -> & 0xFF = 253
        10: 0xFC,  # -7 // 2 == -4 -> & 0xFF = 252
        0x30: 0xF0,
    }
    assert img.constants == {"LEN": 3}

    # Test "." as current_addr_symbol with dotted operand name
    mcu_dot = _base_mcu("dot")
    mcu_dot.dialect(current_addr_symbol=".")

    @mcu_dot.instr(
        "0001 rrrr",
        syntax="REG {r}",
        cycles=1,
        operands={"r": isa.Operand(names={"r0.3": 3})},
    )
    def reg_op(st, r):
        st.reg["v"] = r

    @mcu_dot.instr("1111 0000", syntax="HLT", cycles=1)
    def dot_hlt(st):
        st.halt("done")

    dot_img = isa.assemble(mcu_dot, "REG r0.3\n.cell . + 2\nHLT")
    assert dot_img.cells == {0: 0x13, 1: 3, 2: 0xF0}

    # Negative checks
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*division by zero"):
        isa.assemble(mcu, ".cell 1 / 0", filename="bad.asm")
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*non-ASCII"):
        isa.assemble(mcu, '.db "中文"', filename="bad.asm")
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*alignment"):
        isa.assemble(mcu, ".align 0", filename="bad.asm")
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*range"):
        isa.assemble(mcu, ".align 1, 256\nHLT", filename="bad.asm")
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*layout"):
        isa.assemble(mcu, ".org LATER\nLATER EQU $\nHLT", filename="bad.asm")


def test_mcu_defaults_and_cli_overrides(tmp_path, capsys):
    mcu_path = tmp_path / "mcu_def.py"
    mcu_path.write_text(
        """from rpkbin.isasim import MCU

mcu = MCU("defaults_demo")
mcu.space("prog", cell_bits=8, size=32, access="ro", reset_state="uninitialized", init=0, is_program=True)
mcu.reg("pc", bits=8, reset=0, is_pc=True)
mcu.reg("v", bits=8, reset=0)
for p in ("on_undefined_opcode", "on_out_of_range", "on_write_to_readonly", "on_uninitialized_read"):
    getattr(mcu, p)("stop")

mcu.dialect(endian="little", case_sensitive_names=False, source_encodings=("utf-8-sig", "cp950"))

@mcu.instr("0001 iiii", syntax="ADD {i}", cycles=1)
def add(st, i):
    st.reg["v"] = i

@mcu.instr("1111 0000", syntax="HLT", cycles=1)
def hlt(st):
    st.halt("done")
""",
        encoding="utf-8",
    )
    mcu = isa.load_mcu(mcu_path)
    src = tmp_path / "prog.asm"
    src.write_bytes("Start: ADD val\nVal EQU 4\n.dw 0x1234\nHLT\n".encode("cp950"))

    # Default assemble uses MCU endian="little" and case_sensitive_names=False
    img = _assemble_file(mcu, src)
    assert img.cells == {0: 0x14, 1: 0x34, 2: 0x12, 3: 0xF0}

    # Explicit override back to case-sensitive fails on Val vs val
    with pytest.raises(isa.AssemblyError, match="unknown name"):
        isa.assemble(mcu, src.read_text(encoding="cp950"), case_sensitive_names=True)

    # Assembly.from_external inherits MCU case_sensitive_names=False when omitted
    ext = isa.Assembly.from_external(
        mcu,
        cells={0: 0xF0},
        sources={"m.asm": "HLT\n"},
        main_key="m.asm",
        symbols={"Main": 0},
        constants={"K": 1},
    )
    assert ext._case_sensitive_names is False
    with pytest.raises(isa.AssemblyError, match="duplicate"):
        isa.Assembly.from_external(
            mcu,
            cells={0: 0xF0},
            sources={"m.asm": "HLT\n"},
            main_key="m.asm",
            symbols={"Main": 0, "main": 0},
        )

    # CLI assemble uses MCU defaults when omitted
    out = tmp_path / "out.isa.json"
    assert cli_main(["assemble", str(mcu_path), str(src), "-o", str(out)]) == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["options"]["endian"] == "little"
    assert payload["options"]["case_sensitive_names"] is False

    # CLI --case-sensitive overrides MCU default and fails on val/Val mismatch
    assert (
        cli_main(["assemble", str(mcu_path), str(src), "--case-sensitive", "-o", str(tmp_path / "x.isa.json")])
        == 2
    )
    assert "unknown name" in capsys.readouterr().err

    # CLI rejects combining --case-sensitive and --case-insensitive
    with pytest.raises(SystemExit) as exc:
        cli_main(["assemble", str(mcu_path), str(src), "--case-sensitive", "--case-insensitive"])
    assert exc.value.code == 2

    # CLI rejects --case-sensitive on image input
    with pytest.raises(SystemExit) as exc2:
        cli_main(["run", str(mcu_path), str(out), "--max-steps", "4", "--case-sensitive"])
    assert exc2.value.code == 2


def test_isa_hash_changes_for_every_new_declaration_field():
    def build(**kwargs):
        m = _base_mcu()
        if "dialect" in kwargs:
            m.dialect(**kwargs["dialect"])
        op = kwargs.get("operand", isa.Operand())
        syn = kwargs.get("syntax", "OP {a}")

        @m.instr("0001 aaaa", syntax=syn, cycles=1, operands={"a": op})
        def op_fn(st, a):
            pass

        if "pseudo" in kwargs:
            m.pseudo(*kwargs["pseudo"])
        m._validate()
        return _isa_hash(m)

    base = build()
    assert build(syntax=("OP {a}", "ALT {a}")) != base
    assert build(operand=isa.Operand(scale=2)) != base
    assert build(operand=isa.Operand(bias=1)) != base
    assert build(pseudo=("Z", "OP 0")) != base
    assert build(dialect={"suffix_radix": True}) != base
    assert build(dialect={"suffix_radix": True, "allow_alpha_leading_hex": True}) != build(
        dialect={"suffix_radix": True}
    )
    assert build(dialect={"prefix_radix": True}) != base
    assert build(dialect={"char_literals": True}) != base
    assert build(dialect={"allow_const_hash_prefix": True}) != base
    assert build(dialect={"allow_double_eq_const": True}) != base
    assert build(dialect={"allow_dotless_directives": True}) != base
    assert build(dialect={"allow_slash_division": True}) != base
    assert build(dialect={"current_addr_symbol": "$"}) != base
    assert build(dialect={"comment_prefixes": (";", "//")}) != base
    assert build(dialect={"source_encodings": ("utf-8-sig", "cp950")}) != base
    assert build(dialect={"endian": "little"}) != base
    assert build(dialect={"case_sensitive_names": False}) != base
    assert build(dialect={"noop_directives": ("section",)}) != base
    assert build(dialect={"undefined_if_as_zero": True}) != base
    # Default new fields keep legacy dialect hashes identical.
    assert build(dialect={"suffix_radix": True}) == build(
        dialect={
            "suffix_radix": True,
            "noop_directives": (),
            "undefined_if_as_zero": False,
        }
    )


def test_alpha_leading_hex_and_single_quoted_db_strings(tmp_path):
    with pytest.raises(isa.MCUDefinitionError, match="suffix_radix=True"):
        isa.AssemblerDialect(allow_alpha_leading_hex=True)

    mcu = _base_mcu(cell_bits=16, size=256)
    mcu.reg("a", bits=8, reset=0)
    mcu.dialect(
        suffix_radix=True,
        allow_alpha_leading_hex=True,
        allow_const_hash_prefix=True,
        char_literals=True,
    )

    @mcu.instr(
        "0001 000 r iiiiiiii",
        syntax="MOV {r}, #{i}",
        cycles=1,
        operands={"r": isa.Operand(names={"ah": 0, "al": 1})},
    )
    def mov(st, r, i):
        st.reg["v" if r else "a"] = i & 0xFF

    @mcu.instr("1111 0000 0000 0000", syntax="HLT", cycles=1)
    def hlt(st):
        st.halt("done")

    src = (
        "C1 EQU #FFh\n"
        "C2 EQU #ffh\n"
        "C3 = 0xFF\n"
        ".if FFh == 0xFF && C1 == ffh && low(DEADh) == ADh && high(DEADh) == DEh\n"
        "MOV ah, #FFh\n"
        "MOV ah, #ffh\n"
        "MOV al, #0xFF\n"
        "MOV al, #0FFh\n"
        ".endif\n"
        ".cell ffh, DEADh\n"
        "HLT\n"
    )
    img = isa.assemble(mcu, src, filename="hex.asm")
    assert img.cells == {
        0: 0x10FF,
        1: 0x10FF,
        2: 0x11FF,
        3: 0x11FF,
        4: 0xFF,
        5: 0xDEAD,
        6: 0xF000,
    }
    bundle = tmp_path / "hex.isa.json"
    img.save(bundle)
    assert isa.Assembly.load(mcu, bundle).cells == img.cells

    # Symbol names colliding with alpha-leading hex syntax must fail deterministically.
    for bad_sym in (
        "FFh:\nHLT",
        "ffh EQU 1\nHLT",
        ".set ah, 1\nHLT",
        ".ifdef F0h\n.endif\nHLT",
    ):
        with pytest.raises(isa.AssemblyError, match="conflicts with alpha-leading hex"):
            isa.assemble(mcu, bad_sym, filename="bad_sym.asm")
    with pytest.raises(isa.AssemblyError, match="conflicts with alpha-leading hex"):
        isa.assemble(mcu, "HLT", defines={"ah": 1}, filename="bad_def.asm")

    # Single-quoted ASCII strings in .db / .byte alongside numeric & char expressions
    m8 = _base_mcu(size=64)
    m8.dialect(suffix_radix=True, allow_alpha_leading_hex=True, char_literals=True)

    @m8.instr("1111 0000", syntax="HLT", cycles=1)
    def hlt8(st):
        st.halt("done")

    db_img = isa.assemble(
        m8,
        ".db 'OK', 0, 'a;b', 'c,d', 'B' - 'A', 'A' + 'B', FFh, ffh, 0xFF\nHLT\n",
    )
    assert db_img.cells == {
        0: ord("O"),
        1: ord("K"),
        2: 0,
        3: ord("a"),
        4: ord(";"),
        5: ord("b"),
        6: ord("c"),
        7: ord(","),
        8: ord("d"),
        9: 1,
        10: (ord("A") + ord("B")) & 0xFF,
        11: 0xFF,
        12: 0xFF,
        13: 0xFF,
        14: 0xF0,
    }


def test_audit_regressions_pseudo_conditions_radix_comments_and_events():
    # 1. 1-to-N pseudo preserves statement start address for $ across Pass 1 and Pass 2
    m1 = _base_mcu(cell_bits=12, size=512)
    m1.dialect(current_addr_symbol="$")

    @m1.instr("0001 iiiiiiii", syntax="LDI {i}", cycles=1)
    def ldi(st, i):
        st.reg["v"] = i

    @m1.instr(
        "0010 iiiiiiii",
        syntax="LDIR {i}",
        cycles=1,
        operands={"i": isa.Operand(range=(0, 255))},
    )
    def ldir(st, i):
        st.reg["v"] = i

    @m1.instr("0011 0000 0000", syntax="HLT", cycles=1)
    def hlt1(st):
        st.halt("done")

    m1.pseudo("PAIR {x}", ("LDI {x}", "LDI {x}"))
    m1.pseudo("LD16 {x}", ("LDI low({x})", "LDIR high({x})"))
    m1.pseudo(
        "SKIP_PSEUDO {x}",
        "HLT",
        operands={"x": isa.Operand(ignored=True)},
    )
    img1 = isa.assemble(m1, ".org 0x0FF\nPAIR $\nLD16 $\nSKIP_PSEUDO 1 + 2\n")
    assert img1.cells == {
        0x0FF: 0x1FF,
        0x100: 0x1FF,
        0x101: 0x101,
        0x102: 0x201,
        0x103: 0x300,
    }
    with pytest.raises(isa.AssemblyError):
        isa.assemble(m1, "SKIP_PSEUDO !@#", filename="bad.asm")

    # 2. Short-circuit && / || with defined(), defined(not), 0b / 0o suffix, rejected $0x10/%0b101, and apostrophe comments
    m2 = _base_mcu(size=32)
    m2.dialect(suffix_radix=True, prefix_radix=True, char_literals=True)

    @m2.instr("0001 iiii", syntax="ADD {i}", cycles=1)
    def add2(st, i):
        st.reg["v"] = i

    @m2.instr(
        "0010 0000",
        syntax="INC {reg}",
        cycles=1,
        operands={"reg": isa.Operand(fixed=0, names={"A": 0})},
    )
    def inc_a(st):
        st.reg["v"] += 1

    @m2.instr("1111 0000", syntax="HLT", cycles=1)
    def hlt2(st):
        st.halt("done")

    cond_src = (
        ".if defined(UNDEF) && UNDEF == 1\n"
        ".cell 99\n"
        ".elsif !defined(UNDEF) || 1 // 0\n"
        ".cell 0b, 0o\n"
        ".endif\n"
        ".if defined(not)\n"
        "INC A ; EX AF, AF' ; don't\n"
        ".endif\n"
        "ADD 1 ; LD A, (HL)' ; don't\n"
        ".space 27\n"
        ".align 16\n"
        ".align 4\n"
        ".space 0\n"
        '.db ""\n'
    )
    img2 = isa.assemble(m2, cond_src, defines={"not": 1})
    assert img2.cells == {0: 0, 1: 0, 2: 0x20, 3: 0x11, **{i: 0 for i in range(4, 32)}}

    # Zero-width named operand formats canonically in Event.text (matching disassemble)
    sim2 = isa.Simulator(m2)
    sim2.load_cells("prog", {0: 0x20, 1: 0xF0})
    events: list[isa.Event] = []
    sim2.subscribe(events.append)
    sim2.step()
    assert sim2.disassemble(0)[0][1] == "INC A"
    assert events[0].text == "INC A"

    # Malformed prefix literals must fail cleanly
    for bad_num in (".cell $0x10", ".cell %0b101"):
        with pytest.raises(isa.AssemblyError):
            isa.assemble(m2, bad_num)

    # Zero-width suffix 0b / 0o still invalid when suffix_radix=False
    plain = _base_mcu("plain2")

    @plain.instr("1111 0000", syntax="HLT", cycles=1)
    def p_hlt(st):
        st.halt("done")

    for bad_zero in (".cell 0b", ".cell 0o"):
        with pytest.raises(isa.AssemblyError):
            isa.assemble(plain, bad_zero)


def test_mnemonic_bucket_and_decode_decision_tree():
    m = _base_mcu("large_isa", cell_bits=12, size=128)

    for opc in range(60):
        pat = f"{opc:06b} iiiiii"

        def _register_op(code):
            @m.instr(pat, syntax=f"OP_{code} {{i}}", name=f"op_{code}", cycles=1)
            def _op(st, i):
                st.reg["v"] = (code << 6) | i

        _register_op(opc)

    @m.instr("111100 iiiiii", syntax="GEN {i}", name="gen", cycles=1)
    def gen_fn(st, i):
        st.reg["v"] = 0x1000 | i

    @m.instr(
        "111100 000001",
        syntax="SPEC",
        name="spec",
        cycles=1,
        overrides=("gen",),
    )
    def spec_fn(st):
        st.reg["v"] = 0x2222

    @m.instr("111101 000000 aaaaaaaaaaaa", syntax="WIDE {a}", name="wide", cycles=2)
    def wide_fn(st, a):
        st.reg["v"] = a

    @m.instr("111110 000001", syntax="MOV.W {i}", name="mov_w", cycles=1, operands={"i": isa.Operand(fixed=7)})
    def mov_w(st):
        st.reg["v"] = 0x777

    @m.instr("111110 000010", syntax="GLUE{i}", name="glue", cycles=1, operands={"i": isa.Operand(fixed=3)})
    def glue(st):
        st.reg["v"] = 0x333

    @m.instr("111111 000000", syntax="HLT", name="hlt", cycles=1)
    def hlt(st):
        st.halt("done")

    m.pseudo("PAIR {x}", ("OP_0 {x}", "OP_59 {x}"))

    m._validate()
    assert isinstance(m._decode_root, tuple)

    src = (
        "PAIR 5\n"
        "OP_37 12\n"
        "GEN 3\n"
        "SPEC\n"
        "WIDE 0xABC\n"
        "MOV.W 7\n"
        "GLUE3\n"
        "HLT\n"
    )
    img = isa.assemble(m, src, filename="big.asm")
    sim = isa.Simulator(m)
    sim.load_assembly(img)

    assert sim.disassemble(0, 8) == [
        (0, "OP_0 5", 1),
        (1, "OP_59 5", 1),
        (2, "OP_37 12", 1),
        (3, "GEN 3", 1),
        (4, "SPEC", 1),
        (5, "WIDE 2748", 2),
        (7, "MOV.W 7", 1),
        (8, "GLUE3", 1),
    ]
    assert sim.disassemble(9, 1) == [(9, "HLT", 1)]

    expected_v = [5, (59 << 6) | 5, (37 << 6) | 12, 0x1003, 0x2222, 0xABC, 0x777, 0x333]
    for want in expected_v:
        res = sim.step()
        assert res.stop_reason == "step_done"
        assert sim.read("v") == want
    res_end = sim.step()
    assert res_end.stop_reason == "halted"

    # Undefined opcode inside large tree still stops cleanly
    sim.reset()
    sim.load_cells("prog", {0: 0b111110_111111})
    assert sim.step().stop_reason == "undefined_opcode"


def test_noop_directives_whitelist_fail_closed_and_cache(tmp_path):
    # Normalization and validation
    d1 = isa.AssemblerDialect(noop_directives=[".SECTION", "Public"])
    d2 = isa.AssemblerDialect(noop_directives=("section", "public"))
    assert d1.noop_directives == ("section", "public")
    assert d1 == d2

    for bad in (
        "section",
        ("bad name",),
        ("..double",),
        ("123bad",),
        ("",),
        (".section", "SECTION"),
        ("org",),
        (".db",),
        (".if",),
        ("include",),
        ("equ",),
        (".set",),
    ):
        with pytest.raises(isa.MCUDefinitionError):
            isa.AssemblerDialect(noop_directives=bad)  # type: ignore[arg-type]  # reason: negative validation test for invalid noop_directives input

    mcu = _base_mcu(size=64)
    mcu.dialect(noop_directives=(".SECTION", "public", "end"))

    @mcu.instr("0001 iiii", syntax="ADD {i}", cycles=1)
    def add(st, i):
        st.reg["v"] += i

    @mcu.instr("1111 0000", syntax="HLT", cycles=1)
    def hlt(st):
        st.halt("done")

    inc = tmp_path / "part.inc"
    inc.write_text(".section rodata\nADD 2\n.public helper\n", encoding="utf-8")

    src = (
        '.SECTION code, "ax"\n'
        ".public main\n"
        "main: .section inner ; trailing comment\n"
        "ADD 1\n"
        '.include "part.inc"\n'
        ".end\n"
        "HLT\n"
    )
    img = isa.assemble(
        mcu, src, filename=str(tmp_path / "main.asm"), include_paths=[tmp_path]
    )
    assert img.cells == {0: 0x11, 1: 0x12, 2: 0xF0}
    assert img.symbols == {"main": 0}
    # Original line numbers preserved across skipped noop directives and includes
    assert [(r.addr, r.file, r.line) for r in img.records()] == [
        (0, str(tmp_path / "main.asm"), 4),
        (1, "part.inc", 2),
        (2, str(tmp_path / "main.asm"), 7),
    ]

    bundle = tmp_path / "noop.isa.json"
    img.save(bundle)
    inc.unlink()
    loaded = isa.Assembly.load(mcu, bundle)
    assert loaded.cells == img.cells

    # Non-whitelisted unknown directives and dotless directives (when disabled) still fail closed
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*unknown directive"):
        isa.assemble(mcu, ".bogus foo\nHLT", filename="bad.asm")
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*found 0"):
        isa.assemble(mcu, "section code\nHLT", filename="bad.asm")

    # Dotless noop directives enabled only when allow_dotless_directives=True
    mcu.dialect(allow_dotless_directives=True, noop_directives=("section", "public"))
    img_dotless = isa.assemble(
        mcu,
        "SECTION code\n.public main\nsection: ADD 3\npublic EQU 4\nADD public\nHLT\n",
        filename="dotless.asm",
    )
    assert img_dotless.cells == {0: 0x13, 1: 0x14, 2: 0xF0}
    assert img_dotless.symbols == {"section": 0}
    assert img_dotless.constants == {"public": 4}
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*unknown directive"):
        isa.assemble(mcu, ".other foo\nHLT", filename="bad.asm")

    # Cache invalidation & ISA hash change when mutating dialect.noop_directives
    prev_hash = img_dotless._isa_hash
    mcu.dialect(allow_dotless_directives=True, noop_directives=("section",))
    img_changed = isa.assemble(mcu, "SECTION code\nHLT\n")
    assert img_changed._isa_hash != prev_hash
    with pytest.raises(isa.AssemblyError, match="unknown directive"):
        isa.assemble(mcu, ".public main\nHLT\n")


def test_undefined_if_as_zero_strict_scope_and_bundle_roundtrip(tmp_path):
    with pytest.raises(isa.MCUDefinitionError):
        isa.AssemblerDialect(undefined_if_as_zero=1)  # type: ignore[arg-type]  # reason: negative validation test for non-bool undefined_if_as_zero

    mcu = _base_mcu(size=64)

    @mcu.instr("0001 iiii", syntax="ADD {i}", cycles=1)
    def add(st, i):
        st.reg["v"] += i

    @mcu.instr("1111 0000", syntax="HLT", cycles=1)
    def hlt(st):
        st.halt("done")

    cond_src = (
        ".if MISSING\n"
        "ADD 1\n"
        ".elif OTHER_MISSING\n"
        "ADD 2\n"
        ".elsif !UNDEF_A && UNDEF_B == 0 && low(UNDEF_C) == 0\n"
        "ADD 3\n"
        ".elseif 1\n"
        "ADD 4\n"
        ".endif\n"
        ".ifdef UNDEF_D\n"
        "ADD 5\n"
        ".endif\n"
        ".ifndef UNDEF_D\n"
        "ADD 6\n"
        ".endif\n"
        ".if defined(UNDEF_D)\n"
        "ADD 7\n"
        ".endif\n"
        ".if !defined(UNDEF_D) && (UNDEF_D + 2 == 2)\n"
        "ADD 8\n"
        ".endif\n"
        "HLT\n"
    )

    # Disabled by default: fails closed
    with pytest.raises(isa.AssemblyError, match=r"cond\.asm:1:.*unknown name"):
        isa.assemble(mcu, cond_src, filename="cond.asm")

    # Invalid override type fails cleanly
    with pytest.raises(isa.AssemblyError, match="expected bool"):
        isa.assemble(mcu, "HLT", undefined_if_as_zero=1)  # type: ignore[arg-type]  # reason: negative validation test for non-bool override

    # Opt-in via assemble() argument
    img = isa.assemble(mcu, cond_src, filename="cond.asm", undefined_if_as_zero=True)
    assert img.cells == {0: 0x13, 1: 0x16, 2: 0x18, 3: 0xF0}

    bundle = tmp_path / "undef_if.isa.json"
    img.save(bundle)
    payload = json.loads(bundle.read_text(encoding="utf-8"))
    assert payload["format"] == "isasim-assembly-2"
    assert payload["options"]["undefined_if_as_zero"] is True
    loaded = isa.Assembly.load(mcu, bundle)
    assert loaded.cells == img.cells
    sim = isa.Simulator(mcu)
    sim.load_assembly(loaded)
    assert sim.run(max_steps=10).stop_reason == "halted"

    # Tampered options rejected
    bad_bundle = tmp_path / "bad_opt.isa.json"
    bad_payload = dict(payload)
    bad_payload["options"] = {**payload["options"], "undefined_if_as_zero": 1}
    bad_bundle.write_text(json.dumps(bad_payload), encoding="utf-8")
    with pytest.raises(isa.LoadError):
        isa.Assembly.load(mcu, bad_bundle)

    extra_bundle = tmp_path / "extra_opt.isa.json"
    extra_payload = dict(payload)
    extra_payload["options"] = {**payload["options"], "unknown_opt": True}
    extra_bundle.write_text(json.dumps(extra_payload), encoding="utf-8")
    with pytest.raises(isa.LoadError):
        isa.Assembly.load(mcu, extra_bundle)

    # Strict scope: fail-closed everywhere outside .if / .elif / .elsif / .elseif
    for bad_src in (
        "ADD UNDEF\nHLT",
        ".cell UNDEF\nHLT",
        ".db UNDEF\nHLT",
        ".space UNDEF\nHLT",
        ".org UNDEF\nHLT",
        "C EQU UNDEF\nHLT",
        ".set S, UNDEF\nHLT",
        "C EQU UNDEF\n.if C\n.endif\nHLT",
        "LBL: HLT\n.if LBL\n.endif\n",
    ):
        with pytest.raises(isa.AssemblyError):
            isa.assemble(mcu, bad_src, undefined_if_as_zero=True)

    # Opt-in via AssemblerDialect and explicit override back to False
    mcu_d = _base_mcu("undef_dialect", size=64)
    mcu_d.dialect(undefined_if_as_zero=True)

    @mcu_d.instr("0001 iiii", syntax="ADD {i}", cycles=1)
    def add_d(st, i):
        st.reg["v"] += i

    @mcu_d.instr("1111 0000", syntax="HLT", cycles=1)
    def hlt_d(st):
        st.halt("done")

    img_d = isa.assemble(mcu_d, cond_src, filename="cond_d.asm")
    assert img_d.cells == img.cells
    with pytest.raises(isa.AssemblyError, match="unknown name"):
        isa.assemble(mcu_d, cond_src, filename="cond_d.asm", undefined_if_as_zero=False)

    # Explicit override to False over dialect True survives bundle save/load
    img_override = isa.assemble(
        mcu_d, "HLT\n", filename="ov.asm", undefined_if_as_zero=False
    )
    ov_bundle = tmp_path / "ov.isa.json"
    img_override.save(ov_bundle)
    ov_payload = json.loads(ov_bundle.read_text(encoding="utf-8"))
    assert ov_payload["format"] == "isasim-assembly-2"
    assert ov_payload["options"]["undefined_if_as_zero"] is False
    assert isa.Assembly.load(mcu_d, ov_bundle).cells == {0: 0xF0}


def test_syntax_disambiguation_deferred_range_and_pass1_audit():
    mcu = _base_mcu("disambig", cell_bits=16, size=256)
    mcu.dialect(allow_const_hash_prefix=True)

    # Two instructions with prefix overlap and NO range: syntax parsing disambiguates @# vs @
    @mcu.instr("0001 0000 aaaaaaaa", syntax="OP @{a}", cycles=1)
    def op_indirect(st, a):
        st.reg["v"] = a

    @mcu.instr("0010 0000 aaaaaaaa", syntax="OP @#{a}", cycles=1)
    def op_imm_indirect(st, a):
        st.reg["v"] = a

    # Single instruction with full-width range + multi-syntax aliases: defers range to Pass 2
    @mcu.instr(
        "0011 0000 aaaaaaaa",
        syntax=("JMP {a}", "GOTO {a}", "JMP  {a}"),
        cycles=1,
        operands={"a": isa.Operand(range=(0, 0xFF))},
    )
    def jmp(st, a):
        st.next_pc = a

    # Same-instruction alias with fixed zero-width + full-width range operand
    @mcu.instr(
        "0100 0000 aaaaaaaa",
        syntax=("LD {a}, 16", "LD {a}, {base}"),
        cycles=1,
        operands={"a": isa.Operand(range=(0, 0xFF)), "base": isa.Operand(fixed=16)},
    )
    def ld_base(st, a):
        st.reg["v"] = a

    # Narrow range on single candidate still fails cleanly in Pass 2 when label exceeds range
    @mcu.instr(
        "0101 0000 aaaaaaaa",
        syntax="SHORT {a}",
        cycles=1,
        operands={"a": isa.Operand(range=(0, 4))},
    )
    def short_op(st, a):
        st.reg["v"] = a

    # Multi-candidate range disambiguation still evaluates in Pass 1
    @mcu.instr(
        "0110 0000 0000 aaaa",
        syntax="BRANCH {a}",
        cycles=1,
        operands={"a": isa.Operand(range=(0, 15))},
    )
    def br_short(st, a):
        st.next_pc = a

    @mcu.instr(
        "0111 0000 0000 0000 aaaaaaaa aaaaaaaa",
        syntax="BRANCH {a}",
        cycles=2,
        operands={"a": isa.Operand(range=(16, 0xFF))},
    )
    def br_long(st, a):
        st.next_pc = a

    @mcu.instr("1111 0000 0000 0000", syntax="HLT", cycles=1)
    def hlt(st):
        st.halt("done")

    # Single-candidate pseudo with range defers to Pass 2 (allows forward label)
    mcu.pseudo(
        "CALL_P {t}",
        "JMP {t}",
        operands={"t": isa.Operand(range=(0, 0xFF))},
    )
    # Regression: pseudo with ignored + names unused in expansion must not crash Pass 2
    mcu.pseudo(
        "HINT_HLT {tag}",
        "HLT",
        operands={"tag": isa.Operand(ignored=True, names={"fast": 1, "slow": 2})},
    )

    src = (
        "OP @#0x12\n"
        "OP @0x34\n"
        "OP @#target\n"
        "OP @target\n"
        "JMP target\n"
        "LD target, 16\n"
        "CALL_P target\n"
        "BRANCH 5\n"
        "BRANCH 32\n"
        "HINT_HLT fast\n"
        "target: HLT\n"
    )
    img = isa.assemble(mcu, src, filename="disambig.asm")
    target_addr = img.symbols["target"]
    assert target_addr == 11
    assert img.cells == {
        0: 0x2012,
        1: 0x1034,
        2: 0x2000 | target_addr,
        3: 0x1000 | target_addr,
        4: 0x3000 | target_addr,
        5: 0x4000 | target_addr,
        6: 0x3000 | target_addr,
        7: 0x6005,
        8: 0x7000,
        9: 32,
        10: 0xF000,
        11: 0xF000,
    }

    # Deferred range still rejects out-of-range label in Pass 2
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*outside range 0\.\.4"):
        isa.assemble(mcu, "SHORT far\n.org 10\nfar: HLT", filename="bad.asm")

    # Deferred pseudo range rejects out-of-range label in Pass 2
    mcu_pr = _base_mcu("pseudo_range", cell_bits=16, size=64)

    @mcu_pr.instr("0001 0000 aaaaaaaa", syntax="JMP {a}", cycles=1)
    def pr_jmp(st, a):
        st.next_pc = a

    @mcu_pr.instr("1111 0000 0000 0000", syntax="HLT", cycles=1)
    def pr_hlt(st):
        st.halt("done")

    mcu_pr.pseudo("PJMP {t}", "JMP {t}", operands={"t": isa.Operand(range=(0, 3))})
    assert isa.assemble(mcu_pr, "PJMP ok\nok: HLT").cells == {0: 0x1001, 1: 0xF000}
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*outside range 0\.\.3"):
        isa.assemble(mcu_pr, "PJMP far\n.org 8\nfar: HLT", filename="bad.asm")

    # Multi-candidate range disambiguation still rejects label without external_symbols
    with pytest.raises(isa.AssemblyError, match=r"bad\.asm:1:.*label"):
        isa.assemble(mcu, "BRANCH target\ntarget: HLT", filename="bad.asm")


def test_external_symbols_priority_layout_fallback_validation_and_bundle(tmp_path):
    mcu = _base_mcu("ext_sym", cell_bits=16, size=256)

    @mcu.instr(
        "0001 0000 0000 aaaa",
        syntax="JUMP {a}",
        cycles=1,
        operands={"a": isa.Operand(range=(0, 15))},
    )
    def jump_short(st, a):
        st.next_pc = a

    @mcu.instr(
        "0010 0000 0000 0000 aaaaaaaa aaaaaaaa",
        syntax="JUMP {a}",
        cycles=2,
        operands={"a": isa.Operand(range=(16, 0xFF))},
    )
    def jump_long(st, a):
        st.next_pc = a

    @mcu.instr("0011 0000 aaaaaaaa", syntax="LOAD {a}", cycles=1)
    def load_op(st, a):
        st.reg["v"] = a

    @mcu.instr("1111 0000 0000 0000", syntax="HLT", cycles=1)
    def hlt(st):
        st.halt("done")

    # Priority: defines, local label, local EQU, local .set all override external_symbols without duplicate error
    src = (
        "LOCAL_EQU EQU 0x22\n"
        ".set LOCAL_SET, 0x33\n"
        "LOAD DEF_SYM\n"
        "LOAD LOCAL_EQU\n"
        "LOAD LOCAL_SET\n"
        "LOAD LOCAL_LBL\n"
        "LOAD EXT_ONLY\n"
        "LOCAL_LBL: HLT\n"
    )
    ext = {
        "DEF_SYM": 0x99,
        "LOCAL_EQU": 0x98,
        "LOCAL_SET": 0x97,
        "LOCAL_LBL": 0x96,
        "EXT_ONLY": 0x44,
    }
    img = isa.assemble(
        mcu,
        src,
        filename="prio.asm",
        defines={"DEF_SYM": 0x11},
        external_symbols=ext,
    )
    assert img.cells == {
        0: 0x3011,
        1: 0x3022,
        2: 0x3033,
        3: 0x3005,  # LOCAL_LBL at addr 5 overrides external_symbols["LOCAL_LBL"]=0x96
        4: 0x3044,  # EXT_ONLY falls back to external_symbols
        5: 0xF000,
    }
    # external_symbols must not leak into Assembly.symbols or Assembly.constants
    assert img.symbols == {"LOCAL_LBL": 5}
    assert img.constants == {"DEF_SYM": 0x11, "LOCAL_EQU": 0x22, "LOCAL_SET": 0x33}

    # Bundle save / load / Simulator.load_assembly round-trip
    bundle = tmp_path / "ext.isa.json"
    img.save(bundle)
    payload = json.loads(bundle.read_text(encoding="utf-8"))
    assert payload["format"] == "isasim-assembly-2"
    assert payload["options"]["external_symbols"] == ext
    loaded = isa.Assembly.load(mcu, bundle)
    assert loaded.cells == img.cells
    sim = isa.Simulator(mcu)
    sim.load_assembly(loaded)
    assert sim.run(max_steps=10).stop_reason == "halted"

    # Case-insensitive fallback lookup
    img_ci = isa.assemble(
        mcu,
        "LOAD ext_only\nHLT\n",
        case_sensitive_names=False,
        external_symbols={"EXT_ONLY": 0x55},
    )
    assert img_ci.cells == {0: 0x3055, 1: 0xF000}
    with pytest.raises(isa.AssemblyError, match="unknown name"):
        isa.assemble(
            mcu,
            "LOAD ext_only\nHLT\n",
            case_sensitive_names=True,
            external_symbols={"EXT_ONLY": 0x55},
        )

    # Layout expressions (without_labels=True): .space, .align, multi-candidate range fallback
    layout_src = (
        ".space PAD_LBL\n"
        "JUMP TARGET\n"
        ".org 0x20\n"
        "PAD_LBL: HLT\n"
        "TARGET: HLT\n"
    )
    with pytest.raises(isa.AssemblyError, match="label"):
        isa.assemble(mcu, layout_src, filename="nolayout.asm")
    layout_img = isa.assemble(
        mcu,
        layout_src,
        filename="layout.asm",
        external_symbols={"PAD_LBL": 2, "TARGET": 0x18},
    )
    # Pass 1 picked jump_long via external TARGET=0x18, Pass 2 encoded TRUE local TARGET=0x21!
    assert layout_img.symbols == {"PAD_LBL": 0x20, "TARGET": 0x21}
    assert layout_img.cells[0] == 0
    assert layout_img.cells[1] == 0
    assert layout_img.cells[2] == 0x2000
    assert layout_img.cells[3] == 0x21

    # If external_symbols estimate picked long form but true local label is out of range, Pass 2 fails closed
    with pytest.raises(isa.AssemblyError, match=r"stale\.asm:1:.*outside range 16\.\.255"):
        isa.assemble(
            mcu,
            "JUMP TARGET\nTARGET: HLT\n",
            filename="stale.asm",
            external_symbols={"TARGET": 0x20},
        )

    # Pass 1 .org using EQU referencing forward local label must not pollute Pass 2 constant cache
    org_src = (
        "OFFSET EQU LATER + 2\n"
        ".org OFFSET\n"
        "LATER: LOAD OFFSET\n"
        "HLT\n"
    )
    org_img = isa.assemble(mcu, org_src, external_symbols={"LATER": 4})
    assert org_img.symbols == {"LATER": 6}
    assert org_img.constants == {"OFFSET": 8}
    assert org_img.cells == {6: 0x3008, 7: 0xF000}

    # Preprocessor conditionals do NOT treat external_symbols as macros
    with pytest.raises(isa.AssemblyError, match="unknown name"):
        isa.assemble(mcu, ".if EXT_ONLY\nHLT\n.endif\n", external_symbols={"EXT_ONLY": 1})
    pre_img = isa.assemble(
        mcu,
        ".ifdef EXT_ONLY\nLOAD 1\n.else\nLOAD EXT_ONLY\n.endif\nHLT\n",
        external_symbols={"EXT_ONLY": 7},
    )
    assert pre_img.cells == {0: 0x3007, 1: 0xF000}

    # Validation errors on external_symbols
    for bad_ext in (
        [("A", 1)],
        {"A": True},
        {"A": False},
        {"A": "1"},
        {"A": 1.5},
        {"1BAD": 1},
        {"bad key": 1},
        {123: 1},
    ):
        with pytest.raises(isa.AssemblyError):
            isa.assemble(mcu, "HLT", external_symbols=bad_ext)  # type: ignore[arg-type]  # reason: negative validation test for invalid external_symbols entries

    with pytest.raises(isa.AssemblyError, match="duplicate external symbol"):
        isa.assemble(
            mcu,
            "HLT",
            case_sensitive_names=False,
            external_symbols={"Foo": 1, "foo": 2},
        )

    mcu_hex = _base_mcu("ext_hex", cell_bits=16, size=32)
    mcu_hex.dialect(suffix_radix=True, allow_alpha_leading_hex=True)

    @mcu_hex.instr("1111 0000 0000 0000", syntax="HLT", cycles=1)
    def hlt_hex(st):
        st.halt("done")

    with pytest.raises(isa.AssemblyError, match="conflicts with alpha-leading hex"):
        isa.assemble(mcu_hex, "HLT", external_symbols={"FFh": 1})


def test_hash_prefix_in_expressions_and_directives():
    def _make_mcu(*, allow_hash: bool) -> isa.MCU:
        m = _base_mcu(f"hash_expr_{int(allow_hash)}", cell_bits=8, size=64)
        m.dialect(
            allow_const_hash_prefix=allow_hash,
            current_addr_symbol=".",
            char_literals=True,
            endian="little",
        )

        @m.instr("0001 0000 xxxxxxxx", syntax="OP dp, #{x}", cycles=1)
        def op_imm(st, x):
            st.reg["v"] = x

        @m.instr("0010 0000 aaaaaaaa", syntax="LD r0, {a}", cycles=1)
        def ld_dir(st, a):
            st.reg["v"] = a

        @m.instr("0011 0000 iiiiiiii", syntax="LD r0, #{i}", cycles=1)
        def ld_imm(st, i):
            st.reg["v"] = i

        @m.instr("1111 0000", syntax="HLT", cycles=1)
        def hlt(st):
            st.halt("done")

        return m

    mcu_on = _make_mcu(allow_hash=True)
    src = (
        "label:\n"
        "HLT\n"
        "NAME = (#. - label)\n"
        "SUM = (#0x10 + #0x20)\n"
        "NEG EQU #-10\n"
        "CHR = #'A'\n"
        "IND EQU #0x15\n"
        ".if #1 == 1 && (#0x10 + #0x20) == 0x30\n"
        ".db #0x12, #0x34\n"
        ".dw #0x1234\n"
        ".cell #0x55\n"
        ".endif\n"
        "OP dp, #(#. - label)\n"
        "LD r0, #0x10 + #0x20\n"
        "LD r0, IND\n"
        ".org #0x20\n"
        ".space #2, #0xAA\n"
        ".align #4, #0xBB\n"
    )
    img = isa.assemble(mcu_on, src, filename="hash_on.asm")
    assert img.constants == {
        "NAME": 1,
        "SUM": 0x30,
        "NEG": -10,
        "CHR": ord("A"),
        "IND": 0x15,
    }
    assert img.cells == {
        0: 0xF0,
        1: 0x12,
        2: 0x34,
        3: 0x34,
        4: 0x12,
        5: 0x55,
        6: 0x10,
        7: 6,
        8: 0x30,
        9: 0x30,
        10: 0x20,
        11: 0x15,
        0x20: 0xAA,
        0x21: 0xAA,
        0x22: 0xBB,
        0x23: 0xBB,
    }

    # Invalid # forms must still fail closed when allow_const_hash_prefix=True
    for bad in (
        "NAME = #\nHLT\n",
        "NAME = ##10\nHLT\n",
        "NAME = # #10\nHLT\n",
        "C EQU ##10\nHLT\n",
        ".db #\nHLT\n",
        "NAME = (#)\nHLT\n",
        "NAME = 1 # 2\nHLT\n",
        ".if defined(#FOO)\nHLT\n.endif\n",
        ".ifdef #FOO\nHLT\n.endif\n",
        "OP dp, ##10\nHLT\n",
    ):
        with pytest.raises(isa.AssemblyError):
            isa.assemble(mcu_on, bad, filename="hash_bad.asm")

    # When allow_const_hash_prefix=False, all # expression/directive forms must fail
    mcu_off = _make_mcu(allow_hash=False)
    for denied in (
        "label:\nHLT\nNAME = (#. - label)\n",
        "NAME = (#0x10 + #0x20)\nHLT\n",
        "C EQU #0x10\nHLT\n",
        ".db #0x12\nHLT\n",
        ".dw #0x1234\nHLT\n",
        "label:\nOP dp, #(#. - label)\nHLT\n",
    ):
        with pytest.raises(isa.AssemblyError):
            isa.assemble(mcu_off, denied, filename="hash_off.asm")


def test_hash_prefix_preserves_instruction_disambiguation():
    mcu = _base_mcu("hash_disambig", cell_bits=16, size=64)
    mcu.dialect(allow_const_hash_prefix=True, current_addr_symbol=".")

    @mcu.instr("0001 0000 aaaaaaaa", syntax="OP @{a}", name="op_ind", cycles=1)
    def op_ind(st, a):
        st.reg["v"] = a

    @mcu.instr("0010 0000 aaaaaaaa", syntax="OP @#{a}", name="op_imm_ind", cycles=1)
    def op_imm_ind(st, a):
        st.reg["v"] = a

    @mcu.instr("0011 wwww vvvvvvvv", syntax="SET {w}, {v}", name="set_dir", cycles=1)
    def set_dir(st, w, v):
        st.reg["v"] = (w << 8) | v

    @mcu.instr("0100 wwww vvvvvvvv", syntax="SET #{w}, #{v}", name="set_imm", cycles=1)
    def set_imm(st, w, v):
        st.reg["v"] = (w << 8) | v

    @mcu.instr("0101 0000 aaaaaaaa", syntax="LD r0, {a}", name="ld_dir", cycles=1)
    def ld_dir(st, a):
        st.reg["v"] = a

    @mcu.instr("0110 0000 iiiiiiii", syntax="LD r0, #{i}", name="ld_imm", cycles=1)
    def ld_imm(st, i):
        st.reg["v"] = i

    @mcu.instr(
        "0111 0000 aaaaaaaa",
        syntax=("ALIAS @{a}", "ALIAS @#{a}"),
        name="alias_op",
        cycles=1,
    )
    def alias_op(st, a):
        st.reg["v"] = a

    @mcu.instr(
        "1000 wwww vvvvvvvv",
        syntax=("MSET {w}, {v}", "MSET #{w}, #{v}"),
        name="mset_op",
        cycles=1,
    )
    def mset_op(st, w, v):
        st.reg["v"] = (w << 8) | v

    @mcu.instr("1111 0000 0000 0000", syntax="HLT", cycles=1)
    def hlt(st):
        st.halt("done")

    mcu.pseudo("PS {x}", "LD r0, {x}", operands={"x": isa.Operand(range=(0, 255))})
    mcu.pseudo("PS #{x}", "LD r0, #{x}", operands={"x": isa.Operand(range=(0, 255))})

    src = (
        "start:\n"
        "C EQU #0x15\n"
        "OP @0x12\n"
        "OP @#0x12\n"
        "OP @#(#. - start)\n"
        "SET 1, 2\n"
        "SET #1, #2\n"
        "SET #(#1 + #1), #(#2 + #1)\n"
        "LD r0, 0x10\n"
        "LD r0, #0x10\n"
        "LD r0, (#0x10 + #0x20)\n"
        "LD r0, C\n"
        "ALIAS @0x34\n"
        "ALIAS @#0x34\n"
        "ALIAS @#(#. - start)\n"
        "MSET 3, 4\n"
        "MSET #3, #4\n"
        "PS 0x05\n"
        "PS #0x05\n"
        "HLT\n"
    )
    img = isa.assemble(mcu, src, filename="disambig.asm")
    assert img.cells == {
        0: 0x1012,
        1: 0x2012,
        2: 0x2002,
        3: 0x3102,
        4: 0x4102,
        5: 0x4203,
        6: 0x5010,
        7: 0x6010,
        8: 0x5030,
        9: 0x5015,
        10: 0x7034,
        11: 0x7034,
        12: 0x700C,
        13: 0x8304,
        14: 0x8304,
        15: 0x5005,
        16: 0x6005,
        17: 0xF000,
    }

    # Mixed or double-# instruction operands must fail closed
    for bad in (
        "SET #1, 2\n",
        "SET 1, #2\n",
        "MSET #3, 4\n",
        "ALIAS @##0x34\n",
        "LD r0, ##0x10\n",
        "OP @##0x12\n",
        "PS ##0x05\n",
    ):
        with pytest.raises(isa.AssemblyError):
            isa.assemble(mcu, bad, filename="disambig_bad.asm")
