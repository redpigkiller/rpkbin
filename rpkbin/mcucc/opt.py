"""Conservative fixed-point IR simplification without register renumbering."""

from collections import Counter

from .ir import Imm, Instr, VReg, _ir_defs_uses, _live, _successors
from .opsem import condition_holds, evaluate


def _resolve(value, copies):
    seen = set()
    while isinstance(value, VReg) and value in copies and value not in seen:
        seen.add(value)
        value = copies[value]
    return value


def _definitions(function):
    result = {}
    for block in function.blocks:
        for index, instruction in enumerate(block.instrs):
            for value in sorted(_ir_defs_uses(instruction)[0], key=lambda v: v.id):
                result.setdefault(value, []).append((block.id, index, instruction))
    return result


def _dominators(function):
    ids = {b.id for b in function.blocks}
    entry = function.blocks[0].id
    predecessors = {b.id: [] for b in function.blocks}
    for block in function.blocks:
        for successor in _successors(block):
            predecessors[successor].append(block.id)
    dom = {b.id: {entry} if b.id == entry else set(ids) for b in function.blocks}
    changed = True
    while changed:
        changed = False
        for block in function.blocks[1:]:
            new = {block.id} | (set.intersection(*(dom[p] for p in predecessors[block.id])) if predecessors[block.id] else set())
            if new != dom[block.id]:
                dom[block.id], changed = new, True
    return dom


def _propagate(function):
    definitions = _definitions(function)
    dom = _dominators(function)
    candidates = {}
    for value, locations in definitions.items():
        if len(locations) != 1:
            continue
        bid, index, instruction = locations[0]
        if instruction.op in ("mov", "const"):
            src = instruction.args[0]
            if isinstance(src, Imm) or len(definitions.get(src, ())) == 1:
                candidates[value] = (src, bid, index)
    for block in function.blocks:
        copies = {}
        for index, instruction in enumerate((*block.instrs, block.term)):
            def substitute(value):
                value = _resolve(value, copies)
                seen = set()
                while isinstance(value, VReg) and value in candidates and value not in seen:
                    source, bid, defined_at = candidates[value]
                    if bid not in dom[block.id] or (bid == block.id and defined_at >= index):
                        break
                    seen.add(value)
                    value = _resolve(source, copies)
                return value
            if instruction.op not in ("entry","asm"):
                instruction.args = tuple(substitute(a) for a in instruction.args)
            defined, _ = _ir_defs_uses(instruction)
            copies = {k: v for k, v in copies.items() if k not in defined and not (isinstance(v, VReg) and v in defined)}
            if instruction.op in ("mov", "const") and instruction.dst != instruction.args[0]:
                copies[instruction.dst] = instruction.args[0]


def _constant_fold(function):
    numeric = {"mov", "const", "add", "sub", "mul", "and", "or", "xor", "not", "neg", "shl", "shr", "ashr", "sext", "bset", "bclr", "bswap"}
    for block in function.blocks:
        for instruction in block.instrs:
            if instruction.dst is None or not instruction.args or not all(isinstance(a, Imm) for a in instruction.args):
                continue
            values = [a.value for a in instruction.args]
            width = instruction.dst.width
            if instruction.op in numeric:
                value = evaluate(instruction.op, width, *values)
            elif instruction.op in ("trunc", "zext"):
                value = values[0] & ((1 << width) - 1)
            elif instruction.op == "hi":
                value = values[0] >> 8
            elif instruction.op == "pack":
                value = (values[0] << 8) | values[1]
            else:
                continue
            instruction.op, instruction.args = "const", (Imm(value, width),)
        term = block.term
        if term.op == "br" and all(isinstance(a, Imm) for a in term.args):
            a, b = term.args
            edge = "true" if condition_holds(term.meta["cond"], a.value, b.value, a.width) else "false"
            block.term = Instr("jmp", None, (), {"target": term.meta[edge]})


