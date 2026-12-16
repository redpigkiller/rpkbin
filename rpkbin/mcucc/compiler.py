"""Source compilation and public result records."""

from dataclasses import dataclass, field, fields, replace
from pathlib import Path
import ast
from .assemble import _arguments, _placement
from .config import _validate_config
from .emit import _render
from .errors import AllocationError, ConfigError, SourceError, UnsupportedError
from .expand import _Context
from .frames import _Builder, _concretize
from .ir import Block, Imm, Instr, VReg, _live
from .frontend import _parse
from .lower import _lower
from .layout import _layout, _relax
from .peephole import _peephole
from .lint_q import _findings
from .machine import _in_pool, _reported_clobbers, _ret_locs
from .opt import (
    _fold_bit_branches,
    _fold_bit_ops,
    _fold_bswap,
    _fold_dec_branches,
    _optimize,
    _split_live_ranges,
)
from .target import R, SlotLoc, Target, _width, units
from .widen import _widen_comparisons


@dataclass(frozen=True)
class FunctionResult:
    name: str
    bytes: int
    clobbers: tuple
    slots: tuple
    findings: tuple
    verified: object
    mir: tuple
    _ir: object = field(repr=False)
    _locations: dict = field(repr=False)
    _coverage: tuple = field(repr=False)
    _pool_contract: str | None = field(default=None, repr=False)
    _parks: int = field(default=0, repr=False)
    _push_depth: int | None = field(default=None, repr=False)
    _has_vreg_slots: bool = field(default=False, repr=False)
    abi: dict | None = field(default=None, repr=False)
    _auto_abi: bool = field(default=False, repr=False)


@dataclass(frozen=True)
class CompileResult:
    asm: str
    functions: dict

    def report(self):
        return {"functions": {name: {"bytes": fn.bytes, "clobbers": fn.clobbers,
                "slots": list(fn.slots), "findings": fn.findings, "verified": fn.verified,
                **({"abi": {"args": list(fn.abi["args"]),
                            "ret": list(fn.abi["ret"]) if isinstance(fn.abi["ret"], tuple) else fn.abi["ret"],
                            "preserves": list(fn.abi.get("preserves", ()))}}
                   if fn._auto_abi and fn.abi is not None else {}),
                **({"pool_contract": fn._pool_contract} if fn._pool_contract is not None else {}),
                **({"parks": fn._parks, "push_depth": fn._push_depth} if fn._push_depth is not None else {})}
                for name, fn in self.functions.items()}}


def _compile_order(functions):
    pending = [name for name, fn in functions.items() if not fn._external]
    result = []
    while pending:
        ready = next((name for name in pending if all(i.meta["callee"] not in pending
                     for b in functions[name].blocks for i in b.instrs if i.op == "call")), None)
        if ready is None:
            raise SourceError("<source>:1: recursive call graph")
        pending.remove(ready)
        result.append(ready)
    return result


def _reject_pool_constants(function, pool):
    for block in function.blocks:
        for instruction in block.instrs:
            if instruction.op not in ("load", "store") or not isinstance(instruction.args[0], Imm):
                continue
            space, address = instruction.meta["space"], instruction.args[0].value
            if _in_pool(pool, space, address):
                low, high = pool[space]
                raise ConfigError(
                    f"{function.name}:{instruction.meta['line']}: {space}:{address} "
                    f"overlaps spill pool [{low}, {high}]")


