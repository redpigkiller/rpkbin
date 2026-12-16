"""Hardware flag probing, enumerative superoptimization, and rewrite rule synthesis."""

import itertools
import random

from .errors import TargetError
from .expand import MInstr
from .formcheck import (
    _argument,
    _boundary_inputs,
    _encode,
    _fresh,
    _native,
    _samples,
    _snapshot,
    _step,
)
from .opsem import _MSB0_FLAGS, evaluate, flag_value
from .target import I, R, RewriteRule, _width

_SKIP_PROBE_OPS = frozenset(("jmp", "br", "br_cmp", "br_bit", "br_dec", "call", "ret", "push", "pop"))
_SYNTH_OPS = frozenset(("mov", "const", "add", "sub", "mul", "and", "or", "xor", "not", "neg", "shl", "shr", "ashr"))


def _install(sim, binding, start, cells):
    sim.load_cells(binding.program_space, {start + i: c for i, c in enumerate(cells)})
    sim.poke(binding.pc, start)


def _candidate_flag_words(op):
    words = ["zero"]
    if op == "add":
        words.append("carry")
    if op in ("sub", "cmp"):
        words.extend(("borrow", "nborrow", "borrow_msb0", "nborrow_msb0", "borrow_signed", "nborrow_signed"))
    if op in ("shl", "shr", "ashr"):
        words.append("shift_out")
    return tuple(words)


def probe_flags(target, sim, *, form_ids=None, seeds=(0,)):
    """Probe each ALU/load form against the simulator to infer flag semantics."""
    if not target.flags or sim is None:
        return {}
    selected_ids = None if form_ids is None else set(form_ids)
    results = {}
    for form in target.forms:
        if form.op in _SKIP_PROBE_OPS:
            continue
        if selected_ids is not None and form.id not in selected_ids:
            continue
        if form.encode is None:
            continue
        flag_names = [f.name for f in target.flags]
        candidate_words = _candidate_flag_words(form.op)
        possible = {fname: list(candidate_words) for fname in flag_names}
        changed = {fname: False for fname in flag_names}
        for seed in seeds:
            rng = random.Random(seed)
            for index, values in enumerate(_samples(target, form, rng, sim)):
                machine, events = _fresh(target, sim, rng)
                _boundary_inputs(target, machine, sim, form, values, index)
                cells = _encode(target, form, values)
                _install(machine, sim, 0, cells)
                before = _snapshot(target, machine, sim)
                a = _argument(machine, sim, form, values, "a") if "a" in form.bind else None
                b = _argument(machine, sim, form, values, "b") if "b" in form.bind else None
                if form.op in ("ld", "ld_ind"):
                    operand = next(o for o in form.operands if o.name == form.bind["a"])
                    expected = machine.read(f"{_native(sim, operand.space)}[{a}]")
                elif form.op in ("st", "st_ind"):
                    expected = b
                else:
                    expected = evaluate(form.op, form.width, a, b)
                writes = _step(machine, events, form.steps)
                after = _snapshot(target, machine, sim)
                written_names = {w.name for w in writes} if writes else set()
                for fname in flag_names:
                    native_fname = _native(sim, fname)
                    if after[fname] != before[fname] or native_fname in written_names or fname in written_names:
                        changed[fname] = True
                    kept = []
                    for word in possible[fname]:
                        if word in _MSB0_FLAGS and form.op in ("sub", "cmp") and max(a, b) >= 1 << (form.width - 1):
                            kept.append(word)
                            continue
                        try:
                            wanted = flag_value(word, form.op, form.width, a, b, expected)
                        except ValueError:
                            continue
                        if wanted is None or after[fname] == wanted:
                            kept.append(word)
                    possible[fname] = kept
        inferred = {}
        for fname in flag_names:
            if not changed[fname]:
                continue
            words = possible[fname]
            inferred[fname] = words[0] if words else "undef"
        results[form.id] = inferred
    return results