def _algebra(function):
    for block in function.blocks:
        producers = {}
        for index, instruction in enumerate(block.instrs):
            op, args = instruction.op, instruction.args
            if instruction.dst is None:
                continue
            replacement = None
            if len(args) == 2:
                a, b = args
                if isinstance(b, Imm) and b.value == 0 and op in ("add", "sub", "or", "xor", "shl", "shr", "ashr"):
                    replacement = a
                elif isinstance(b, Imm) and op in ("shl", "shr") and b.value >= instruction.dst.width:
                    replacement = Imm(0, instruction.dst.width)
                elif isinstance(b, Imm) and op == "ashr" and b.value >= instruction.dst.width:
                    instruction.args = a, Imm(instruction.dst.width - 1, instruction.dst.width)
                if op == "and" and isinstance(b, Imm):
                    if b.value == 0:
                        replacement = Imm(0, instruction.dst.width)
                    elif b.value == (1 << instruction.dst.width) - 1:
                        replacement = a
                if a == b and op in ("sub", "xor"):
                    replacement = Imm(0, instruction.dst.width)
                if op in ("add", "sub") and isinstance(b, Imm) and a in producers:
                    previous, position = producers[a]
                    if previous.op in ("add", "sub") and isinstance(previous.args[1], Imm):
                        base, constant = previous.args
                        changed_units = set().union(*(_ir_defs_uses(i)[0] for i in block.instrs[position + 1:index]))
                        if not isinstance(base, VReg) or (base != previous.dst and base not in changed_units):
                            merged = constant.value + (b.value if previous.op == op else -b.value)
                            instruction.op = previous.op
                            instruction.args = base, Imm(merged & ((1 << instruction.dst.width) - 1), instruction.dst.width)
            if replacement is not None:
                instruction.op = "const" if isinstance(replacement, Imm) else "mov"
                instruction.args = (replacement,)
            producers[instruction.dst] = instruction, index


def _pack_patterns(function):
    definitions = _definitions(function)
    for block in function.blocks:
        local = {}
        for index, instruction in enumerate(block.instrs):
            if instruction.op == "or" and instruction.dst.width == 16:
                for high, low in (instruction.args, tuple(reversed(instruction.args))):
                    upper, lower = local.get(high), local.get(low)
                    if upper is None or lower is None:
                        continue
                    shift, upper_index = upper
                    extend_low, low_index = lower
                    if shift.op != "shl" or shift.args[1] != Imm(8, 16) or extend_low.op != "zext":
                        continue
                    extend_high = local.get(shift.args[0])
                    if extend_high is None or extend_high[0].op != "zext":
                        continue
                    h, lo = extend_high[0].args[0], extend_low.args[0]
                    changes = set().union(*(_ir_defs_uses(i)[0] for i in block.instrs[min(extend_high[1], low_index) + 1:index]))
                    if (isinstance(h, VReg) and h in changes) or (isinstance(lo, VReg) and lo in changes):
                        continue
                    instruction.op, instruction.args = "pack", (h, lo)
                    break
            if instruction.dst is not None and len(definitions.get(instruction.dst, ())) == 1:
                local[instruction.dst] = instruction, index


def _value_numbering(function):
    for block in function.blocks:
        known = {}
        for instruction in block.instrs:
            defined, _ = _ir_defs_uses(instruction)
            known = {key: value for key, value in known.items() if value not in defined and not any(a in defined for a in key[2] if isinstance(a, VReg))}
            if instruction.op in ("store", "call", "asm"):
                known = {key: value for key, value in known.items() if key[0] != "load"}
            if instruction.dst is None or instruction.op in ("call", "asm"):
                continue
            key = instruction.op, instruction.dst.width, instruction.args, instruction.meta.get("space")
            previous = known.get(key)
            if previous is not None:
                instruction.op, instruction.args = "mov", (previous,)
            elif instruction.dst not in instruction.args:
                known[key] = instruction.dst


def _dead_code(function):
    _, _, points = _live(function)
    for block in function.blocks:
        kept = []
        for index, instruction in enumerate(block.instrs):
            if instruction.op == "entry":
                instruction.args = tuple(v for v in instruction.args if v in points[block.id, index])
            elif instruction.op not in ("call", "store", "asm") and instruction.dst is not None and instruction.dst not in points[block.id, index]:
                continue
            kept.append(instruction)
        block.instrs = kept


def _cfg(function):
    changed = True
    while changed:
        changed = False
        blocks = {b.id: b for b in function.blocks}
        def follow(bid):
            seen = set()
            while bid not in seen and not blocks[bid].instrs and blocks[bid].term.op == "jmp":
                seen.add(bid)
                bid = blocks[bid].term.meta["target"]
            return bid
        for block in function.blocks:
            term = block.term
            for key in (("target",) if term.op == "jmp" else ("true", "false") if term.op in ("br", "br_dec") else ()):
                term.meta[key] = follow(term.meta[key])
            if term.op == "br" and term.meta["true"] == term.meta["false"]:
                block.term = Instr("jmp", None, (), {"target": term.meta["true"]})
        reached, pending = set(), [function.blocks[0].id]
        while pending:
            bid = pending.pop()
            if bid not in reached:
                reached.add(bid)
                pending.extend(_successors(blocks[bid]))
        if len(reached) != len(function.blocks):
            function.blocks = [b for b in function.blocks if b.id in reached]
            changed = True
        predecessors = Counter(s for b in function.blocks for s in _successors(b))
        for block in function.blocks:
            if block.term.op == "jmp":
                target = block.term.meta["target"]
                if target != block.id and target != function.blocks[0].id and predecessors[target] == 1:
                    other = blocks[target]
                    block.instrs.extend(other.instrs)
                    block.term = other.term
                    function.blocks = [b for b in function.blocks if b.id != target]
                    changed = True
                    break


