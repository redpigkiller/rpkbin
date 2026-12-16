"""Generic bridge between mcucc targets and isasim MCU assemblers."""

from ..isasim.assembler import assemble
from .target import Form, I, M, P, R, T


def _space_addr_bits(mcu):
    try:
        desc = mcu.describe()
        return {s.name: (s.size - 1).bit_length() for s in desc.spaces}
    except Exception:
        return {name: (meta["size"] - 1).bit_length() for name, meta in mcu._spaces.items()}


def _format_imm(operand, value, imm_format):
    if imm_format == "hex":
        return hex(value)
    if imm_format == "hex_pad":
        return "0x" + format(value, f"0{(operand.bits + 3) // 4}x")
    return str(value) if value < 10 else hex(value)


def _format_mem(operand, value, space_bits):
    addr = value.addr if hasattr(value, "addr") else value
    width = operand.bits or space_bits[operand.space]
    return "0x" + format(addr, f"0{(width + 3) // 4}x")


def _assemble_text(mcu, org, body):
    indented = "\n".join("    " + line for line in body.split("\n"))
    assembled = assemble(mcu, f".ORG 0x{org:x}\n{indented}\n")
    if not assembled.cells:
        return ()
    start = min(assembled.cells)
    stop = max(assembled.cells)
    return tuple(assembled.cells[addr] for addr in range(start, stop + 1))


def isasim_encoder(mcu, form_asm, *, operands=(), imm_format="auto", base_addr=0, raw_int_operands=()):
    """Build a cached cell encoder callable backed by rpkbin.isasim."""
    operand_list = tuple(operands)
    raw_names = frozenset(raw_int_operands)
    space_bits = _space_addr_bits(mcu)
    target_op = next((o for o in operand_list if isinstance(o, T)), None)
    cache = {}
    instr_bytes = None

    def _render_body(values, target_text=None):
        fmt_values = {}
        for operand in operand_list:
            value = values[operand.name]
            if isinstance(operand, I):
                fmt_values[operand.name] = str(value) if operand.name in raw_names else _format_imm(operand, value, imm_format)
            elif isinstance(operand, M):
                fmt_values[operand.name] = _format_mem(operand, value, space_bits)
            elif isinstance(operand, T):
                fmt_values[operand.name] = target_text if target_text is not None else f"0x{value:x}"
            else:
                fmt_values[operand.name] = value
        return form_asm.format(**fmt_values)

    def encode(values):
        nonlocal instr_bytes
        key = tuple(
            (k, (v.space, v.addr, v.n) if hasattr(v, "addr") else v)
            for k, v in sorted(values.items())
        )
        cached = cache.get(key)
        if cached is not None:
            return cached
        if target_op is not None and target_op.rel_bits is not None:
            if instr_bytes is None:
                probe_org = 1 << target_op.rel_bits
                probe_cells = _assemble_text(mcu, probe_org, _render_body(values, f"0x{probe_org:x}"))
                instr_bytes = len(probe_cells)
            disp = values[target_op.name]
            anchor = instr_bytes if target_op.base == "end" else 0
            org = max(base_addr, -disp - anchor)
            dest = org + disp + anchor
            cells = _assemble_text(mcu, org, _render_body(values, f"0x{dest:x}"))
        else:
            cells = _assemble_text(mcu, base_addr, _render_body(values))
        cache[key] = cells
        return cells

    return encode


def _sample_values(operands, classes, sample):
    values = {}
    for operand in operands:
        if sample and operand.name in sample:
            values[operand.name] = sample[operand.name]
        elif isinstance(operand, (R, P)):
            if not classes or operand.cls not in classes:
                raise ValueError(f"operand {operand.name!r}: missing class members for {operand.cls!r}")
            values[operand.name] = classes[operand.cls][0]
        elif isinstance(operand, I):
            values[operand.name] = operand.values[0] if operand.values else 0
        elif isinstance(operand, (M, T)):
            values[operand.name] = 0
    return values


def isasim_form(mcu, form_id, op, width, operands, bind, asm, *, classes=None,
                imm_format="auto", flags_read=None, flags_write=None, clobbers=(), steps=1, sample=None, cond=None):
    """Construct a validated Form with length and encoder derived from isasim."""
    raw_names = (bind["b"],) if op in ("br_bit", "bset", "bclr") and "b" in bind else ()
    encode = isasim_encoder(mcu, asm, operands=operands, imm_format=imm_format, raw_int_operands=raw_names)
    probe = _sample_values(operands, classes, sample)
    nbytes = len(encode(probe))
    return Form(
        form_id, op, width, operands, bind, nbytes, asm,
        flags_read=flags_read, flags_write=flags_write, clobbers=clobbers, encode=encode, steps=steps, cond=cond,
    )