def _enumerate_sequences(target, forms, reg_pool, imms, max_len):
    classes = {c.name: c.members for c in target.classes}
    reg_set = set(reg_pool)
    single_instrs = []
    for form in forms:
        choices = []
        ok = True
        for opnd in form.operands:
            if isinstance(opnd, R):
                regs = [r for r in classes[opnd.cls] if r in reg_set]
                if not regs:
                    ok = False
                    break
                choices.append((opnd.name, regs))
            elif isinstance(opnd, I):
                if opnd.values is not None:
                    vals = [v for v in opnd.values if 0 <= v < (1 << opnd.bits)]
                else:
                    vals = sorted({v for v in imms if 0 <= v < (1 << opnd.bits)})
                if not vals:
                    ok = False
                    break
                choices.append((opnd.name, vals))
            else:
                ok = False
                break
        if not ok:
            continue
        names = [name for name, _ in choices]
        for combo in itertools.product(*(vals for _, vals in choices)):
            values = dict(zip(names, combo))
            single_instrs.append(MInstr(form, values))
    for length in range(1, max_len + 1):
        for seq in itertools.product(single_instrs, repeat=length):
            yield seq


def _run_raw_cells(sim, cells, step_count, init_regs, in_regs, values):
    instance = sim.make_sim()
    if sim.init is not None:
        sim.init(instance)
    _install(instance, sim, 0, cells)
    for rname, rval in init_regs.items():
        instance.poke(_native(sim, rname), rval)
    for rname, rval in zip(in_regs, values):
        instance.poke(_native(sim, rname), rval)
    _step(instance, [], step_count)
    return instance


def superopt(
    target,
    sim,
    *,
    spec_fn,
    width,
    in_regs,
    out_reg,
    max_len=2,
    allowed_forms=None,
    imms=None,
    extra_regs=(),
    seeds=(0,),
):
    """Enumerative bounded superoptimizer over target forms against spec_fn on sim."""
    if sim is None:
        raise TargetError("superopt requires a SimBinding")
    if width not in (8, 16):
        raise TargetError(f"superopt width {width!r}: expected 8 or 16")
    mask = (1 << width) - 1
    default_imms = (0, 1, 2, mask, 1 << (width - 1))
    imm_pool = tuple(default_imms if imms is None else imms)
    reg_pool = tuple(dict.fromkeys((*in_regs, out_reg, *extra_regs)))
    allowed_set = None if allowed_forms is None else set(allowed_forms)
    forms = [
        f for f in target.forms
        if f.width == width and f.op in _SYNTH_OPS and f.encode is not None
        and (allowed_set is None or f.id in allowed_set)
    ]
    n_in = len(in_regs)
    quick_tests = [
        (0,) * n_in,
        (1,) * n_in,
        (mask,) * n_in,
        tuple((1 << (width - 1)) if i == 0 else (3 if width == 8 else 0x1234) for i in range(n_in)),
    ]
    rng = random.Random(seeds[0] if seeds else 0)
    full_tests = quick_tests + [tuple(rng.getrandbits(width) for _ in range(n_in)) for _ in range(8)]
    zero_regs = {r.name: 0 for r in target.regs}
    candidates = []
    for seq in _enumerate_sequences(target, forms, reg_pool, imm_pool, max_len):
        cells = []
        steps = 0
        for instr in seq:
            cells.extend(instr.form.encode(instr.values))
            steps += instr.form.steps
        cells_tuple = tuple(cells)
        matched = True
        for args in quick_tests:
            expected = spec_fn(*args) & mask
            try:
                inst = _run_raw_cells(sim, cells_tuple, steps, zero_regs, in_regs, args)
                actual = inst.read(_native(sim, out_reg))
            except Exception:
                matched = False
                break
            if actual != expected:
                matched = False
                break
        if not matched:
            continue
        for args in full_tests[len(quick_tests):]:
            expected = spec_fn(*args) & mask
            inst = _run_raw_cells(sim, cells_tuple, steps, zero_regs, in_regs, args)
            if inst.read(_native(sim, out_reg)) != expected:
                matched = False
                break
        if matched:
            asm_lines = tuple(instr.form.asm.format(**instr.values) for instr in seq)
            candidates.append({
                "bytes": len(cells_tuple),
                "steps": steps,
                "asm": asm_lines,
                "forms": tuple((instr.form.id, dict(instr.values)) for instr in seq),
            })
    candidates.sort(key=lambda item: (item["bytes"], item["steps"], item["asm"]))
    return candidates