def _compile_function(function, typed_function, target, config, interfaces, occupied, *, pool_private,
                      park_budget=0, callee_depths=None, verify=True, _caches=None):
    from .verify import _stack_flow, _verify
    from .regalloc import _allocate

    name = function.name
    ctx = _Context(target, config.spill_pool, pool_private=pool_private, _caches=_caches)
    ctx.park_depth = park_budget
    ctx.callee_depths = callee_depths or {}
    locations = _allocate(function, ctx, interfaces)
    has_vreg_slots = any(isinstance(loc, SlotLoc) and loc.kind == "vreg" for loc in locations.values())
    order = [b.id for b in function.blocks]
    blocks = _Builder(function, ctx, locations, interfaces, order)._run()
    blocks, locations, slots = (
        _concretize(function, blocks, locations, ctx, occupied, pool_overlay=True)
        if config.pool_overlay
        else _concretize(function, blocks, locations, ctx, occupied)
    )
    mir = _layout(function, blocks, locations, ctx, interfaces)
    if not config.apply_rewrites:
        mir = _peephole(mir, target, name, pool_private=pool_private, apply_rewrites=False) if pool_private else _peephole(mir, target, name, apply_rewrites=False)
    elif pool_private:
        mir = _peephole(mir, target, name, pool_private=True)
    else:
        mir = _peephole(mir, target, name)
    mir = _relax(mir, target, name)
    clobbers = _reported_clobbers(mir, target, function.abi, interfaces, pool_private=pool_private)
    if not verify:
        parks = push_depth = None
        if config.park_depth:
            depth, _, _ = _stack_flow(
                FunctionResult(name, sum(m.bytes for m in mir), clobbers, slots, (), False,
                               mir, function, locations, (), "private" if pool_private else None,
                               _has_vreg_slots=has_vreg_slots),
                ctx.callee_depths,
            )
            if park_budget and depth > park_budget:
                raise UnsupportedError(f"{name}: park variant exceeds push budget {park_budget}")
            parks = sum(m.op == "push" and m._role == "park" for m in mir)
            push_depth = depth
        return FunctionResult(name, sum(m.bytes for m in mir), clobbers, slots, (), False,
                              mir, function, locations, (), "private" if pool_private else None,
                              _parks=parks or 0, _push_depth=push_depth, _has_vreg_slots=has_vreg_slots)
    findings = _findings(mir, target, name, pool_private=pool_private)
    fn = FunctionResult(name, sum(m.bytes for m in mir), clobbers, slots, findings, False,
                        mir, function, locations, (), "private" if pool_private else None,
                        _has_vreg_slots=has_vreg_slots)
    symbols, addresses, _, _ = _placement({name: fn}, 0)
    for index, instruction in enumerate(mir):
        if instruction.form is not None:
            _arguments(instruction, addresses[name, index], symbols, unresolved=True)
    if config.park_depth:
        depth, _, _ = _stack_flow(fn, ctx.callee_depths)
        if park_budget and depth > park_budget:
            raise UnsupportedError(f"{name}: park variant exceeds push budget {park_budget}")
        fn = replace(fn, _parks=sum(m.op == "push" and m._role == "park" for m in mir),
                     _push_depth=depth)
        coverage = _verify(fn, target, config, interfaces, pool_private=pool_private,
                           callee_depths=ctx.callee_depths)
    elif fn._pool_contract == "private":
        coverage = _verify(fn, target, config, interfaces, pool_private=True)
    else:
        coverage = _verify(fn, target, config, interfaces)
    has_asm = any(i.op == "asm" for b in function.blocks for i in b.instrs) or any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "asm"
        for n in ast.walk(typed_function.node)
    )
    verified = "unverified: asm" if has_asm else True if not coverage else "partial: " + "; ".join(coverage)
    return replace(fn, verified=verified, _coverage=coverage)


def _filter_target(target, disabled_forms):
    if not disabled_forms:
        return target
    form_ids = {f.id for f in target.forms}
    form_ops = {f.op for f in target.forms}
    unknown = [name for name in disabled_forms if name not in form_ids and name not in form_ops]
    if unknown:
        raise ConfigError(f"disabled_forms {tuple(unknown)!r}: unknown form id or op")
    disabled = frozenset(disabled_forms)
    kept_forms = tuple(f for f in target.forms if f.id not in disabled and f.op not in disabled)
    kept_ids = {f.id for f in kept_forms}
    kept_rewrites = tuple(
        r for r in target.rewrites
        if all(step[0] in kept_ids for step in r.replacement)
    )
    filtered = object.__new__(Target)
    for field_obj in fields(Target):
        val = getattr(target, field_obj.name)
        if field_obj.name == "forms":
            val = kept_forms
        elif field_obj.name == "rewrites":
            val = kept_rewrites
        object.__setattr__(filtered, field_obj.name, val)
    for cache_attr in ("_seq_cache", "_width_cache", "_units_cache"):
        object.__setattr__(filtered, cache_attr, getattr(target, cache_attr, None))
    return filtered


def _inline_one_call(caller, block_idx, pos, callee):
    instruction = caller.blocks[block_idx].instrs[pos]
    next_vid = max((v.id for v in caller._vregs), default=-1) + 1
    next_bid = max((b.id for b in caller.blocks), default=0) + 1
    vmap = {}
    for v in callee._vregs:
        nv = VReg(next_vid, v.width, v.name_hint)
        next_vid += 1
        caller._vregs.append(nv)
        vmap[v] = nv
    bmap = {}
    for b in callee.blocks:
        bmap[b.id] = next_bid
        next_bid += 1
    def map_arg(arg):
        return arg if isinstance(arg, Imm) else vmap[arg]
    line = instruction.meta.get("line", 1)
    call_outs = (instruction.dst,) if instruction.dst is not None else instruction.meta.get("outs", ())
    orig_block = caller.blocks[block_idx]
    tail_instrs = orig_block.instrs[pos + 1:]
    cont_blk = Block(next_bid, tail_instrs, orig_block.term)
    setup_instrs = [
        Instr("const" if isinstance(actual, Imm) else "mov", vmap[formal], (actual,), {"line": line})
        for formal, actual in zip(callee.params, instruction.args)
    ]
    orig_block.instrs[pos:] = setup_instrs
    orig_block.term = Instr("jmp", None, (), {"target": bmap[callee.blocks[0].id]})
    cloned_blocks = []
    for b in callee.blocks:
        nb = Block(bmap[b.id], [], None)
        for ins in b.instrs:
            if ins.op == "entry":
                continue
            new_meta = dict(ins.meta)
            if "outs" in new_meta:
                new_meta["outs"] = tuple(map_arg(v) for v in new_meta["outs"])
            if ins.op == "asm":
                new_meta["inputs"] = tuple((map_arg(v), h) for v, h in new_meta["inputs"])
                new_meta["outputs"] = tuple((map_arg(v), h) for v, h in new_meta["outputs"])
            nb.instrs.append(Instr(ins.op, map_arg(ins.dst) if ins.dst is not None else None,
                                   tuple(map_arg(a) for a in ins.args), new_meta))
        term = b.term
        if term.op == "ret":
            for ret_dst, ret_src in zip(call_outs, term.args):
                src = map_arg(ret_src)
                nb.instrs.append(Instr("const" if isinstance(src, Imm) else "mov", ret_dst, (src,), {"line": line}))
            nb.term = Instr("jmp", None, (), {"target": cont_blk.id})
        else:
            t_meta = dict(term.meta)
            for key in ("target", "true", "false"):
                if key in t_meta and t_meta[key] is not None:
                    t_meta[key] = bmap[t_meta[key]]
            nb.term = Instr(term.op, map_arg(term.dst) if term.dst is not None else None,
                            tuple(map_arg(a) for a in term.args), t_meta)
        cloned_blocks.append(nb)
    caller.blocks[block_idx + 1:block_idx + 1] = [*cloned_blocks, cont_blk]


