"""Canonical unsigned arithmetic shared by compiler verification."""

from types import MappingProxyType


_MSB0_FLAGS = frozenset(("borrow_msb0", "nborrow_msb0"))
_SIGNED_BORROW_FLAGS = frozenset(("borrow_signed", "nborrow_signed"))
_BORROW_FLAGS = _MSB0_FLAGS | {"borrow", "nborrow"}
_FLAG_RELATIONS = MappingProxyType({
    "zero": ("ne", "eq"),
    "borrow": ("geu", "ltu"),
    "nborrow": ("ltu", "geu"),
    "borrow_msb0": ("geu", "ltu"),
    "nborrow_msb0": ("ltu", "geu"),
    "borrow_signed": ("ges", "lts"),
    "nborrow_signed": ("lts", "ges"),
})


def _signed(value, width):
    mask = (1 << width) - 1
    value &= mask
    return value - (1 << width) if value & (1 << (width - 1)) else value


def evaluate(op, width, a, b=None):
    mask = (1 << width) - 1
    if op in ("mov", "const"):
        result = a
    elif op == "add":
        result = a + b
    elif op in ("sub", "cmp"):
        result = a - b
    elif op == "mul":
        result = a * b
    elif op == "and":
        result = a & b
    elif op == "or":
        result = a | b
    elif op == "xor":
        result = a ^ b
    elif op == "not":
        result = ~a
    elif op == "neg":
        result = -a
    elif op == "shl":
        result = 0 if b >= width else a << b
    elif op == "shr":
        result = 0 if b >= width else a >> b
    elif op == "ashr":
        sign_bit = a & (1 << (width - 1))
        if b >= width:
            result = mask if sign_bit else 0
        else:
            signed = a - (1 << width) if sign_bit else a
            result = signed >> b
    elif op == "zext":
        result = a & ((1 << (width // 2)) - 1)
    elif op == "sext":
        half = width // 2
        low_mask = (1 << half) - 1
        result = (a & low_mask) | ((mask ^ low_mask) if (a & (1 << (half - 1))) else 0)
    elif op == "trunc":
        result = a & mask
    elif op == "hi":
        result = (a >> width) & mask
    elif op == "bset":
        result = a | (1 << b)
    elif op == "bclr":
        result = a & ~(1 << b)
    elif op == "bswap":
        low_mask = (1 << 8) - 1
        result = ((a & low_mask) << 8) | ((a >> 8) & low_mask)
    elif op == "br_dec":
        result = a - 1
    else:
        raise ValueError(f"operation {op!r}: no numeric semantics")
    return result & mask


def flag_value(word, op, width, a, b, result):
    if word == "undef":
        return None
    if word == "zero":
        return int(result == 0)
    if word == "carry" and op == "add":
        return int(a + b >= 1 << width)
    if word in _BORROW_FLAGS and op in ("sub", "cmp"):
        if word in _MSB0_FLAGS and max(a, b) >= 1 << (width - 1):
            return None
        return int((a < b) == (word in ("borrow", "borrow_msb0")))
    if word in _SIGNED_BORROW_FLAGS and op in ("sub", "cmp"):
        return int((_signed(a, width) < _signed(b, width)) == (word == "borrow_signed"))
    if word == "shift_out" and op in ("shl", "shr", "ashr") and b:
        return (a >> (width - b if op == "shl" else b - 1)) & 1
    raise ValueError(f"flag word {word!r}: incompatible operation {op!r}")


def condition_holds(cond, a, b, width):
    mask = (1 << width) - 1
    a, b = a & mask, b & mask
    if cond == "eq":
        return a == b
    if cond == "ne":
        return a != b
    if cond == "ltu":
        return a < b
    if cond == "geu":
        return a >= b
    if cond == "gtu":
        return a > b
    if cond == "leu":
        return a <= b
    sa, sb = _signed(a, width), _signed(b, width)
    if cond == "lts":
        return sa < sb
    if cond == "les":
        return sa <= sb
    if cond == "gts":
        return sa > sb
    if cond == "ges":
        return sa >= sb
    raise ValueError(f"condition {cond!r}: unknown condition")