def synth(target, sim, *, form_ids=None, max_len=2, seeds=(0,)):
    """Synthesize verified RewriteRule candidates across target forms."""
    if sim is None:
        raise TargetError("synth requires a SimBinding")
    classes = {c.name: c.members for c in target.classes}
    allowed = None if form_ids is None else set(form_ids)
    rules = []
    seen_ids = set()
    zero_regs = {r.name: 0 for r in target.regs}
    for width in (8, 16):
        mask = (1 << width) - 1
        alu_forms = [
            f for f in target.forms
            if f.width == width and f.op in _SYNTH_OPS and f.encode is not None
            and (allowed is None or f.id in allowed)
        ]
        if not alu_forms:
            continue
        rng = random.Random(seeds[0] if seeds else 0)
        # Try specializing general imm forms when a shorter specialized form exists (e.g. +1 -> INC, =0 -> CLR).
        for f_src in alu_forms:
            if not ("dst" in f_src.bind):
                continue
            dst_op = next(o for o in f_src.operands if o.name == f_src.bind["dst"])
            if not isinstance(dst_op, R):
                continue
            special_imms = []
            for o in f_src.operands:
                if isinstance(o, I) and o.values is None:
                    special_imms = [0, 1]
            if not special_imms:
                continue
            for imm_val in special_imms:
                sample_regs = [r for r in classes[dst_op.cls] if _width(target, r) == width]
                if not sample_regs:
                    continue
                if any(isinstance(o, R) and o.name != f_src.bind["dst"] and o.name != f_src.bind.get("a") for o in f_src.operands):
                    continue
                if any(not isinstance(o, (R, I)) for o in f_src.operands):
                    continue
                for f_dst in alu_forms:
                    if f_dst.id == f_src.id or f_dst.bytes >= f_src.bytes:
                        continue
                    if any(not isinstance(o, (R, I)) for o in f_dst.operands):
                        continue
                    shared_regs = [
                        rname for rname in sample_regs
                        if all(rname in classes[o.cls] for o in f_dst.operands if isinstance(o, R))
                    ]
                    if not shared_regs:
                        continue
                    eq = True
                    test_inputs = (0, 1, mask, rng.getrandbits(width), rng.getrandbits(width))
                    for rname in shared_regs:
                        src_vals = {
                            o.name: (rname if isinstance(o, R) else imm_val)
                            for o in f_src.operands
                        }
                        dst_vals = {}
                        ok = True
                        for o in f_dst.operands:
                            if isinstance(o, R):
                                dst_vals[o.name] = rname
                            elif isinstance(o, I):
                                if o.values is not None:
                                    if imm_val in o.values:
                                        dst_vals[o.name] = imm_val
                                    else:
                                        ok = False
                                        break
                                elif 0 <= imm_val < (1 << o.bits):
                                    dst_vals[o.name] = imm_val
                                else:
                                    ok = False
                                    break
                        if not ok:
                            eq = False
                            break
                        src_cells = f_src.encode(src_vals)
                        dst_cells = f_dst.encode(dst_vals)
                        for val in test_inputs:
                            i1 = _run_raw_cells(sim, src_cells, f_src.steps, zero_regs, (rname,), (val,))
                            i2 = _run_raw_cells(sim, dst_cells, f_dst.steps, zero_regs, (rname,), (val,))
                            if i1.read(_native(sim, rname)) != i2.read(_native(sim, rname)):
                                eq = False
                                break
                        if not eq:
                            break
                    if not eq:
                        continue
                    rid = f"synth_{f_src.id}_k{imm_val}_to_{f_dst.id}"
                    if rid in seen_ids:
                        continue
                    seen_ids.add(rid)
                    pat = {"form": f_src.id}
                    for key, op_name in f_src.bind.items():
                        opnd = next(o for o in f_src.operands if o.name == op_name)
                        if isinstance(opnd, I):
                            pat[op_name] = imm_val
                        elif isinstance(opnd, R):
                            pat[op_name] = f"${op_name}"
                    rep_vals = {}
                    for o in f_dst.operands:
                        if isinstance(o, R):
                            rep_vals[o.name] = f"${f_src.bind['dst']}"
                        elif isinstance(o, I):
                            rep_vals[o.name] = imm_val
                    dead = set(f_src.flags_write or {}) != set(f_dst.flags_write or {}) or (f_src.flags_write != f_dst.flags_write)
                    rules.append(RewriteRule(rid, (pat,), ((f_dst.id, rep_vals),), dead_flags=dead))
    return rules