def _inline_functions(functions):
    for name in _compile_order(functions):
        caller = functions[name]
        b_idx = 0
        while b_idx < len(caller.blocks):
            block = caller.blocks[b_idx]
            for pos, ins in enumerate(block.instrs):
                if ins.op == "call":
                    callee = functions[ins.meta["callee"]]
                    if callee._inline:
                        _inline_one_call(caller, b_idx, pos, callee)
                        break
            else:
                b_idx += 1
    return functions


def _compile_variant(function, typed, target, config, interfaces, occupied, *,
                     park_budget=0, callee_depths=None, verify=True, _caches=None):
    options = dict(park_budget=park_budget, callee_depths=callee_depths, verify=verify)
    declaration = typed.functions[function.name]
    try:
        return _compile_function(function, declaration, target, config, interfaces,
                                 occupied.copy(), pool_private=False,
                                 _caches=None if _caches is None else _caches[False], **options)
    except AllocationError as error:
        if not config.spill_pool:
            raise AllocationError(f"{error} [private-pool mode]") from error
        # Check accesses eliminated by O as well as addresses folded by O.
        _reject_pool_constants(_inline_functions(_lower(typed))[function.name], config.spill_pool)
        _reject_pool_constants(function, config.spill_pool)
        try:
            return _compile_function(function, declaration, target, config, interfaces,
                                     occupied.copy(), pool_private=True,
                                     _caches=None if _caches is None else _caches[True], **options)
        except AllocationError as second_error:
            raise AllocationError(f"{second_error} [private-pool mode]") from second_error


def _select_variant(first, second, policy="smallest"):
    if first is None:
        return second
    if policy == "stack_first":
        return second if first._has_vreg_slots and second is not None else first
    if second is not None and second.bytes < first.bytes:
        return second
    return first


def _lower_sext(function, target):
    available = {(form.op, form.width) for form in target.forms}
    next_id = max((v.id for v in function._vregs), default=-1) + 1
    next_block_id = max((b.id for b in function.blocks), default=0) + 1
    index = 0
    while index < len(function.blocks):
        block = function.blocks[index]
        for pos, instruction in enumerate(block.instrs):
            if instruction.op != "sext" or instruction.dst is None:
                continue
            width = instruction.dst.width
            if ("sext", width) in available:
                continue
            src = instruction.args[0]
            meta = dict(instruction.meta)
            half = 1 << (src.width - 1)
            if ("xor", width) in available and ("sub", width) in available:
                z = VReg(next_id, width)
                t = VReg(next_id + 1, width)
                next_id += 2
                function._vregs.extend((z, t))
                block.instrs[pos:pos + 1] = [
                    Instr("zext", z, (src,), dict(meta)),
                    Instr("xor", t, (z, Imm(half, width)), dict(meta)),
                    Instr("sub", instruction.dst, (t, Imm(half, width)), dict(meta)),
                ]
                break
            mask_v = VReg(next_id, src.width)
            hi_v = VReg(next_id + 1, src.width)
            next_id += 2
            function._vregs.extend((mask_v, hi_v))
            neg_blk = Block(next_block_id, [], None)
            pos_blk = Block(next_block_id + 1, [], None)
            cont_blk = Block(next_block_id + 2, [], block.term)
            next_block_id += 3
            tail = block.instrs[pos + 1:]
            block.instrs[pos:] = [Instr("and", mask_v, (src, Imm(half, src.width)), dict(meta))]
            block.term = Instr("br", None, (mask_v, Imm(0, src.width)),
                               {"cond": "ne", "true": neg_blk.id, "false": pos_blk.id, "line": meta.get("line", 1)})
            neg_blk.instrs.append(Instr("const", hi_v, (Imm((1 << src.width) - 1, src.width),), dict(meta)))
            neg_blk.term = Instr("jmp", None, (), {"target": cont_blk.id})
            pos_blk.instrs.append(Instr("const", hi_v, (Imm(0, src.width),), dict(meta)))
            pos_blk.term = Instr("jmp", None, (), {"target": cont_blk.id})
            cont_blk.instrs = [Instr("pack", instruction.dst, (hi_v, src), dict(meta)), *tail]
            function.blocks.extend((neg_blk, pos_blk, cont_blk))
            break
        else:
            index += 1


