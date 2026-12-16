"""Choose the width of ordered comparisons before instruction selection."""

from .errors import UnsupportedError
from .ir import Block, Imm, Instr, VReg, _ir_defs_uses
from .opsem import _BORROW_FLAGS, _MSB0_FLAGS, _SIGNED_BORROW_FLAGS


_SIGNED_TO_UNSIGNED = {"lts": "ltu", "les": "leu", "gts": "gtu", "ges": "geu"}


def _msb0(value, width, instructions, before, depth=0):
    if depth > 4:
        return False
    if isinstance(value, Imm):
        return value.value < 1 << (width - 1)
    for index in range(before - 1, -1, -1):
        definition = instructions[index]
        if definition.dst != value:
            if value in _ir_defs_uses(definition)[0]:
                return False
            continue
        op, args = definition.op, definition.args
        if op == "const":
            return args[0].value < 1 << (width - 1)
        if op == "zext":
            return args[0].width < width
        if op == "and":
            return any(isinstance(arg, Imm) and arg.value < 1 << (width - 1)
                       or _msb0(arg, width, instructions, index, depth + 1)
                       for arg in args)
        if op == "shr":
            return isinstance(args[1], Imm) and args[1].value >= 1
        if op == "bclr":
            return (isinstance(args[1], Imm) and args[1].value == width - 1) or _msb0(
                args[0], width, instructions, index, depth + 1
            )
        if op == "bset":
            return isinstance(args[1], Imm) and args[1].value < width - 1 and _msb0(
                args[0], width, instructions, index, depth + 1
            )
        if op == "mov":
            return _msb0(args[0], width, instructions, index, depth + 1)
        return False
    return False


def _widen_comparisons(function, target):
    branch_flags = {flag for form in target.forms if form.op == "br" for flag in form.flags_read}
    available = {8: set(), 16: set()}
    signed_cmp = {8: False, 16: False}
    for form in target.forms:
        if form.op == "cmp" and form.width in available:
            words = {word for flag, word in (form.flags_write or {}).items() if flag in branch_flags}
            available[form.width].update(word for word in words if word in _BORROW_FLAGS)
            if words & _SIGNED_BORROW_FLAGS:
                signed_cmp[form.width] = True
        elif form.op == "br_cmp" and form.width in signed_cmp and form.cond in _SIGNED_TO_UNSIGNED:
            signed_cmp[form.width] = True
    free = {width: bool(words - _MSB0_FLAGS) for width, words in available.items()}
    conditional = {width: bool(words & _MSB0_FLAGS) for width, words in available.items()}
    next_id = max((v.id for v in function._vregs), default=-1) + 1
    next_block_id = max((b.id for b in function.blocks), default=0) + 1
    for block in list(function.blocks):
        branch = block.term
        if branch.op != "br" or branch.meta["cond"] in ("eq", "ne"):
            continue
        cond = branch.meta["cond"]
        width = branch.args[0].width
        if cond in _SIGNED_TO_UNSIGNED:
            if signed_cmp.get(width):
                continue
            msb = 1 << (width - 1)
            line = branch.meta.get("line", 1)
            flipped = []
            for arg in branch.args:
                if isinstance(arg, Imm):
                    flipped.append(Imm(arg.value ^ msb, width))
                else:
                    tmp = VReg(next_id, width)
                    next_id += 1
                    function._vregs.append(tmp)
                    block.instrs.append(Instr("xor", tmp, (arg, Imm(msb, width)), {"line": line}))
                    flipped.append(tmp)
            branch.args = tuple(flipped)
            branch.meta["cond"] = _SIGNED_TO_UNSIGNED[cond]
        if free[width]:
            continue
        if conditional[width] and all(_msb0(arg, width, block.instrs, len(block.instrs))
                                      for arg in branch.args):
            branch.meta["msb0_ok"] = True
            continue
        if width == 8 and (free[16] or conditional[16]):
            args = []
            for arg in branch.args:
                if isinstance(arg, Imm):
                    args.append(Imm(arg.value, 16))
                else:
                    extended = VReg(next_id, 16)
                    next_id += 1
                    function._vregs.append(extended)
                    block.instrs.append(Instr("zext", extended, (arg,), {"line": branch.meta["line"]}))
                    args.append(extended)
            branch.args = tuple(args)
            if conditional[16]:
                branch.meta["msb0_ok"] = True
            continue
        if conditional[width]:
            if not target.expand_msb0:
                raise UnsupportedError(f"{function.name}:{branch.meta['line']}: "
                                       f"{branch.meta['cond']} ({width}): "
                                       "此目標的有序比較只在運算元最高位為 0 時成立（無證明）")
            cond = branch.meta["cond"]
            yes, no, line = branch.meta["true"], branch.meta["false"], branch.meta["line"]
            msb = 1 << (width - 1)
            low_mask = msb - 1
            a, b = branch.args
            ha = Imm(a.value & msb, width) if isinstance(a, Imm) else VReg(next_id, width)
            if isinstance(ha, VReg):
                next_id += 1
                function._vregs.append(ha)
                block.instrs.append(Instr("and", ha, (a, Imm(msb, width)), {"line": line}))
            hb = Imm(b.value & msb, width) if isinstance(b, Imm) else VReg(next_id, width)
            if isinstance(hb, VReg):
                next_id += 1
                function._vregs.append(hb)
                block.instrs.append(Instr("and", hb, (b, Imm(msb, width)), {"line": line}))
            la = Imm(a.value & low_mask, width) if isinstance(a, Imm) else VReg(next_id, width)
            if isinstance(la, VReg):
                next_id += 1
                function._vregs.append(la)
            lb = Imm(b.value & low_mask, width) if isinstance(b, Imm) else VReg(next_id, width)
            if isinstance(lb, VReg):
                next_id += 1
                function._vregs.append(lb)
            diff_blk = Block(next_block_id, [], None)
            next_block_id += 1
            low_blk = Block(next_block_id, [], None)
            next_block_id += 1
            block.term = Instr("br", None, (ha, hb), {"cond": "eq", "true": low_blk.id, "false": diff_blk.id, "line": line})
            diff_cond = "eq" if cond in ("ltu", "leu") else "ne"
            diff_blk.term = Instr("br", None, (ha, Imm(0, width)), {"cond": diff_cond, "true": yes, "false": no, "line": line})
            if isinstance(la, VReg):
                low_blk.instrs.append(Instr("and", la, (a, Imm(low_mask, width)), {"line": line}))
            if isinstance(lb, VReg):
                low_blk.instrs.append(Instr("and", lb, (b, Imm(low_mask, width)), {"line": line}))
            low_blk.term = Instr("br", None, (la, lb), {"cond": cond, "true": yes, "false": no, "line": line, "msb0_ok": True})
            function.blocks.extend((diff_blk, low_blk))