def _signature(function):
    return repr([(b.id, [(i.op, i.dst, i.args, i.meta) for i in b.instrs], (b.term.op, b.term.args, b.term.meta)) for b in function.blocks])


def _optimize(function):
    for _ in range(20):
        before = _signature(function)
        _propagate(function)
        _constant_fold(function)
        _algebra(function)
        _pack_patterns(function)
        _value_numbering(function)
        _dead_code(function)
        _cfg(function)
        if _signature(function) == before:
            break
    return function


def _bit_form_masks(target, op):
    widths = {}
    for form in target.forms:
        if form.op != op:
            continue
        b_op = next(o for o in form.operands if o.name == form.bind["b"])
        bits = set(b_op.values) if b_op.values is not None else set(range(1 << b_op.bits))
        widths.setdefault(form.width, set()).update(bits)
    return widths


def _fold_bswap(function, target):
    if not any(form.op == "bswap" and form.width == 16 for form in target.forms):
        return
    definitions = _definitions(function)
    lo_mask = (1 << 8) - 1
    hi_mask = lo_mask << 8
    changed = False
    for block in function.blocks:
        local = {}
        def origin_pair(v):
            return local.get(v)
        def as_lo_to_hi(v):
            entry = origin_pair(v)
            if entry is None:
                return None
            ins, pos = entry
            if ins.op == "and" and len(ins.args) == 2:
                a0, a1 = ins.args
                inner = a0 if isinstance(a1, Imm) and a1.value == hi_mask else a1 if isinstance(a0, Imm) and a0.value == hi_mask else None
                if inner is None:
                    return None
                entry = origin_pair(inner)
                if entry is None:
                    return None
                ins, _ = entry
            if ins.op != "shl" or ins.args[1] != Imm(8, 16):
                return None
            src = ins.args[0]
            sub_entry = origin_pair(src)
            if sub_entry is not None:
                sub_ins, _ = sub_entry
                if sub_ins.op == "and" and len(sub_ins.args) == 2:
                    a0, a1 = sub_ins.args
                    base = a0 if isinstance(a1, Imm) and a1.value == lo_mask else a1 if isinstance(a0, Imm) and a0.value == lo_mask else None
                    if base is not None:
                        return base, sub_entry[1]
                if sub_ins.op == "zext":
                    trunc_entry = origin_pair(sub_ins.args[0])
                    if trunc_entry is not None and trunc_entry[0].op == "trunc":
                        return trunc_entry[0].args[0], trunc_entry[1]
            return src, pos
        def as_hi_to_lo(v):
            entry = origin_pair(v)
            if entry is None:
                return None
            ins, pos = entry
            if ins.op == "zext":
                hi_entry = origin_pair(ins.args[0])
                if hi_entry is not None and hi_entry[0].op == "hi":
                    return hi_entry[0].args[0], hi_entry[1]
            if ins.op == "and" and len(ins.args) == 2:
                a0, a1 = ins.args
                inner = a0 if isinstance(a1, Imm) and a1.value == lo_mask else a1 if isinstance(a0, Imm) and a0.value == lo_mask else None
                if inner is None:
                    return None
                entry = origin_pair(inner)
                if entry is None:
                    return None
                ins, _ = entry
            if ins.op not in ("shr", "ashr") or ins.args[1] != Imm(8, 16):
                return None
            src = ins.args[0]
            sub_entry = origin_pair(src)
            if ins.op == "shr" and sub_entry is not None and sub_entry[0].op == "and" and len(sub_entry[0].args) == 2:
                a0, a1 = sub_entry[0].args
                base = a0 if isinstance(a1, Imm) and a1.value == hi_mask else a1 if isinstance(a0, Imm) and a0.value == hi_mask else None
                if base is not None:
                    return base, sub_entry[1]
            if ins.op == "shr":
                return src, pos
            return None
        for index, instruction in enumerate(block.instrs):
            if instruction.dst is not None and instruction.dst.width == 16:
                matched = None
                if instruction.op in ("or", "xor", "add") and len(instruction.args) == 2:
                    for left, right in (instruction.args, tuple(reversed(instruction.args))):
                        l_info = as_lo_to_hi(left)
                        r_info = as_hi_to_lo(right)
                        if l_info is not None and r_info is not None and l_info[0] == r_info[0] and l_info[0].width == 16:
                            src = l_info[0]
                            start = min(l_info[1], r_info[1])
                            if not any(src in _ir_defs_uses(i)[0] for i in block.instrs[start + 1:index]):
                                matched = src
                                break
                elif instruction.op == "pack" and len(instruction.args) == 2:
                    t_entry = origin_pair(instruction.args[0])
                    h_entry = origin_pair(instruction.args[1])
                    if (t_entry is not None and h_entry is not None and t_entry[0].op == "trunc"
                            and h_entry[0].op == "hi" and t_entry[0].args[0] == h_entry[0].args[0]):
                        src = t_entry[0].args[0]
                        start = min(t_entry[1], h_entry[1])
                        if not any(src in _ir_defs_uses(i)[0] for i in block.instrs[start + 1:index]):
                            matched = src
                if matched is not None:
                    instruction.op, instruction.args = "bswap", (matched,)
                    changed = True
            if instruction.dst is not None and len(definitions.get(instruction.dst, ())) == 1:
                local[instruction.dst] = instruction, index
    if changed:
        _dead_code(function)