def _has_native_var_shift(target, op, val_width, cnt_width):
    from .target import R
    classes = {c.name: c.members for c in target.classes}
    for form in target.forms:
        if form.op != op or form.width != val_width:
            continue
        b_op = next(o for o in form.operands if o.name == form.bind["b"])
        if isinstance(b_op, R) and _width(target, classes[b_op.cls][0]) == cnt_width:
            return True
    return False


def _lower_shifts(function, target):
    available = {(form.op, form.width) for form in target.forms}
    next_id = max((v.id for v in function._vregs), default=-1) + 1
    next_block_id = max((b.id for b in function.blocks), default=0) + 1
    # Phase 1: Lower runtime variable shifts lacking native R-operand form into guarded 1-bit loops.
    b_idx = 0
    while b_idx < len(function.blocks):
        block = function.blocks[b_idx]
        for pos, instruction in enumerate(block.instrs):
            if instruction.op not in ("shl", "shr", "ashr") or instruction.dst is None:
                continue
            if not isinstance(instruction.args[1], VReg):
                continue
            src, cnt_src = instruction.args
            width = instruction.dst.width
            if _has_native_var_shift(target, instruction.op, width, cnt_src.width):
                continue
            meta = dict(instruction.meta)
            line = meta.get("line", 1)
            res = VReg(next_id, width)
            next_id += 1
            function._vregs.append(res)
            use_full_16 = (
                cnt_src.width == 16
                and ("sub", 16) in available
                and ((("cmp", 16) in available and ("br", 0) in available) or ("br_cmp", 16) in available)
            )
            cnt_width = 16 if use_full_16 else 8
            cnt = VReg(next_id, cnt_width)
            next_id += 1
            function._vregs.append(cnt)
            sat_blk = Block(next_block_id, [], None)
            chk_blk = Block(next_block_id + 1, [], None)
            zero_blk = Block(next_block_id + 2, [], None)
            loop_blk = Block(next_block_id + 3, [], None)
            cont_blk = Block(next_block_id + 4, [], block.term)
            next_block_id += 5
            tail = block.instrs[pos + 1:]
            new_blocks = [sat_blk, chk_blk, zero_blk, loop_blk, cont_blk]
            if cnt_src.width == 16 and not use_full_16:
                hi_c = VReg(next_id, 8)
                next_id += 1
                function._vregs.append(hi_c)
                block.instrs[pos:] = [
                    Instr("mov", res, (src,), dict(meta)),
                    Instr("hi", hi_c, (cnt_src,), dict(meta)),
                    Instr("trunc", cnt, (cnt_src,), dict(meta)),
                ]
                block.term = Instr("br", None, (hi_c, Imm(0, 8)),
                                   {"cond": "ne", "true": sat_blk.id, "false": chk_blk.id, "line": line})
            else:
                block.instrs[pos:] = [
                    Instr("mov", res, (src,), dict(meta)),
                    Instr("mov", cnt, (cnt_src,), dict(meta)),
                ]
                block.term = Instr("jmp", None, (), {"target": chk_blk.id})
            chk_blk.term = Instr("br", None, (cnt, Imm(width, cnt_width)),
                                 {"cond": "geu", "true": sat_blk.id, "false": zero_blk.id, "line": line})
            zero_blk.term = Instr("br", None, (cnt, Imm(0, cnt_width)),
                                  {"cond": "eq", "true": cont_blk.id, "false": loop_blk.id, "line": line})
            loop_blk.instrs = [
                Instr(instruction.op, res, (res, Imm(1, width)), dict(meta)),
                Instr("sub", cnt, (cnt, Imm(1, cnt_width)), dict(meta)),
            ]
            loop_blk.term = Instr("br", None, (cnt, Imm(0, cnt_width)),
                                  {"cond": "ne", "true": loop_blk.id, "false": cont_blk.id, "line": line})
            if instruction.op == "ashr":
                sat_neg = Block(next_block_id, [], None)
                sat_pos = Block(next_block_id + 1, [], None)
                next_block_id += 2
                new_blocks.extend((sat_neg, sat_pos))
                if ("and", width) in available:
                    msb_v = VReg(next_id, width)
                    next_id += 1
                    function._vregs.append(msb_v)
                    sat_blk.instrs = [Instr("and", msb_v, (res, Imm(1 << (width - 1), width)), dict(meta))]
                    sat_blk.term = Instr("br", None, (msb_v, Imm(0, width)),
                                         {"cond": "ne", "true": sat_neg.id, "false": sat_pos.id, "line": line})
                else:
                    sat_blk.term = Instr("br", None, (res, Imm(0, width)),
                                         {"cond": "lts", "true": sat_neg.id, "false": sat_pos.id, "line": line})
                sat_neg.instrs = [Instr("const", res, (Imm((1 << width) - 1, width),), dict(meta))]
                sat_neg.term = Instr("jmp", None, (), {"target": cont_blk.id})
                sat_pos.instrs = [Instr("const", res, (Imm(0, width),), dict(meta))]
                sat_pos.term = Instr("jmp", None, (), {"target": cont_blk.id})
            else:
                sat_blk.instrs = [Instr("const", res, (Imm(0, width),), dict(meta))]
                sat_blk.term = Instr("jmp", None, (), {"target": cont_blk.id})
            cont_blk.instrs = [Instr("mov", instruction.dst, (res,), dict(meta)), *tail]
            function.blocks.extend(new_blocks)
            break
        else:
            b_idx += 1

    # Phase 2: Lower constant shr (via ashr + mask) and constant ashr (via xor + shr + sub) when native forms are absent.
    b_idx = 0
    while b_idx < len(function.blocks):
        block = function.blocks[b_idx]
        rewritten = []
        split_added = False
        for pos, instruction in enumerate(block.instrs):
            if instruction.op == "shr" and isinstance(instruction.args[1], Imm):
                width = instruction.dst.width
                if ("shr", width) not in available and ("ashr", width) in available and ("and", width) in available:
                    shift = instruction.args[1].value
                    if shift == 0:
                        rewritten.append(Instr("mov", instruction.dst, (instruction.args[0],), dict(instruction.meta)))
                    elif shift >= width:
                        rewritten.append(Instr("const", instruction.dst, (Imm(0, width),), dict(instruction.meta)))
                    else:
                        tmp = VReg(next_id, width)
                        next_id += 1
                        function._vregs.append(tmp)
                        mask = (1 << (width - shift)) - 1
                        rewritten.append(Instr("ashr", tmp, instruction.args, dict(instruction.meta)))
                        rewritten.append(Instr("and", instruction.dst, (tmp, Imm(mask, width)), dict(instruction.meta)))
                    continue
            if instruction.op == "ashr" and isinstance(instruction.args[1], Imm):
                width = instruction.dst.width
                if ("ashr", width) not in available and ("shr", width) in available and ("xor", width) in available and ("sub", width) in available:
                    shift = instruction.args[1].value
                    src = instruction.args[0]
                    meta = dict(instruction.meta)
                    if shift == 0:
                        rewritten.append(Instr("mov", instruction.dst, (src,), meta))
                        continue
                    msb = 1 << (width - 1)
                    if shift < width:
                        t1 = VReg(next_id, width)
                        t2 = VReg(next_id + 1, width)
                        next_id += 2
                        function._vregs.extend((t1, t2))
                        rewritten.append(Instr("xor", t1, (src, Imm(msb, width)), meta))
                        rewritten.append(Instr("shr", t2, (t1, Imm(shift, width)), meta))
                        rewritten.append(Instr("sub", instruction.dst, (t2, Imm(msb >> shift, width)), meta))
                        continue
            rewritten.append(instruction)
        block.instrs = rewritten
        if not split_added:
            b_idx += 1


