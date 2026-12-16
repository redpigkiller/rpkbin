"""Declared stack groups and private-slot alternatives for boundary saves."""

from .expand import MInstr, _conflicts, _move, _writes
from .target import R, RegLoc, _width, units


def _save_plans(ctx, location, slot, width, protected, restored, destination, pushed, *, prologue_scratch=frozenset()):
    source = ctx._units(location)
    pushed_regs = {p for p in pushed if isinstance(p, str)}
    result = []
    names = []
    for form in ctx.target.forms:
        if form.op == "push":
            operand = next(o for o in form.operands if isinstance(o, R))
            names.extend(ctx.classes[operand.cls])
    ordered_names = sorted(set(names), key=lambda n: (len(units(ctx.target, n)), ctx.reg_order[n]))
    direct_found = False
    for name in ordered_names:
        covered = units(ctx.target, name)
        if not source <= covered or covered & destination:
            continue
        if name in pushed_regs:
            return [((), (), name, covered)]
        if any(covered & units(ctx.target, other) for other in pushed_regs):
            continue
        pairs = []
        for push in ctx.forms.get(("push", _width(ctx.target, name)), ()):
            pin = next(o for o in push.operands if isinstance(o, R))
            if name not in ctx.classes[pin.cls]:
                continue
            before = MInstr(push, {pin.name: name})
            if _conflicts(ctx, _writes(ctx, before), protected):
                continue
            for pop in ctx.forms.get(("pop", push.width), ()):
                pout = next(o for o in pop.operands if isinstance(o, R))
                if name not in ctx.classes[pout.cls]:
                    continue
                after = MInstr(pop, {pout.name: name})
                if not _conflicts(ctx, _writes(ctx, after), restored):
                    pairs.append((before, after))
        if pairs:
            direct_found = True
            for before, after in sorted(pairs, key=lambda p: ctx._key(p)):
                result.append(((before,), (after,), name, covered))
            break
    if not direct_found and isinstance(location, RegLoc):
        for carrier in ordered_names:
            if _width(ctx.target, carrier) != width:
                continue
            covered_c = units(ctx.target, carrier)
            if covered_c & (source | destination | restored | protected):
                continue
            reused = carrier in pushed_regs
            if not reused and any(covered_c & units(ctx.target, other) for other in pushed_regs):
                continue
            to_c = _move(ctx, location, RegLoc(carrier), width, protected, set())
            from_c = _move(ctx, RegLoc(carrier), location, width, restored, set())
            if to_c is None or from_c is None:
                continue
            for push in ctx.forms.get(("push", width), ()):
                pin = next(o for o in push.operands if isinstance(o, R))
                if carrier not in ctx.classes[pin.cls]:
                    continue
                before_c = MInstr(push, {pin.name: carrier})
                for pop in ctx.forms.get(("pop", width), ()):
                    pout = next(o for o in pop.operands if isinstance(o, R))
                    if carrier not in ctx.classes[pout.cls]:
                        continue
                    after_c = MInstr(pop, {pout.name: carrier})
                    if reused:
                        before_seq = (*to_c, before_c)
                        after_seq = (after_c, *from_c)
                        group = ("indirect", location.name)
                        cov = source
                    else:
                        before_seq = (before_c, *to_c, before_c)
                        after_seq = (after_c, *from_c, after_c)
                        group = carrier
                        cov = source | covered_c
                    if any(_conflicts(ctx, _writes(ctx, m), protected) for m in before_seq):
                        continue
                    if any(_conflicts(ctx, _writes(ctx, m), restored) for m in after_seq):
                        continue
                    result.append((before_seq, after_seq, group, cov))
        if not result and prologue_scratch and pushed_regs:
            for save_c in ordered_names:
                if _width(ctx.target, save_c) != width:
                    continue
                sc_units = units(ctx.target, save_c)
                if not sc_units <= prologue_scratch or sc_units & (source | protected):
                    continue
                to_c = _move(ctx, location, RegLoc(save_c), width, protected, set())
                if to_c is None:
                    continue
                for rest_c in ordered_names:
                    if rest_c not in pushed_regs or _width(ctx.target, rest_c) != width:
                        continue
                    rc_units = units(ctx.target, rest_c)
                    if rc_units & (source | destination | restored):
                        continue
                    from_c = _move(ctx, RegLoc(rest_c), location, width, restored, set())
                    if from_c is None:
                        continue
                    for push in ctx.forms.get(("push", width), ()):
                        pin = next(o for o in push.operands if isinstance(o, R))
                        if save_c not in ctx.classes[pin.cls]:
                            continue
                        before_seq = (*to_c, MInstr(push, {pin.name: save_c}))
                        if any(_conflicts(ctx, _writes(ctx, m), protected) for m in before_seq):
                            continue
                        for pop in ctx.forms.get(("pop", width), ()):
                            pout = next(o for o in pop.operands if isinstance(o, R))
                            if rest_c not in ctx.classes[pout.cls]:
                                continue
                            after_seq = (MInstr(pop, {pout.name: rest_c}), *from_c)
                            if not any(_conflicts(ctx, _writes(ctx, m), restored) for m in after_seq):
                                result.append((before_seq, after_seq, ("indirect", location.name), source))
    before = _move(ctx, location, slot, width, set(), protected)
    after = _move(ctx, slot, location, width, restored, set())
    if before is not None and after is not None:
        result.append((tuple(before), tuple(after), None, source))
    return sorted(result, key=lambda p: (sum(m.bytes for m in (*p[0], *p[1])), int(p[2] is None), ctx._key((*p[0], *p[1]))))