def _fold_bit_ops(function, target):
    bset_bits = _bit_form_masks(target, "bset")
    bclr_bits = _bit_form_masks(target, "bclr")
    if not bset_bits and not bclr_bits:
        return
    for block in function.blocks:
        for instruction in block.instrs:
            if instruction.dst is None or len(instruction.args) != 2:
                continue
            width = instruction.dst.width
            a0, a1 = instruction.args
            if instruction.op == "or" and width in bset_bits:
                base, imm = (a0, a1) if isinstance(a0, VReg) and isinstance(a1, Imm) else (a1, a0) if isinstance(a1, VReg) and isinstance(a0, Imm) else (None, None)
                if base is not None and imm.value > 0 and (imm.value & (imm.value - 1)) == 0:
                    bit = imm.value.bit_length() - 1
                    if bit in bset_bits[width]:
                        instruction.op = "bset"
                        instruction.args = (base, Imm(bit, width))
            elif instruction.op == "and" and width in bclr_bits:
                base, imm = (a0, a1) if isinstance(a0, VReg) and isinstance(a1, Imm) else (a1, a0) if isinstance(a1, VReg) and isinstance(a0, Imm) else (None, None)
                if base is not None:
                    inv = (~imm.value) & ((1 << width) - 1)
                    if inv > 0 and (inv & (inv - 1)) == 0:
                        bit = inv.bit_length() - 1
                        if bit in bclr_bits[width]:
                            instruction.op = "bclr"
                            instruction.args = (base, Imm(bit, width))


def _fold_bit_branches(function, target):
    bit_masks = _bit_form_masks(target, "br_bit")
    if not bit_masks:
        return
    uses = Counter()
    for block in function.blocks:
        for instruction in (*block.instrs, block.term):
            for arg in instruction.args:
                if isinstance(arg, VReg):
                    uses[arg] += 1
    for block in function.blocks:
        term = block.term
        if term.op != "br" or term.meta.get("cond") not in ("eq", "ne") or len(term.args) != 2:
            continue
        left, right = term.args
        if isinstance(left, VReg) and isinstance(right, Imm) and right.value == 0:
            tested = left
        elif isinstance(right, VReg) and isinstance(left, Imm) and left.value == 0:
            tested = right
        else:
            continue
        if tested.width not in bit_masks or uses.get(tested, 0) != 1:
            continue
        for pos in range(len(block.instrs) - 1, -1, -1):
            instruction = block.instrs[pos]
            if instruction.dst == tested:
                if instruction.op != "and" or len(instruction.args) != 2:
                    break
                a0, a1 = instruction.args
                if isinstance(a0, VReg) and isinstance(a1, Imm):
                    base, mask = a0, a1.value
                elif isinstance(a1, VReg) and isinstance(a0, Imm):
                    base, mask = a1, a0.value
                else:
                    break
                if mask <= 0 or (mask & (mask - 1)) != 0:
                    break
                bit = mask.bit_length() - 1
                if bit not in bit_masks[tested.width]:
                    break
                if any(base in _ir_defs_uses(other)[0] for other in block.instrs[pos + 1:]):
                    break
                term.meta["cond"] = "bit0" if term.meta["cond"] == "eq" else "bit1"
                term.args = (base, Imm(bit, base.width))
                del block.instrs[pos]
                break
            if tested in _ir_defs_uses(instruction)[0]:
                break