def _lower_libcalls(function, target, libcalls_used):
    native = {(form.op, form.width) for form in target.forms}
    libcalls = target.libcalls or {}
    for block in function.blocks:
        rewritten = []
        for instruction in block.instrs:
            if instruction.op in ("mul", "div", "mod", "sdiv", "smod") and instruction.dst is not None:
                width = instruction.dst.width
                spec = libcalls.get((instruction.op, width))
                use_libcall = spec is not None and (not function._inline_ops or (instruction.op, width) not in native)
                if use_libcall:
                    name = spec["name"]
                    libcalls_used[name] = {
                        "args": tuple(spec["args"]),
                        "ret": spec["ret"],
                        "preserves": spec.get("preserves", ()),
                        "clobbers": spec["clobbers"],
                    }
                    rewritten.append(Instr("call", instruction.dst, instruction.args, {"callee": name, "line": instruction.meta["line"]}))
                    continue
                if (instruction.op, width) not in native:
                    raise UnsupportedError(f"{function.name}:{instruction.meta['line']}: ({instruction.op}, {width}) has no native form or libcall")
            rewritten.append(instruction)
        block.instrs = rewritten


def _format_abi_loc(loc):
    if isinstance(loc, tuple):
        return "(" + ", ".join(_format_abi_loc(item) for item in loc) + ")"
    if hasattr(loc, "space"):
        return f"{loc.space}:{loc.addr:#x}"
    return str(loc)


def _compile_one(function, typed, target, config, interfaces, occupied, depths, *,
                 verify=True, _caches=None):
    try_park = config.park_depth > 0 and config.park_policy != "slot_first"
    first = second = error = None
    try:
        first = _compile_variant(function, typed, target, config, interfaces, occupied,
                                 callee_depths=depths, verify=verify, _caches=_caches)
    except (AllocationError, ConfigError, UnsupportedError) as exc:
        if not try_park:
            raise
        error = exc
    if try_park and (first is None or first._has_vreg_slots):
        try:
            second = _compile_variant(function, typed, target, config, interfaces, occupied,
                                      park_budget=config.park_depth, callee_depths=depths,
                                      verify=verify, _caches=_caches)
        except (AllocationError, ConfigError, UnsupportedError):
            pass
    fn = _select_variant(first, second, config.park_policy)
    if fn is None:
        raise error
    return fn


def _exceeds_reg_capacity(function, target):
    if any(loc is not None and not isinstance(loc, str)
           for locs in target.abi.arg_locs.values() for loc in locs):
        return False
    if any(loc is not None and not isinstance(loc, str)
           for loc in function.abi.get("args", ())):
        return False
    _, _, points = _live(function)
    reg_bits = {r.name: r.bits for r in target.regs}
    total_bits = sum(reg_bits.values())
    all_names = [r.name for r in (*target.regs, *target.aliases)]
    widths = {v.width for live in points.values() for v in live}
    max_count = {}
    for width in widths:
        covered = set().union(*(units(target, name) for name in all_names if _width(target, name) == width))
        max_count[width] = sum(reg_bits[unit] for unit in covered) // width if covered else 0
    for live in points.values():
        if sum(v.width for v in live) > total_bits:
            return True
        for width in widths:
            if sum(1 for v in live if v.width == width) > max_count[width]:
                return True
    return False