def _fold_dec_branches(function, target):
    dec_widths = {form.width for form in target.forms if form.op == "br_dec"}
    if not dec_widths:
        return
    blocks = {b.id: b for b in function.blocks}
    _, _, points = _live(function)
    for block in function.blocks:
        term = block.term
        if term.op == "br" and term.meta.get("cond") in ("eq", "ne"):
            br_term = term
        elif term.op == "jmp":
            target_blk = blocks.get(term.meta["target"])
            if (target_blk is not None and not target_blk.instrs and target_blk.term.op == "br"
                    and target_blk.term.meta.get("cond") in ("eq", "ne")):
                br_term = target_blk.term
            else:
                continue
        else:
            continue
        left, right = br_term.args
        if isinstance(left, VReg) and isinstance(right, Imm) and right.value == 0:
            tested = left
        elif isinstance(right, VReg) and isinstance(left, Imm) and left.value == 0:
            tested = right
        else:
            continue
        if tested.width not in dec_widths or not block.instrs:
            continue
        def is_dec_one(instr):
            if len(instr.args) != 2 or not isinstance(instr.args[0], VReg) or not isinstance(instr.args[1], Imm):
                return False
            mask = (1 << tested.width) - 1
            return ((instr.op == "sub" and instr.args[1].value == 1)
                    or (instr.op == "add" and instr.args[1].value == mask))
        last = block.instrs[-1]
        if last.dst == tested and is_dec_one(last):
            drop_from = len(block.instrs) - 1
            src = last.args[0]
            line = last.meta.get("line", br_term.meta.get("line", 1))
        elif (len(block.instrs) >= 2 and last.op == "mov" and last.dst == tested
              and isinstance(last.args[0], VReg)):
            temp = last.args[0]
            prev = block.instrs[-2]
            if prev.dst != temp or not is_dec_one(prev) or temp == prev.args[0] or temp in points[block.id, len(block.instrs) - 1]:
                continue
            drop_from = len(block.instrs) - 2
            src = prev.args[0]
            line = prev.meta.get("line", br_term.meta.get("line", 1))
        else:
            continue
        nz_blk, z_blk = ((br_term.meta["true"], br_term.meta["false"])
                         if br_term.meta["cond"] == "ne"
                         else (br_term.meta["false"], br_term.meta["true"]))
        del block.instrs[drop_from:]
        block.term = Instr("br_dec", tested, (src,),
                           {"cond": "nz", "true": nz_blk, "false": z_blk, "line": line})
    _cfg(function)


def _split_live_ranges(function):
    _, _, points = _live(function)
    next_id = max((v.id for v in function._vregs), default=-1) + 1
    for block in function.blocks:
        idx = 0
        while idx < len(block.instrs):
            instruction = block.instrs[idx]
            if instruction.op == "call":
                outs = ({instruction.dst} if instruction.dst is not None else set()) | set(instruction.meta.get("outs", ()))
                live_across = points[block.id, idx] - outs
                inserts = []
                for orig in sorted(live_across, key=lambda v: v.id):
                    # Split only if orig has downstream uses in this block before any redefinition.
                    has_use = False
                    for later in (*block.instrs[idx + 1:], block.term):
                        defined, used = _ir_defs_uses(later)
                        if orig in used:
                            has_use = True
                            break
                        if orig in defined:
                            break
                    if not has_use:
                        continue
                    fresh = VReg(next_id, orig.width)
                    next_id += 1
                    function._vregs.append(fresh)
                    inserts.append(Instr("mov", fresh, (orig,), {"line": instruction.meta.get("line", 1)}))
                    for later in (*block.instrs[idx + 1:], block.term):
                        defined, _ = _ir_defs_uses(later)
                        if later.op == "asm":
                            meta = later.meta
                            if meta.get("inputs"):
                                meta["inputs"] = tuple((fresh if v == orig else v, h) for v, h in meta["inputs"])
                            later.args = tuple(fresh if a == orig else a for a in later.args)
                        else:
                            later.args = tuple(fresh if a == orig else a for a in later.args)
                        if orig in defined:
                            break
                if inserts:
                    block.instrs[idx + 1:idx + 1] = inserts
                    idx += len(inserts)
            idx += 1