def _compile_auto_abi(function, typed, target, config, interfaces, occupied, depths):
    pinned_args = "args" in function._abi_pinned
    pinned_ret = "ret" in function._abi_pinned
    pinned_preserves = "preserves" in function._abi_pinned
    orig_abi = dict(function.abi)
    if pinned_args and (pinned_ret or not isinstance(function.ret_width, int)):
        res = _compile_one(function, typed, target, config, interfaces, occupied, depths)
        return replace(res, abi=orig_abi, _auto_abi=True)

    shared_caches = {False: {}, True: {}}
    reg_order = {r.name: idx for idx, r in enumerate((*target.regs, *target.aliases))}
    callee_saved_set = frozenset(target.abi.callee_saved)
    all_regs = (*target.regs, *target.aliases)
    pinned_regs = set()
    for block in function.blocks:
        for instruction in block.instrs:
            if instruction.op == "call":
                iface = interfaces.get(instruction.meta["callee"], {})
                for loc in (*iface.get("args", ()), *_ret_locs(iface),
                            *iface.get("preserves", ()), *iface.get("clobbers", ())):
                    if isinstance(loc, str):
                        pinned_regs.add(loc)
            elif instruction.op == "asm":
                for _, hint in (*instruction.meta.get("inputs", ()), *instruction.meta.get("outputs", ())):
                    if isinstance(hint, str):
                        pinned_regs.add(hint)
                for reg in instruction.meta.get("clobbers", ()):
                    if isinstance(reg, str):
                        pinned_regs.add(reg)
    clobber_forms = {
        r.name: frozenset(
            f.id for f in target.forms
            if f.clobbers and (units(target, r.name) & set().union(*(units(target, c) for c in f.clobbers)))
        )
        for r in all_regs
    }

    def _reg_sig(loc):
        if not isinstance(loc, str) or loc in pinned_regs:
            return ("pin", loc)
        u = units(target, loc)
        return (
            frozenset(c.name for c in target.classes if loc in c.members),
            loc in callee_saved_set,
            len(u),
            any(loc != other.name and (u & units(target, other.name)) for other in all_regs),
            clobber_forms[loc],
        )

    def _rank(loc, width):
        cands = target.abi.arg_locs.get(width, ())
        if loc in cands:
            return (0, cands.index(loc))
        if isinstance(loc, str):
            return (1, reg_order.get(loc, len(reg_order)))
        return (2, 0)

    def _abi_rank(args_tuple, ret_loc):
        score = [_rank(loc, param.width) for loc, param in zip(args_tuple, function.params)]
        if isinstance(function.ret_width, int) and ret_loc is not None:
            score.append(_rank(ret_loc, function.ret_width))
        return tuple(score)

    if isinstance(function.ret_width, int) and not pinned_ret:
        ret_cands = []
        for loc in target.abi.arg_locs.get(function.ret_width, ()):
            if isinstance(loc, str) and loc not in ret_cands:
                ret_cands.append(loc)
        default_ret = target.abi.ret_locs.get(function.ret_width)
        if default_ret is not None and default_ret not in ret_cands:
            ret_cands.append(default_ret)
        if orig_abi["ret"] is not None and orig_abi["ret"] not in ret_cands:
            ret_cands.insert(0, orig_abi["ret"])
    else:
        ret_cands = [orig_abi["ret"]]

    seen = set()
    best_res = best_abi = best_rank = last_error = None

    def _try_abi(cand_args, cand_ret):
        nonlocal best_res, best_abi, best_rank, last_error
        key = (cand_args, cand_ret)
        if key in seen:
            return False
        seen.add(key)
        if any(loc is None for loc in cand_args):
            return False
        used_units = set()
        for loc in cand_args:
            loc_units = units(target, loc)
            if loc_units & used_units:
                return False
            used_units.update(loc_units)
        if cand_ret is None:
            ret_units = set()
        elif isinstance(cand_ret, tuple):
            ret_units = set().union(*(units(target, r) for r in cand_ret))
        else:
            ret_units = units(target, cand_ret)
        if pinned_preserves:
            cand_preserves = orig_abi["preserves"]
            if ret_units and any(units(target, p) & ret_units for p in cand_preserves):
                return False
        else:
            cand_preserves = tuple(
                r for r in target.abi.callee_saved if not (units(target, r) & ret_units)
            )
        cand_abi = {
            "args": cand_args,
            "ret": cand_ret,
            "preserves": cand_preserves,
            "clobbers": orig_abi["clobbers"],
        }
        function.abi = cand_abi
        trial_ifaces = {**interfaces, function.name: dict(cand_abi)}
        try:
            res = _compile_one(
                function, typed, target, config, trial_ifaces, occupied, depths,
                verify=False, _caches=shared_caches,
            )
        except (AllocationError, ConfigError, UnsupportedError) as exc:
            last_error = exc
            return False
        rank = _abi_rank(cand_args, cand_ret)
        if best_res is None or (res.bytes, rank) < (best_res.bytes, best_rank):
            best_res, best_abi, best_rank = res, cand_abi, rank
            return True
        return False

    def _sweep_ret(args_tuple):
        seen_ret_sigs = set()
        for rloc in ret_cands:
            rsig = (
                _reg_sig(rloc),
                tuple(isinstance(a, str) and bool(units(target, rloc) & units(target, a)) for a in args_tuple)
                if isinstance(rloc, str) else (),
            )
            if rsig in seen_ret_sigs:
                continue
            seen_ret_sigs.add(rsig)
            _try_abi(args_tuple, rloc)

    cur_args, cur_ret = orig_abi["args"], orig_abi["ret"]
    _try_abi(cur_args, cur_ret)
    if (best_res is None and not config.spill_pool and not config.park_depth
            and isinstance(last_error, AllocationError)
            and _exceeds_reg_capacity(function, target)):
        function.abi = orig_abi
        raise last_error
    if best_abi is not None:
        cur_args, cur_ret = best_abi["args"], best_abi["ret"]

    if not pinned_ret and isinstance(function.ret_width, int):
        _sweep_ret(cur_args)
        if best_abi is not None:
            cur_args, cur_ret = best_abi["args"], best_abi["ret"]

    if not pinned_args and function.params:
        for idx, param in enumerate(function.params):
            tried_unused_sigs = set()
            for cand_reg in target.abi.arg_locs.get(param.width, ()):
                if not isinstance(cand_reg, str) or cand_reg == cur_args[idx]:
                    continue
                cand_units = units(target, cand_reg)
                conflicts = [
                    j for j in range(len(cur_args))
                    if j != idx and cur_args[j] is not None and (units(target, cur_args[j]) & cand_units)
                ]
                if not conflicts:
                    ret_overlap = isinstance(cur_ret, str) and bool(cand_units & units(target, cur_ret))
                    sig = (_reg_sig(cand_reg), ret_overlap)
                    if sig in tried_unused_sigs:
                        continue
                    tried_unused_sigs.add(sig)
                    new_args = (*cur_args[:idx], cand_reg, *cur_args[idx + 1:])
                elif len(conflicts) == 1:
                    j = conflicts[0]
                    cur_i = cur_args[idx]
                    if (function.params[j].width != param.width or cur_i is None or
                            any(units(target, cur_args[k]) & units(target, cur_i)
                                for k in range(len(cur_args)) if k not in (idx, j))):
                        continue
                    same_sig = _reg_sig(cand_reg) == _reg_sig(cur_i)
                    ret_overlap = isinstance(cur_ret, str) and bool(
                        units(target, cur_ret) & (cand_units | units(target, cur_i))
                    )
                    if same_sig and not ret_overlap:
                        continue
                    lst = list(cur_args)
                    lst[idx], lst[j] = cand_reg, cur_i
                    new_args = tuple(lst)
                else:
                    continue
                orig_cur_i = cur_args[idx]
                if _try_abi(new_args, cur_ret):
                    cur_args, cur_ret = best_abi["args"], best_abi["ret"]
                if (not pinned_ret and isinstance(function.ret_width, int)
                        and cand_reg in ret_cands and cand_reg != cur_ret):
                    if ((not conflicts and _reg_sig(cand_reg) != _reg_sig(cur_ret))
                            or (isinstance(cur_ret, str)
                                and bool(units(target, cur_ret) & units(target, orig_cur_i)))):
                        if _try_abi(new_args, cand_reg):
                            cur_args, cur_ret = best_abi["args"], best_abi["ret"]
        if not pinned_ret and isinstance(function.ret_width, int):
            _sweep_ret(cur_args)
            if best_abi is not None:
                cur_args, cur_ret = best_abi["args"], best_abi["ret"]

    if best_res is None:
        function.abi = orig_abi
        if last_error is not None:
            raise last_error
        _compile_one(function, typed, target, config, interfaces, occupied, depths)
    function.abi = best_abi
    verified_res = _compile_one(
        function, typed, target, config, {**interfaces, function.name: dict(best_abi)},
        occupied, depths, verify=True, _caches=shared_caches,
    )
    return replace(verified_res, abi=best_abi, _auto_abi=True)


def compile_source(source, target, config, filename="<source>"):
    effective_target = _filter_target(target, config.disabled_forms)
    typed = _parse(source, effective_target, filename)
    functions = _inline_functions(_lower(typed))
    _validate_config(target, config, functions)
    libcalls_used = {}
    for function in functions.values():
        if not function._external and not function._inline:
            _optimize(function)
            _lower_libcalls(function, effective_target, libcalls_used)
            _lower_sext(function, effective_target)
            _fold_bswap(function, effective_target)
            _lower_shifts(function, effective_target)
            _widen_comparisons(function, effective_target)
            _fold_bit_ops(function, effective_target)
            _fold_bit_branches(function, effective_target)
            _fold_dec_branches(function, effective_target)
            if config.split_live_ranges:
                _split_live_ranges(function)
    interfaces = {name: dict(fn.abi) for name, fn in functions.items()}
    interfaces.update(libcalls_used)
    compiled, occupied = {}, set()
    for name in _compile_order(functions):
        function = functions[name]
        if function._inline:
            continue
        depths = {callee: result._push_depth for callee, result in compiled.items()} if config.park_depth else None
        if function._auto_abi:
            fn = _compile_auto_abi(function, typed, effective_target, config, interfaces, occupied, depths)
        else:
            fn = replace(_compile_one(function, typed, effective_target, config, interfaces, occupied, depths),
                         abi=dict(function.abi))
        for space, address, count in fn.slots:
            occupied.update((space, cell) for cell in range(address, address + count))
        compiled[name] = fn
        interfaces[name] = dict(function.abi)
        interfaces[name]["clobbers"] = fn.clobbers
    ordered = {name: compiled[name] for name in functions if name in compiled}
    owners = {name: f"extern {name}" for name, function in functions.items() if function._external}
    for name in libcalls_used:
        owners.setdefault(name, f"libcall {name}")
    for function in ordered.values():
        for instruction in function.mir:
            symbol = instruction._label
            if symbol is None:
                continue
            if symbol in owners:
                raise UnsupportedError(f"{function.name}: symbol {symbol!r} conflicts between {owners[symbol]} and function {function.name}")
            owners[symbol] = f"function {function.name}"
    src_lines = source.splitlines()
    assembly = []
    for fn in ordered.values():
        lines = []
        if config.comments:
            slots_text = " ".join(f"{s}:{a:#x}+{n}" for s, a, n in fn.slots) or "-"
            lines.append(f"{effective_target.comment} fn {fn.name}: {fn.bytes} bytes; clobbers: {' '.join(fn.clobbers)}; slots: {slots_text}")
            if fn._auto_abi and fn.abi is not None:
                args_text = ", ".join(_format_abi_loc(loc) for loc in fn.abi["args"])
                ret_text = _format_abi_loc(fn.abi["ret"]) if fn.abi["ret"] is not None else "None"
                preserves_text = ", ".join(fn.abi.get("preserves", ())) or "-"
                lines.append(f"{effective_target.comment} abi: args=({args_text}) ret={ret_text} preserves=({preserves_text})")
        ir_blocks = {b.id: b for b in fn._ir.blocks} if config.comments and config.source_lines else {}
        last_src_line = None
        for instruction in fn.mir:
            if ir_blocks and instruction._origin is not None and instruction._label is None:
                bid, pos = instruction._origin
                if bid in ir_blocks and 0 <= pos:
                    seq = (*ir_blocks[bid].instrs, ir_blocks[bid].term)
                    if pos < len(seq):
                        line_no = seq[pos].meta.get("line")
                        if isinstance(line_no, int) and 1 <= line_no <= len(src_lines) and line_no != last_src_line:
                            lines.append(f"{effective_target.comment} {line_no}: {src_lines[line_no - 1].rstrip()}")
                            last_src_line = line_no
            lines.append(_render(instruction, effective_target))
        assembly.append("\n".join(lines))
    return CompileResult("\n\n".join(assembly) + ("\n" if assembly else ""), ordered)


def compile_file(path, target, config):
    try:
        source=Path(path).read_text(encoding="utf-8")
    except (OSError,UnicodeError) as exc:
        raise SourceError(f"{path}:1: cannot read source: {exc}") from exc
    return compile_source(source,target,config,str(path))
