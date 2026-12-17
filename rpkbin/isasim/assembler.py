"""Native single-source assembly and self-contained program bundles."""

from __future__ import annotations

import ast as _ast
import hashlib as _hashlib
import json as _json
import operator as _operator
import os
import re as _re
import string as _string
from collections.abc import Iterable as _Iterable
from collections.abc import Mapping as _Mapping
from dataclasses import dataclass as _dataclass
from pathlib import Path as _Path

from .errors import AssemblyError, LoadError
from .mcu import MCU, Operand, _DEFAULT_DIALECT, _IDENTIFIER, _operand_bounds
from ._preprocess import (
    _CurrentAddr,
    _Preprocessor,
    _ShortCircuitOp,
    _check_symbol_name,
    _constant_or_set,
    _label,
    _parse_expression,
    _read_source_file,
    _strip_comment,
)


def _canonical(value):
    return _json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _digest(value):
    return _hashlib.sha256(value.encode("utf-8")).hexdigest()


def _operand_payload(op):
    data = {"signed": op.signed, "relative": op.relative}
    if op.names is not None:
        data["names"] = list(op.names.items())
    if op.range is not None:
        data["range"] = op.range
    if op.scale != 1:
        data["scale"] = op.scale
    if op.bias != 0:
        data["bias"] = op.bias
    if op.fixed is not None:
        data["fixed"] = op.fixed
    if op.ignored:
        data["ignored"] = True
    return data


def _instruction_payload(ins):
    syntaxes = ins.get("syntaxes")
    if syntaxes is None:
        raw = ins["syntax"]
        syntaxes = (raw,) if isinstance(raw, str) else tuple(raw)
    data = {
        "pattern": ins["compiled"],
        "syntax": syntaxes[0] if len(syntaxes) == 1 else list(syntaxes),
        "name": ins["name"],
        "cycles": ins["cycles"],
        "operands": {
            key: _operand_payload(op) for key, op in ins.get("operands", {}).items()
        },
    }
    if ins["overrides"]:
        data["overrides"] = ins["overrides"]
    if ins["kind"] is not None:
        data["kind"] = ins["kind"]
    return data


def _dialect_payload(dialect):
    if dialect == _DEFAULT_DIALECT:
        return None
    data = {
        "suffix_radix": dialect.suffix_radix,
        "allow_alpha_leading_hex": dialect.allow_alpha_leading_hex,
        "prefix_radix": dialect.prefix_radix,
        "char_literals": dialect.char_literals,
        "allow_const_hash_prefix": dialect.allow_const_hash_prefix,
        "allow_double_eq_const": dialect.allow_double_eq_const,
        "allow_dotless_directives": dialect.allow_dotless_directives,
        "allow_slash_division": dialect.allow_slash_division,
        "current_addr_symbol": dialect.current_addr_symbol,
        "comment_prefixes": list(dialect.comment_prefixes),
        "source_encodings": list(dialect.source_encodings),
        "endian": dialect.endian,
        "case_sensitive_names": dialect.case_sensitive_names,
    }
    if dialect.noop_directives:
        data["noop_directives"] = list(dialect.noop_directives)
    if dialect.undefined_if_as_zero:
        data["undefined_if_as_zero"] = True
    return data


def _pseudo_payload(pseudo):
    data = {
        "syntax": pseudo["syntax"],
        "expansion": list(pseudo["compiled_expansion"]),
    }
    ops = pseudo.get("operands", {})
    if ops:
        data["operands"] = {
            key: _operand_payload(op) for key, op in ops.items()
        }
    return data


def _isa_hash(mcu):
    payload = {
        "name": mcu._name,
        "spaces": list(mcu._spaces.values()),
        "registers": list(mcu._registers.values()),
        "irqs": mcu._irqs,
        "policies": mcu._policies,
        "description": getattr(mcu, "_description_sha256", None),
        "instructions": [
            _instruction_payload(ins) for ins in mcu._instructions
        ],
    }
    dialect_data = _dialect_payload(mcu._dialect)
    if dialect_data is not None:
        payload["dialect"] = dialect_data
    if mcu._pseudos:
        payload["pseudos"] = [_pseudo_payload(p) for p in mcu._pseudos]
    return _digest(_canonical(payload))


def _name_key(case_sensitive_names):
    return str if case_sensitive_names else str.casefold


class _Source:
    def __init__(
        self,
        filename,
        case_sensitive_names,
        dialect=_DEFAULT_DIALECT,
        *,
        undefined_if_as_zero=False,
        external_symbols=None,
    ):
        self.filename = filename
        self.line = 1
        self.chain = ()
        self.labels = {}
        self.label_names = set()
        self.constants = {}
        self.const_names = set()
        self.set_names = set()
        self.set_values = {}
        self.const_addrs = {}
        self.current_addr = None
        self.values = {}
        self.layout_values = {}
        self.name_key = _name_key(case_sensitive_names)
        self.dialect = dialect
        self.undefined_if_as_zero = undefined_if_as_zero
        self.external_symbols = {} if external_symbols is None else external_symbols
        self.in_pass1 = False

    def fail(self, reason):
        chain = f" (included from {' -> '.join(self.chain)})" if self.chain else ""
        raise AssemblyError(f"{self.filename}:{self.line}: {reason}{chain}")

    def locate(self, location):
        self.filename, self.line, _, self.chain = location

    def expression(
        self, text, stack=(), *, without_labels=False, allow_leading_hash=True
    ):
        node = _parse_expression(
            text,
            self,
            self.dialect,
            conditional=False,
            allow_leading_hash=allow_leading_hash,
        )
        return self._evaluate(node, stack, without_labels)

    def _evaluate(self, node, stack, without_labels, *, conditional=False):
        if isinstance(node, _ast.Constant) and type(node.value) is int:
            result = node.value
        elif isinstance(node, _CurrentAddr):
            if self.current_addr is None:
                self.fail(f"current address symbol {node.symbol!r} is not available here")
            result = self.current_addr
        elif isinstance(node, _ast.Call):
            fn = node.func.id
            if conditional and fn == "defined":
                sym_key = self.name_key(node.args[0].id)
                result = int(sym_key in self.constants or sym_key in self.set_names)
            elif fn == "low":
                val = self._evaluate(
                    node.args[0], stack, without_labels, conditional=conditional
                )
                result = val & ((1 << 8) - 1)
            elif fn == "high":
                val = self._evaluate(
                    node.args[0], stack, without_labels, conditional=conditional
                )
                result = (val >> 8) & ((1 << 8) - 1)
            else:
                self.fail(f"unsupported expression call {fn!r}")
        elif isinstance(node, _ast.Name):
            name = self.name_key(node.id)
            if name in self.set_values:
                return self.set_values[name]
            if name in self.set_names:
                self.fail(
                    f"reassignable symbol {node.id!r} has no resolvable value here"
                )
            if without_labels and name in self.label_names:
                if name in self.external_symbols:
                    result = self.external_symbols[name]
                else:
                    self.fail(f"layout expression may not depend on label {node.id!r}")
            elif name in self.labels:
                return self.labels[name]
            else:
                values = self.layout_values if without_labels else self.values
                if name in values:
                    return values[name]
                if name in self.constants:
                    if name in stack or len(stack) > 64:
                        self.fail(f"cyclic constant {node.id!r}")
                    expression = self.constants[name]
                    if isinstance(expression, str):
                        saved_addr = self.current_addr
                        saved_sets = self.set_values
                        self.set_values = {}
                        if name in self.const_addrs:
                            self.current_addr = self.const_addrs[name]
                        elif self.dialect.current_addr_symbol is not None:
                            self.current_addr = None
                        try:
                            result = self.expression(
                                expression, (*stack, name), without_labels=without_labels
                            )
                        finally:
                            self.current_addr = saved_addr
                            self.set_values = saved_sets
                    else:
                        result = expression
                    if without_labels or not self.in_pass1:
                        values[name] = result
                    return result
                if name in self.external_symbols:
                    result = self.external_symbols[name]
                elif conditional and self.undefined_if_as_zero:
                    return 0
                else:
                    self.fail(f"unknown name {node.id!r}")
        elif (
            conditional
            and isinstance(node, _ast.UnaryOp)
            and isinstance(node.op, _ast.Not)
        ):
            result = int(
                not self._evaluate(
                    node.operand, stack, without_labels, conditional=True
                )
            )
        elif conditional and isinstance(node, _ShortCircuitOp):
            left = self._evaluate(node.left, stack, without_labels, conditional=True)
            if node.op == "&&":
                if not bool(left):
                    return 0
            elif bool(left):
                return 1
            right = self._evaluate(node.right, stack, without_labels, conditional=True)
            return int(bool(right))
        elif conditional and isinstance(node, _ast.BoolOp):
            left, right = (
                self._evaluate(value, stack, without_labels, conditional=True)
                for value in node.values
            )
            result = int(
                bool(left) and bool(right)
                if isinstance(node.op, _ast.And)
                else bool(left) or bool(right)
            )
        elif conditional and isinstance(node, _ast.Compare):
            operations = {
                _ast.Eq: _operator.eq,
                _ast.NotEq: _operator.ne,
                _ast.Lt: _operator.lt,
                _ast.LtE: _operator.le,
                _ast.Gt: _operator.gt,
                _ast.GtE: _operator.ge,
            }
            left = self._evaluate(node.left, stack, without_labels, conditional=True)
            right = self._evaluate(
                node.comparators[0], stack, without_labels, conditional=True
            )
            result = int(operations[type(node.ops[0])](left, right))
        elif isinstance(node, _ast.UnaryOp) and type(node.op) in (
            _ast.UAdd,
            _ast.USub,
            _ast.Invert,
        ):
            operations = {
                _ast.UAdd: _operator.pos,
                _ast.USub: _operator.neg,
                _ast.Invert: _operator.invert,
            }
            result = operations[type(node.op)](
                self._evaluate(
                    node.operand, stack, without_labels, conditional=conditional
                )
            )
        elif isinstance(node, _ast.BinOp):
            operations = {
                _ast.Add: _operator.add,
                _ast.Sub: _operator.sub,
                _ast.Mult: _operator.mul,
                _ast.FloorDiv: _operator.floordiv,
                _ast.Mod: _operator.mod,
                _ast.LShift: _operator.lshift,
                _ast.RShift: _operator.rshift,
                _ast.BitAnd: _operator.and_,
                _ast.BitOr: _operator.or_,
                _ast.BitXor: _operator.xor,
            }
            if isinstance(node.op, _ast.Div):
                if not self.dialect.allow_slash_division:
                    self.fail("unsupported expression operator")
                left, right = (
                    self._evaluate(
                        node.left, stack, without_labels, conditional=conditional
                    ),
                    self._evaluate(
                        node.right, stack, without_labels, conditional=conditional
                    ),
                )
                if right == 0:
                    self.fail("division by zero in expression")
                quotient = abs(left) // abs(right)
                result = -quotient if (left < 0) ^ (right < 0) else quotient
            else:
                if type(node.op) not in operations:
                    self.fail("unsupported expression operator")
                left, right = (
                    self._evaluate(
                        node.left, stack, without_labels, conditional=conditional
                    ),
                    self._evaluate(
                        node.right, stack, without_labels, conditional=conditional
                    ),
                )
                if (
                    isinstance(node.op, (_ast.LShift, _ast.RShift))
                    and not 0 <= right <= 4096
                ):
                    self.fail(f"shift count {right} outside range 0..4096")
                if isinstance(node.op, (_ast.FloorDiv, _ast.Mod)) and right == 0:
                    self.fail("division by zero in expression")
                result = operations[type(node.op)](left, right)
        else:
            self.fail("unsupported expression; integers and named constants required")
        if result.bit_length() > 4096:
            self.fail("expression integer exceeds 4096 bits")
        return result


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _compile_template(syntax_str, required_fields, allowed_fields, label, source):
    tokens, names = [], []
    for literal, field, _, conversion in _string.Formatter().parse(syntax_str):
        if field is not None and names and not literal.strip():
            source.fail(
                f"{label} {syntax_str!r}: explicit operand delimiters required"
            )
        for piece in _re.split(r"(\s+)", literal):
            if piece:
                tokens.append(("ws" if piece.isspace() else "lit", piece))
        if field is not None:
            if conversion is not None or field in names or field not in allowed_fields:
                source.fail(
                    f"{label} {syntax_str!r}: unique unconverted placeholders required"
                )
            names.append(field)
            tokens.append(("field", field))
    if any(field not in names for field in required_fields):
        source.fail(
            f"{label} {syntax_str!r}: every pattern field must appear once"
        )
    chunks = []
    for idx, (kind, text) in enumerate(tokens):
        if kind == "lit":
            chunks.append(_re.escape(text))
        elif kind == "field":
            chunks.append(f"(?P<{text}>.+?)")
        else:
            prev_tok = tokens[idx - 1] if idx > 0 else None
            next_tok = tokens[idx + 1] if idx + 1 < len(tokens) else None
            prev_word = prev_tok is not None and (
                prev_tok[0] == "field"
                or (prev_tok[0] == "lit" and _is_word_char(prev_tok[1][-1]))
            )
            next_word = next_tok is not None and (
                next_tok[0] == "field"
                or (next_tok[0] == "lit" and _is_word_char(next_tok[1][0]))
            )
            chunks.append(r"\s+" if prev_word and next_word else r"\s*")
    return _re.compile("".join(chunks), _re.IGNORECASE)


_LEADING_WORD_RE = _re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)")


def _leading_mnemonic(syntax_str: str) -> str | None:
    for literal, field, _, _ in _string.Formatter().parse(syntax_str):
        trimmed = literal.lstrip()
        if not trimmed:
            return None
        match = _LEADING_WORD_RE.match(trimmed)
        if match is None:
            return None
        if match.end() == len(trimmed) and field is not None:
            return None
        return match.group(1).casefold()
    return None


def _index_templates(entries):
    buckets: dict[str, list] = {}
    wildcards: list = []
    for key, entry in entries:
        if key is None:
            wildcards.append(entry)
        else:
            buckets.setdefault(key, []).append(entry)
    return buckets, tuple(wildcards)


def _template(syntax_str, ins, source):
    allowed = set(ins["letters"]) | set(ins.get("zero_width", ()))
    return _compile_template(
        syntax_str, ins["letters"], allowed, "instruction syntax", source
    )


def _pseudo_template(pseudo, source):
    placeholders = pseudo["placeholders"]
    return _compile_template(
        pseudo["syntax"],
        placeholders,
        set(placeholders),
        "pseudo-instruction syntax",
        source,
    )


def _operand_names(entry, source):
    tables = {}
    for letter, operand in entry.get("operands", {}).items():
        if operand.names is None:
            continue
        table = {}
        for name, value in operand.names.items():
            key = source.name_key(name)
            if key in table:
                source.fail(f"operand {letter}: duplicate case-folded name {name!r}")
            table[key] = value
        tables[letter] = table
    return tables


def _dedup_instruction_matches(matches, *, ignore_fixed=True):
    deduped = []
    seen_by_name = {}
    for ins, arguments in matches:
        ops = ins.get("operands", {})
        sig = tuple(
            (
                key,
                val.strip() if isinstance(val, str) else val,
            )
            for key, val in sorted(arguments.items())
            if not (ignore_fixed and key in ops and ops[key].fixed is not None)
        )
        prior = seen_by_name.setdefault(ins["name"], [])
        if any(existing == sig for existing in prior):
            continue
        prior.append(sig)
        deduped.append((ins, arguments))
    return deduped


def _filter_real_candidates(candidates, source, rejections, *, check_range):
    kept = []
    for ins, arguments in candidates:
        for letter, operand in ins.get("operands", {}).items():
            if letter not in arguments:
                continue
            argument = arguments[letter]
            if not isinstance(argument, str):
                continue
            need_fixed = operand.fixed is not None
            need_range = check_range and operand.range is not None
            if not (need_fixed or need_range):
                continue
            try:
                value = source.expression(
                    argument, without_labels=True, allow_leading_hash=False
                )
            except AssemblyError as error:
                rejections.append(f"{ins['name']}: {error}")
                break
            if need_fixed and value != operand.fixed:
                rejections.append(
                    f"{ins['name']}: operand {letter}={value} must equal {operand.fixed}"
                )
                break
            if check_range and operand.range is not None:
                lo, hi = operand.range
                if not lo <= value <= hi or (value - operand.bias) % operand.scale != 0:
                    rejections.append(
                        f"{ins['name']}: operand {letter}={value} outside range {lo}..{hi}"
                    )
                    break
        else:
            kept.append((ins, arguments))
    return kept


def _filter_pseudo_candidates(candidates, source, rejections):
    kept = []
    for pseudo, arguments in candidates:
        for field, operand in pseudo.get("operands", {}).items():
            if operand.names is not None:
                continue
            if operand.range is None and operand.fixed is None:
                continue
            try:
                value = source.expression(
                    arguments[field], without_labels=True, allow_leading_hash=False
                )
            except AssemblyError as error:
                rejections.append(f"pseudo {pseudo['syntax']!r}: {error}")
                break
            if operand.fixed is not None and value != operand.fixed:
                rejections.append(
                    f"pseudo {pseudo['syntax']!r}: operand {field}={value} must equal {operand.fixed}"
                )
                break
            if operand.range is not None:
                lo, hi = operand.range
                if not lo <= value <= hi:
                    rejections.append(
                        f"pseudo {pseudo['syntax']!r}: operand {field}={value} outside range {lo}..{hi}"
                    )
                    break
        else:
            kept.append((pseudo, arguments))
    return kept


def _expand_statement(text, template_index, pseudo_index, source, depth=0):
    t_buckets, t_wild = template_index
    p_buckets, p_wild = pseudo_index
    head_match = _LEADING_WORD_RE.match(text)
    head = head_match.group(1).casefold() if head_match is not None else None
    cand_templates = (*t_buckets.get(head, ()), *t_wild) if head is not None else t_wild
    cand_pseudos = (*p_buckets.get(head, ()), *p_wild) if head is not None else p_wild

    stage1_real, rejections = [], []
    for ins, pattern, names in cand_templates:
        match = pattern.fullmatch(text)
        if match is None:
            continue
        arguments = match.groupdict()
        ops = ins.get("operands", {})
        for letter, argument in list(arguments.items()):
            operand = ops.get(letter)
            if letter in names:
                key = source.name_key(argument.strip())
                if key not in names[letter]:
                    rejections.append(
                        f"{ins['name']}: operand {letter}={argument!r} is not a declared name"
                    )
                    break
                value = names[letter][key]
                if (
                    operand is not None
                    and operand.fixed is not None
                    and value != operand.fixed
                ):
                    rejections.append(
                        f"{ins['name']}: operand {letter}={value} must equal {operand.fixed}"
                    )
                    break
                if operand is not None and operand.range is not None:
                    lo, hi = operand.range
                    if (
                        not lo <= value <= hi
                        or (value - operand.bias) % operand.scale != 0
                    ):
                        rejections.append(
                            f"{ins['name']}: operand {letter}={value} outside range {lo}..{hi}"
                        )
                        break
                arguments[letter] = value
            else:
                try:
                    _parse_expression(
                        argument,
                        source,
                        source.dialect,
                        conditional=False,
                        allow_leading_hash=False,
                    )
                except AssemblyError as error:
                    rejections.append(f"{ins['name']}: {error}")
                    break
        else:
            stage1_real.append((ins, arguments))
    deduped_real = _dedup_instruction_matches(stage1_real, ignore_fixed=False)

    pseudo_matches = []
    for pseudo, pattern, names in cand_pseudos:
        match = pattern.fullmatch(text)
        if match is None:
            continue
        arguments = match.groupdict()
        for field, operand in pseudo.get("operands", {}).items():
            argument = arguments[field]
            if field in names:
                key = source.name_key(argument.strip())
                if key not in names[field]:
                    rejections.append(
                        f"pseudo {pseudo['syntax']!r}: operand {field}={argument!r} is not a declared name"
                    )
                    break
                value = names[field][key]
                if operand.fixed is not None and value != operand.fixed:
                    rejections.append(
                        f"pseudo {pseudo['syntax']!r}: operand {field}={value} must equal {operand.fixed}"
                    )
                    break
                if operand.range is not None:
                    lo, hi = operand.range
                    if not lo <= value <= hi:
                        rejections.append(
                            f"pseudo {pseudo['syntax']!r}: operand {field}={value} outside range {lo}..{hi}"
                        )
                        break
                arguments[field] = argument.strip()
            elif (
                operand.range is not None
                or operand.fixed is not None
                or operand.ignored
            ):
                try:
                    _parse_expression(
                        argument,
                        source,
                        source.dialect,
                        conditional=False,
                        allow_leading_hash=False,
                    )
                except AssemblyError as error:
                    rejections.append(f"pseudo {pseudo['syntax']!r}: {error}")
                    break
                arguments[field] = argument.strip()
            else:
                arguments[field] = argument.strip()
        else:
            for field in pseudo["placeholders"]:
                if isinstance(arguments[field], str):
                    arguments[field] = arguments[field].strip()
            pseudo_matches.append((pseudo, arguments))

    if len(deduped_real) + len(pseudo_matches) > 1:
        if (
            not pseudo_matches
            and len({ins["name"] for ins, _ in deduped_real}) == 1
        ):
            deduped_real = _dedup_instruction_matches(
                _filter_real_candidates(
                    deduped_real, source, rejections, check_range=False
                ),
                ignore_fixed=True,
            )
            if len(deduped_real) > 1:
                deduped_real = _dedup_instruction_matches(
                    _filter_real_candidates(
                        deduped_real, source, rejections, check_range=True
                    ),
                    ignore_fixed=True,
                )
        else:
            deduped_real = _dedup_instruction_matches(
                _filter_real_candidates(
                    deduped_real, source, rejections, check_range=True
                ),
                ignore_fixed=True,
            )
            pseudo_matches = _filter_pseudo_candidates(
                pseudo_matches, source, rejections
            )

    if deduped_real and pseudo_matches:
        source.fail(
            f"instruction {text!r}: ambiguous match between instruction and pseudo-instruction"
        )
    if len(deduped_real) > 1:
        source.fail(
            f"instruction {text!r}: expected one syntax match, found {len(deduped_real)}"
        )
    if len(deduped_real) == 1:
        return [deduped_real[0]], []
    if len(pseudo_matches) > 1:
        source.fail(
            f"instruction {text!r}: expected one syntax match, found {len(pseudo_matches)}"
        )
    if len(pseudo_matches) == 1:
        if depth >= 16:
            source.fail("pseudo-instruction expansion depth exceeds 16")
        pseudo, args = pseudo_matches[0]
        used_fields = {
            used
            for tmpl in pseudo["compiled_expansion"]
            for _, used, _, _ in _string.Formatter().parse(tmpl)
            if used is not None
        }
        extra_checks = [
            (args[field], operand, field)
            for field, operand in pseudo.get("operands", {}).items()
            if operand.names is None
            and isinstance(args[field], str)
            and (
                operand.range is not None
                or operand.fixed is not None
                or (operand.ignored and field not in used_fields)
            )
        ]
        expanded = []
        for tmpl in pseudo["compiled_expansion"]:
            sub_text = tmpl.format(**args).strip()
            sub_stmts, sub_extra = _expand_statement(
                sub_text, template_index, pseudo_index, source, depth=depth + 1
            )
            expanded.extend(sub_stmts)
            extra_checks.extend(sub_extra)
        return expanded, extra_checks
    reasons = f"; {'; '.join(rejections)}" if rejections else ""
    source.fail(
        f"instruction {text!r}: expected one syntax match, found 0{reasons}"
    )


def _encode(ins, arguments, addr, size, source, *, stmt_addr=None):
    source.current_addr = addr if stmt_addr is None else stmt_addr
    for key, op in ins.get("operands", {}).items():
        if op._is_zero_width and key in arguments:
            argument = arguments[key]
            if isinstance(argument, str):
                value = source.expression(argument, allow_leading_hash=False)
                if op.fixed is not None and value != op.fixed:
                    source.fail(f"operand {key}={value} must equal {op.fixed}")
                if op.range is not None:
                    lo, hi = op.range
                    if not lo <= value <= hi:
                        source.fail(f"operand {key}={value} outside range {lo}..{hi}")
    values = {}
    for letter in ins["letters"]:
        width = ins["compiled"].count(letter)
        op = ins.get("operands", {}).get(letter, Operand())
        argument = arguments[letter]
        value = (
            source.expression(argument, allow_leading_hash=False)
            if isinstance(argument, str)
            else argument
        )
        if op.relative is not None:
            if not 0 <= value < size:
                source.fail(f"target {value} outside program range 0..{size - 1}")
            value -= addr + (ins["length"] if op.relative == "next_pc" else 0)
        if op.range is not None:
            lo, hi = op.range
            if not lo <= value <= hi or (value - op.bias) % op.scale != 0:
                source.fail(f"operand {letter}={value} outside range {lo}..{hi}")
        if (value - op.bias) % op.scale != 0:
            source.fail(
                f"operand {letter}={value} does not align to scale={op.scale}, bias={op.bias}"
            )
        encoded = (value - op.bias) // op.scale
        low, high = _operand_bounds(width, op.signed)
        if not low <= encoded <= high:
            val_low = low * op.scale + op.bias
            val_high = high * op.scale + op.bias
            source.fail(
                f"operand {letter}={value} outside range {val_low}..{val_high}"
            )
        values[letter] = encoded & ((1 << width) - 1)
    remaining = {key: ins["compiled"].count(key) for key in values}
    word = 0
    for char in ins["compiled"]:
        word <<= 1
        if char == "1":
            word |= 1
        elif char in values:
            remaining[char] -= 1
            word |= (values[char] >> remaining[char]) & 1
    cell_bits = len(ins["compiled"]) // ins["length"]
    mask = (1 << cell_bits) - 1
    return tuple(
        (word >> (cell_bits * index)) & mask
        for index in range(ins["length"] - 1, -1, -1)
    )


_STRING_ESCAPES = {
    "n": 10,
    "r": 13,
    "t": 9,
    "0": 0,
    "\\": 92,
    '"': 34,
    "'": 39,
}


def _split_csv(text: str, source: _Source) -> list[str]:
    stripped = text.strip()
    if not stripped:
        return []
    items: list[str] = []
    start = 0
    in_double = False
    in_single = False
    escaped = False
    depth = 0
    for index, ch in enumerate(stripped):
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                prev_word = index > 0 and (
                    stripped[index - 1].isalnum() or stripped[index - 1] == "_"
                )
                if not prev_word:
                    in_single = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    source.fail(f"unmatched ')' in {text!r}")
            elif ch == "," and depth == 0:
                piece = stripped[start:index].strip()
                if not piece:
                    source.fail(f"empty argument in {text!r}")
                items.append(piece)
                start = index + 1
    if in_double or in_single:
        source.fail(f"unterminated string or character literal in {text!r}")
    if depth != 0:
        source.fail(f"unmatched '(' in {text!r}")
    tail = stripped[start:].strip()
    if not tail:
        source.fail(f"empty argument in {text!r}")
    items.append(tail)
    return items


def _parse_ascii_string(arg: str, source: _Source) -> tuple[int, ...] | None:
    cleaned = arg.strip()
    if len(cleaned) < 2 or cleaned[0] not in ('"', "'") or cleaned[-1] != cleaned[0]:
        return None
    quote = cleaned[0]
    out: list[int] = []
    pos = 1
    end = len(cleaned) - 1
    if quote == "'":
        scan = pos
        while scan < end:
            if cleaned[scan] == "\\":
                scan += 2
            elif cleaned[scan] == "'":
                return None
            else:
                scan += 1
    while pos < end:
        ch = cleaned[pos]
        if ch == quote:
            source.fail(f"invalid string literal {cleaned!r}")
        if ch == "\\":
            pos += 1
            if pos >= end:
                source.fail(f"unterminated escape in string literal {cleaned!r}")
            esc = cleaned[pos]
            if esc in _STRING_ESCAPES:
                out.append(_STRING_ESCAPES[esc])
                pos += 1
            elif esc == "x":
                if pos + 2 >= end:
                    source.fail(f"incomplete \\xHH escape in {cleaned!r}")
                digits = cleaned[pos + 1 : pos + 3]
                if not all(c in "0123456789abcdefABCDEF" for c in digits):
                    source.fail(f"invalid \\x escape {digits!r} in {cleaned!r}")
                code = int(digits, 16)
                if code > 127:
                    source.fail(f"non-ASCII character code {code} in {cleaned!r}")
                out.append(code)
                pos += 3
            else:
                source.fail(f"unsupported escape \\{esc} in {cleaned!r}")
        else:
            code = ord(ch)
            if code > 127:
                source.fail(f"non-ASCII character {ch!r} in {cleaned!r}")
            out.append(code)
            pos += 1
    return tuple(out)


_LAYOUT_DIRECTIVES = frozenset(
    {".org", ".cell", ".db", ".byte", ".dw", ".word", ".space", ".ds", ".align"}
)
_DOTLESS_LAYOUT_DIRECTIVES = frozenset(item[1:] for item in _LAYOUT_DIRECTIVES)


def _data_layout(directive, rest, addr, cell_bits, endian, source):
    canonical = {".byte": ".db", ".word": ".dw"}.get(directive, directive)
    arguments = _split_csv(rest, source)
    if canonical in (".space", ".ds"):
        if len(arguments) not in (1, 2):
            source.fail(f"{directive} expects a count and optional fill")
        count = source.expression(arguments[0], without_labels=True)
        if count < 0:
            source.fail(f"{directive} count {count} outside range 0 or more")
        return (".space", arguments[1:] or ["0"], count)
    if canonical == ".align":
        if len(arguments) not in (1, 2):
            source.fail(f"{directive} expects an alignment and optional fill")
        align = source.expression(arguments[0], without_labels=True)
        if align < 1:
            source.fail(f"{directive} alignment {align} outside range 1 or more")
        pad = (align - (addr % align)) % align
        return (".space", arguments[1:] or ["0"], pad)
    if canonical not in (".cell", ".db", ".dw"):
        source.fail(f"unknown directive {directive!r}")
    if canonical == ".db" and cell_bits != 8:
        source.fail(f"{directive} requires cell_bits=8, got {cell_bits}; use .cell")
    if canonical == ".dw" and cell_bits not in (8, 16):
        source.fail(f"{directive} requires cell_bits=8 or 16, got {cell_bits}")
    if not arguments:
        source.fail(f"{directive} expects at least one argument")
    if canonical == ".db":
        items = []
        total = 0
        for arg in arguments:
            parsed = _parse_ascii_string(arg, source)
            if parsed is not None:
                items.append((True, parsed))
                total += len(parsed)
            else:
                items.append((False, arg))
                total += 1
        return ".db", items, total
    factor = 1
    if canonical == ".dw" and cell_bits == 8:
        if endian is None:
            source.fail(
                f"{directive} with cell_bits=8 requires endian='little' or 'big'"
            )
        factor = 2
    return canonical, arguments, len(arguments) * factor


def _emit_data(directive, arguments, length, cell_bits, endian, source):
    if directive == ".db":
        values_list = []
        for is_str, payload in arguments:
            if is_str:
                values_list.extend(payload)
            else:
                values_list.append(source.expression(payload))
        values = tuple(values_list)
    else:
        values = tuple(source.expression(arg) for arg in arguments)
    width = {".db": 8, ".dw": 16}.get(directive, cell_bits)
    low = -(1 << (width - 1)) if directive in (".db", ".dw") else 0
    high = (1 << width) - 1
    for value in values:
        if not low <= value <= high:
            source.fail(f"{directive} value {value} outside range {low}..{high}")
    if directive == ".space":
        return values * length
    if directive == ".dw" and cell_bits == 8:
        return tuple(
            byte for value in values for byte in (value & high).to_bytes(2, endian)
        )
    return tuple(value & high for value in values)


@_dataclass(frozen=True, slots=True)
class SourceRecord:
    addr: int
    file: str
    line: int
    cells: tuple[int, ...]
    is_instruction: bool


class Assembly:
    """An assembled program and the captured sources that produced it."""

    def __init__(
        self,
        mcu: MCU,
        source: str,
        *,
        filename: str = "<string>",
        include_paths=(),
        defines: dict[str, int] | None = None,
        endian: str | None = None,
        case_sensitive_names: bool | None = None,
        undefined_if_as_zero: bool | None = None,
        external_symbols: dict[str, int] | None = None,
    ):
        self._assemble(
            mcu,
            source,
            filename,
            include_paths,
            defines,
            endian,
            case_sensitive_names,
            None,
            undefined_if_as_zero=undefined_if_as_zero,
            external_symbols=external_symbols,
        )

    def _assemble(
        self,
        mcu,
        source,
        filename,
        include_paths,
        defines,
        endian,
        case_sensitive_names,
        replay,
        *,
        undefined_if_as_zero=None,
        external_symbols=None,
    ):
        if not isinstance(mcu, MCU):
            raise AssemblyError(f"mcu={mcu!r}: expected MCU")
        if not isinstance(source, str) or not isinstance(filename, str) or not filename:
            raise AssemblyError(
                f"filename={filename!r}: source and filename must be strings"
            )
        try:
            source.encode("utf-8")
            filename.encode("utf-8")
        except UnicodeError as error:
            raise AssemblyError(
                f"{filename!r}:1: expected valid UTF-8 source and filename"
            ) from error
        source = source.removeprefix("\ufeff")
        mcu._validate()
        dialect = mcu._dialect
        if endian is None:
            endian = dialect.endian
        if case_sensitive_names is None:
            case_sensitive_names = dialect.case_sensitive_names
        if undefined_if_as_zero is None:
            undefined_if_as_zero = dialect.undefined_if_as_zero
        if endian not in (None, "little", "big"):
            _Source(filename, True, dialect).fail(
                f"endian={endian!r}: expected None, 'little' or 'big'"
            )
        if type(case_sensitive_names) is not bool:
            _Source(filename, True, dialect).fail(
                f"case_sensitive_names={case_sensitive_names!r}: expected bool"
            )
        if type(undefined_if_as_zero) is not bool:
            _Source(filename, True, dialect).fail(
                f"undefined_if_as_zero={undefined_if_as_zero!r}: expected bool"
            )
        context = _Source(filename, case_sensitive_names, dialect)
        defines = {} if defines is None else defines
        if not isinstance(defines, dict):
            context.fail(f"defines={defines!r}: expected dict[str, int]")
        self._defines = {}
        define_keys = {}
        for name, value in defines.items():
            if (
                not isinstance(name, str)
                or _re.fullmatch(_IDENTIFIER, name) is None
                or type(value) is not int
            ):
                context.fail(
                    f"defines entry {name!r}={value!r}: expected an identifier and an integer"
                )
            _check_symbol_name(name, context)
            key = context.name_key(name)
            if key in define_keys:
                context.fail(f"duplicate name {name!r}")
            define_keys[key] = (name, None, "const")
            self._defines[name] = value
            context.constants[key] = value
            context.const_names.add(key)
        external_symbols = {} if external_symbols is None else external_symbols
        if not isinstance(external_symbols, dict):
            context.fail(
                f"external_symbols={external_symbols!r}: expected dict[str, int]"
            )
        self._external_symbols = {}
        for name, value in external_symbols.items():
            if (
                not isinstance(name, str)
                or _re.fullmatch(_IDENTIFIER, name) is None
                or type(value) is not int
            ):
                context.fail(
                    f"external_symbols entry {name!r}={value!r}: expected an identifier and an integer"
                )
            _check_symbol_name(name, context)
            key = context.name_key(name)
            if key in context.external_symbols:
                context.fail(f"duplicate external symbol {name!r}")
            self._external_symbols[name] = value
            context.external_symbols[key] = value
        expanded = _Preprocessor(
            filename,
            source,
            include_paths,
            self._defines,
            _Source(
                filename,
                case_sensitive_names,
                dialect,
                undefined_if_as_zero=undefined_if_as_zero,
            ),
            replay,
            dialect,
        ).expansion
        self._sources = expanded.sources
        self._includes = expanded.includes
        self._undefined_if_as_zero = undefined_if_as_zero
        self._store_undefined_if_as_zero = (
            undefined_if_as_zero or undefined_if_as_zero != dialect.undefined_if_as_zero
        )
        self._format = (
            "isasim-assembly-2"
            if (
                expanded.used
                or self._defines
                or self._external_symbols
                or self._store_undefined_if_as_zero
                or endian is not None
                or not case_sensitive_names
                or case_sensitive_names != dialect.case_sensitive_names
                or endian != dialect.endian
            )
            else "isasim-assembly-1"
        )
        vkey = getattr(mcu, "_validated_key", None) if mcu._validated else None
        cache_key = (vkey, case_sensitive_names) if vkey is not None else None
        asm_cache = getattr(mcu, "_asm_template_cache", None)
        cached = (
            asm_cache.get(cache_key)
            if cache_key is not None and isinstance(asm_cache, dict)
            else None
        )
        if cached is not None:
            template_index, pseudo_index, isa_hash = cached
        else:
            template_index = _index_templates(
                (
                    _leading_mnemonic(syn),
                    (ins, _template(syn, ins, context), _operand_names(ins, context)),
                )
                for ins in mcu._instructions
                for syn in ins["syntaxes"]
            )
            pseudo_index = _index_templates(
                (
                    _leading_mnemonic(pseudo["syntax"]),
                    (pseudo, _pseudo_template(pseudo, context), _operand_names(pseudo, context)),
                )
                for pseudo in mcu._pseudos
            )
            isa_hash = _isa_hash(mcu)
            if cache_key is not None:
                if not isinstance(asm_cache, dict) or len(asm_cache) >= 8:
                    asm_cache = {}
                    mcu._asm_template_cache = asm_cache
                asm_cache[cache_key] = (template_index, pseudo_index, isa_hash)
        self._source, self._filename = source, filename
        self._endian, self._case_sensitive_names = endian, case_sensitive_names
        self._isa_hash = isa_hash
        self._cell_bits = mcu._spaces[mcu._program]["cell_bits"]
        size = mcu._spaces[mcu._program]["size"]
        statements, definitions = [], define_keys
        for line, location in enumerate(expanded.lines):
            context.locate(location)
            text = _strip_comment(location[2], dialect.comment_prefixes).strip()
            label = _label(text)
            if label:
                name = label[1]
                _check_symbol_name(name, context)
                key = context.name_key(name)
                if key in definitions:
                    context.fail(f"duplicate name {name!r}")
                definitions[key] = (name, line, "label")
                context.label_names.add(key)
                statements.append((line, "label", name))
                text = text[label.end() :].strip()
            assigned = _constant_or_set(text, dialect)
            if assigned:
                kind, name, expression = assigned
                _check_symbol_name(name, context)
                key = context.name_key(name)
                if kind == "set":
                    if key in definitions and definitions[key][2] != "set":
                        context.fail(f"duplicate name {name!r}")
                    definitions.setdefault(key, (name, line, "set"))
                    context.set_names.add(key)
                    statements.append((line, "set", (key, expression)))
                else:
                    if key in definitions:
                        context.fail(f"duplicate name {name!r}")
                    definitions[key] = (name, line, "const")
                    context.constants[key] = expression
                    context.const_names.add(key)
                    statements.append((line, "const_pos", key))
            elif text:
                statements.append((line, "text", text))
        addr, output = 0, []
        noop_directives = frozenset(dialect.noop_directives)
        context.in_pass1 = True
        for line, kind, text in statements:
            context.locate(expanded.lines[line])
            context.current_addr = addr
            if kind == "label":
                if not 0 <= addr < size:
                    context.fail(f"label {text!r} outside program range")
                context.labels[context.name_key(text)] = addr
                continue
            if kind == "const_pos":
                context.const_addrs[text] = addr
                continue
            if kind == "set":
                set_key, set_expr = text
                context.set_values[set_key] = context.expression(set_expr)
                continue
            pieces = text.split(None, 1)
            head = pieces[0].lower() if pieces else ""
            if text.startswith(".") and head[1:] in noop_directives:
                continue
            if (
                not text.startswith(".")
                and dialect.allow_dotless_directives
                and head in noop_directives
            ):
                continue
            if text.startswith(".") or (
                dialect.allow_dotless_directives
                and head in _DOTLESS_LAYOUT_DIRECTIVES
            ):
                directive = head if text.startswith(".") else "." + head
                rest = pieces[1] if len(pieces) == 2 else ""
                if directive == ".org":
                    try:
                        addr = context.expression(rest)
                    except AssemblyError as error:
                        context.fail(f"layout .org must be resolvable here: {error}")
                    if not 0 <= addr < size:
                        context.fail(f"origin {addr} outside program range")
                    continue
                statement, arguments, length = _data_layout(
                    directive, rest, addr, self._cell_bits, endian, context
                )
                if (
                    not 0 <= addr <= size
                    or addr + length > size
                    or (length > 0 and addr == size)
                ):
                    context.fail(
                        f"output at {addr} length {length} outside program range"
                    )
                snap_sets = dict(context.set_values) if context.set_values else None
                output.append(
                    (line, addr, "data", (statement, arguments, length), snap_sets, ())
                )
                addr += length
            else:
                stmt_addr = addr
                expanded_stmts, extra_exprs = _expand_statement(
                    text, template_index, pseudo_index, context
                )
                snap_sets = dict(context.set_values) if context.set_values else None
                sub_items = []
                for statement, arguments in expanded_stmts:
                    length = statement["length"]
                    if not 0 <= addr < size or addr + length > size:
                        context.fail(
                            f"output at {addr} length {length} outside program range"
                        )
                    sub_items.append((addr, statement, arguments))
                    addr += length
                output.append(
                    (
                        line,
                        stmt_addr,
                        "instr",
                        sub_items,
                        snap_sets,
                        tuple(extra_exprs),
                    )
                )
        # Validate even unused constants, using their declaration's diagnostics.
        context.in_pass1 = False
        context.values.clear()
        final_set_values = dict(context.set_values)
        context.set_values = {}
        self._constants = {}
        for key in context.constants:
            name, declaration, _ = definitions[key]
            if declaration is None:
                self._constants[name] = self._defines[name]
            else:
                context.locate(expanded.lines[declaration])
                self._constants[name] = context.expression(name)
        for key, value in final_set_values.items():
            name = definitions[key][0]
            self._constants[name] = value
        self._cells, self._entries, self._entry_files = {}, [], []
        for line, stmt_addr, entry_kind, payload, snap_sets, extra_exprs in output:
            context.locate(expanded.lines[line])
            context.set_values = snap_sets or {}
            context.current_addr = stmt_addr
            if entry_kind == "data":
                statement, arguments, length = payload
                cells = _emit_data(
                    statement, arguments, length, self._cell_bits, endian, context
                )
                for offset, cell in enumerate(cells):
                    if stmt_addr + offset in self._cells:
                        context.fail(f"output overlap at cell {stmt_addr + offset}")
                    self._cells[stmt_addr + offset] = cell
                if cells:
                    self._entries.append((stmt_addr, cells, context.line, False))
                    self._entry_files.append(context.filename)
            else:
                for expr, op, field_name in extra_exprs:
                    value = context.expression(expr, allow_leading_hash=False)
                    if op is not None:
                        if op.fixed is not None and value != op.fixed:
                            context.fail(
                                f"operand {field_name}={value} must equal {op.fixed}"
                            )
                        if op.range is not None:
                            lo, hi = op.range
                            if not lo <= value <= hi:
                                context.fail(
                                    f"operand {field_name}={value} outside range {lo}..{hi}"
                                )
                combined_cells: list[int] = []
                for sub_addr, statement, arguments in payload:
                    cells = _encode(
                        statement,
                        arguments,
                        sub_addr,
                        size,
                        context,
                        stmt_addr=stmt_addr,
                    )
                    for offset, cell in enumerate(cells):
                        if sub_addr + offset in self._cells:
                            context.fail(f"output overlap at cell {sub_addr + offset}")
                        self._cells[sub_addr + offset] = cell
                    combined_cells.extend(cells)
                if combined_cells:
                    self._entries.append(
                        (stmt_addr, tuple(combined_cells), context.line, True)
                    )
                    self._entry_files.append(context.filename)
        if not self._cells:
            context.fail("no emitted cells")
        self._entries = tuple(self._entries)
        self._symbols = {
            definitions[key][0]: addr for key, addr in context.labels.items()
        }

    @classmethod
    def from_external(
        cls,
        mcu: MCU,
        *,
        cells: _Mapping[int, int],
        sources: _Mapping[str, str],
        main_key: str,
        records: _Iterable[SourceRecord] = (),
        symbols: _Mapping[str, int] | None = None,
        constants: _Mapping[str, int] | None = None,
        case_sensitive_names: bool | None = None,
    ) -> Assembly:
        """Build a validated Assembly bundle from an external compiler or linker."""
        if not isinstance(mcu, MCU):
            raise AssemblyError(f"mcu={mcu!r}: expected MCU")
        mcu._validate()
        if case_sensitive_names is None:
            case_sensitive_names = mcu._dialect.case_sensitive_names
        cell_bits = mcu._spaces[mcu._program]["cell_bits"]
        size = mcu._spaces[mcu._program]["size"]
        isa_hash = _isa_hash(mcu)
        if type(case_sensitive_names) is not bool:
            raise AssemblyError(
                f"case_sensitive_names={case_sensitive_names!r}: expected bool"
            )
        if not isinstance(sources, _Mapping) or not sources:
            raise AssemblyError("sources must be a non-empty mapping")
        sources_dict: dict[str, str] = {}
        for key, value in sources.items():
            if not isinstance(key, str) or not key or not isinstance(value, str):
                raise AssemblyError(f"invalid source entry {key!r}")
            try:
                key.encode("utf-8")
                value.encode("utf-8")
            except UnicodeError as error:
                raise AssemblyError(
                    f"{key!r}:1: expected valid UTF-8 source and filename"
                ) from error
            sources_dict[key] = value
        if (
            not isinstance(main_key, str)
            or not main_key
            or main_key not in sources_dict
        ):
            raise AssemblyError(f"main_key={main_key!r}: must be a key in sources")
        if not isinstance(cells, _Mapping) or not cells:
            raise AssemblyError("cells must be a non-empty mapping")
        limit = 1 << cell_bits
        cells_map: dict[int, int] = {}
        for addr, cell in cells.items():
            if type(addr) is not int or not 0 <= addr < size:
                raise AssemblyError(
                    f"cell address {addr!r} outside program range 0..{size - 1}"
                )
            if type(cell) is not int or not 0 <= cell < limit:
                raise AssemblyError(
                    f"cell {addr} value {cell!r} outside range 0..{limit - 1}"
                )
            cells_map[addr] = cell
        cells_map = dict(sorted(cells_map.items()))
        if isinstance(records, (str, bytes, bytearray, _Mapping)) or not isinstance(
            records, _Iterable
        ):
            raise AssemblyError("records must be an iterable of SourceRecord")
        line_counts = {key: len(text.splitlines()) for key, text in sources_dict.items()}
        seen_record_addrs: set[int] = set()
        record_list: list[SourceRecord] = []
        for rec in records:
            if not isinstance(rec, SourceRecord):
                raise AssemblyError(f"record={rec!r}: expected SourceRecord")
            if type(rec.addr) is not int or not 0 <= rec.addr < size:
                raise AssemblyError(
                    f"record addr={rec.addr!r} outside program range 0..{size - 1}"
                )
            if not isinstance(rec.file, str) or rec.file not in sources_dict:
                raise AssemblyError(
                    f"record file={rec.file!r}: unknown source file"
                )
            max_line = line_counts[rec.file]
            if type(rec.line) is not int or not 1 <= rec.line <= max_line:
                raise AssemblyError(
                    f"record line={rec.line!r} outside {rec.file!r} range 1..{max_line}"
                )
            if not isinstance(rec.cells, tuple) or not rec.cells:
                raise AssemblyError(
                    "record cells must be a non-empty tuple of ints"
                )
            if rec.addr + len(rec.cells) > size:
                raise AssemblyError(
                    f"record at {rec.addr} length {len(rec.cells)} outside program range"
                )
            if any(type(c) is not int or not 0 <= c < limit for c in rec.cells):
                raise AssemblyError(
                    f"record cells {rec.cells!r} outside range 0..{limit - 1}"
                )
            if type(rec.is_instruction) is not bool:
                raise AssemblyError(
                    f"record is_instruction={rec.is_instruction!r}: expected bool"
                )
            for offset, cell in enumerate(rec.cells):
                pos = rec.addr + offset
                if pos in seen_record_addrs:
                    raise AssemblyError(f"overlapping source record at cell {pos}")
                if pos not in cells_map or cells_map[pos] != cell:
                    raise AssemblyError(f"source record mismatch at cell {pos}")
                seen_record_addrs.add(pos)
            record_list.append(rec)
        symbols = {} if symbols is None else symbols
        constants = {} if constants is None else constants
        if not isinstance(symbols, _Mapping):
            raise AssemblyError("symbols must be a mapping or None")
        if not isinstance(constants, _Mapping):
            raise AssemblyError("constants must be a mapping or None")
        name_key = _name_key(case_sensitive_names)
        seen_names: set[str] = set()
        symbols_dict: dict[str, int] = {}
        for name, addr in symbols.items():
            if (
                not isinstance(name, str)
                or not name
                or type(addr) is not int
                or not 0 <= addr < size
            ):
                raise AssemblyError(
                    f"symbol {name!r}={addr!r}: invalid name or address"
                )
            key = name_key(name)
            if key in seen_names:
                raise AssemblyError(f"duplicate name {name!r}")
            seen_names.add(key)
            symbols_dict[name] = addr
        constants_dict: dict[str, int] = {}
        for name, value in constants.items():
            if not isinstance(name, str) or not name or type(value) is not int:
                raise AssemblyError(
                    f"constant {name!r}={value!r}: invalid name or integer"
                )
            key = name_key(name)
            if key in seen_names:
                raise AssemblyError(f"duplicate name {name!r}")
            seen_names.add(key)
            constants_dict[name] = value

        image = cls.__new__(cls)
        image._format = "isasim-external-1"
        image._isa_hash = isa_hash
        image._cell_bits = cell_bits
        image._source = sources_dict[main_key]
        image._filename = main_key
        image._sources = sources_dict
        image._includes = []
        image._defines = {}
        image._endian = None
        image._case_sensitive_names = case_sensitive_names
        image._cells = cells_map
        image._entries = tuple(
            (rec.addr, rec.cells, rec.line, rec.is_instruction)
            for rec in record_list
        )
        image._entry_files = [rec.file for rec in record_list]
        image._symbols = symbols_dict
        image._constants = constants_dict
        return image

    def __repr__(self) -> str:
        return (
            f"Assembly({self._filename!r}, cells={len(self._cells)}, "
            f"symbols={len(self._symbols)})"
        )

    @property
    def cells(self) -> dict[int, int]:
        return dict(self._cells)

    @property
    def symbols(self) -> dict[str, int]:
        return dict(self._symbols)

    @property
    def constants(self) -> dict[str, int]:
        return dict(self._constants)

    @property
    def sources(self) -> dict[str, str]:
        return dict(self._sources)

    @property
    def main_key(self) -> str:
        """Return the source key of the main file."""
        return self._filename

    def records(self) -> tuple[SourceRecord, ...]:
        """Return emitted source records in listing order."""
        return tuple(
            SourceRecord(addr, file, line, cells, instruction)
            for addr, cells, line, instruction, file in self._located_entries()
        )

    def _located_entries(self):
        for entry, file in zip(self._entries, self._entry_files):
            yield (*entry, file)

    def _rebuild(self, mcu):
        if self._format == "isasim-external-1":
            return Assembly.from_external(
                mcu,
                cells=self._cells,
                sources=self._sources,
                main_key=self._filename,
                records=self.records(),
                symbols=self._symbols,
                constants=self._constants,
                case_sensitive_names=self._case_sensitive_names,
            )
        image = Assembly.__new__(Assembly)
        image._assemble(
            mcu,
            self._source,
            self._filename,
            (),
            self._defines,
            self._endian,
            self._case_sensitive_names,
            (self._sources, self._includes),
            undefined_if_as_zero=self._undefined_if_as_zero,
            external_symbols=self._external_symbols,
        )
        return image

    def _payload(self):
        if self._format == "isasim-external-1":
            return {
                "format": self._format,
                "isa_hash": self._isa_hash,
                "cell_bits": self._cell_bits,
                "main": self._filename,
                "sources": self._sources,
                "sources_sha256": {
                    key: _digest(value) for key, value in self._sources.items()
                },
                "options": {
                    "case_sensitive_names": self._case_sensitive_names,
                },
                "cells": [list(pair) for pair in sorted(self._cells.items())],
                "symbols": self._symbols,
                "constants": self._constants,
                "lines": [
                    {
                        "addr": addr,
                        "file": file,
                        "line": line,
                        "cells": list(cells),
                        "instruction": instruction,
                    }
                    for addr, cells, line, instruction, file in self._located_entries()
                ],
            }
        payload = {
            "format": self._format,
            "isa_hash": self._isa_hash,
            "source": self._source,
            "filename": self._filename,
            "source_sha256": _digest(self._source),
            "cell_bits": self._cell_bits,
            "cells": [list(pair) for pair in sorted(self._cells.items())],
            "symbols": self._symbols,
            "lines": [
                {
                    "addr": addr,
                    "cells": list(cells),
                    "line": line,
                    "instruction": instruction,
                }
                for addr, cells, line, instruction in self._entries
            ],
        }

        if self._format == "isasim-assembly-2":
            options = {
                "endian": self._endian,
                "case_sensitive_names": self._case_sensitive_names,
                "defines": self._defines,
            }
            if self._store_undefined_if_as_zero:
                options["undefined_if_as_zero"] = self._undefined_if_as_zero
            if self._external_symbols:
                options["external_symbols"] = self._external_symbols
            payload.update(
                sources=self._sources,
                main=self._filename,
                sources_sha256={
                    key: _digest(value) for key, value in self._sources.items()
                },
                options=options,
                includes=self._includes,
                constants=self._constants,
            )
            for entry, file in zip(payload["lines"], self._entry_files):
                entry["file"] = file
        return payload

    def save(self, path: str | os.PathLike[str]) -> None:
        try:
            _Path(path).write_text(
                _json.dumps(self._payload(), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
        except (OSError, UnicodeError) as error:
            raise LoadError(f"path={str(path)!r}: {error}") from error

    @classmethod
    def load(cls, mcu: MCU, path: str | os.PathLike[str]) -> Assembly:
        try:
            data = _json.loads(_Path(path).read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError, RecursionError) as error:
            raise LoadError(f"path={str(path)!r}: {error}") from error
        if not isinstance(data, dict):
            raise LoadError(f"path={str(path)!r}: invalid assembly bundle")
        format_name = data.get("format")
        formats = ("isasim-assembly-1", "isasim-assembly-2", "isasim-external-1")
        if isinstance(format_name, str) and format_name not in formats:
            raise LoadError(
                f"path={str(path)!r}: unknown assembly format {format_name!r}; supported: {', '.join(formats)}"
            )
        if format_name not in formats:
            raise LoadError(f"path={str(path)!r}: invalid assembly bundle")
        if format_name != "isasim-external-1":
            source, filename = data.get("source"), data.get("filename")
            if not isinstance(source, str) or not isinstance(filename, str):
                raise LoadError(f"path={str(path)!r}: invalid assembly bundle")
        try:
            if format_name == "isasim-external-1":
                image = cls._load_external(mcu, data)
            elif format_name == "isasim-assembly-1":
                image = cls(
                    mcu,
                    source,
                    filename=filename,
                    endian=None,
                    case_sensitive_names=True,
                )
            else:
                image = cls._load_expanded(mcu, data, source, filename)
            rebuilt = image._payload()
            for key in dict.fromkeys((*data, *rebuilt)):
                if (
                    key not in data
                    or key not in rebuilt
                    or _canonical(data[key]) != _canonical(rebuilt[key])
                ):
                    raise LoadError(f"path={str(path)!r}: bundle mismatch in {key!r}")
        except (AssemblyError, UnicodeError, RecursionError) as error:
            raise LoadError(
                f"path={str(path)!r}: invalid assembly bundle: {error}"
            ) from error
        return image

    @classmethod
    def _load_external(cls, mcu, data):
        main = data.get("main")
        sources = data.get("sources")
        sources_sha256 = data.get("sources_sha256")
        options = data.get("options")
        cells_raw = data.get("cells")
        symbols = data.get("symbols")
        constants = data.get("constants")
        lines_raw = data.get("lines")
        if not isinstance(options, dict) or options.keys() != {"case_sensitive_names"}:
            raise AssemblyError("invalid external bundle options")
        if type(options["case_sensitive_names"]) is not bool:
            raise AssemblyError("invalid external bundle case_sensitive_names")
        if not isinstance(sources, dict) or any(
            not isinstance(key, str) or not isinstance(text, str)
            for key, text in sources.items()
        ):
            raise AssemblyError("invalid external bundle sources")
        expected_hashes = {key: _digest(text) for key, text in sources.items()}
        if sources_sha256 != expected_hashes:
            raise AssemblyError("sources_sha256 does not match captured sources")
        if not isinstance(cells_raw, list):
            raise AssemblyError("invalid external bundle cells")
        cells: dict[int, int] = {}
        for item in cells_raw:
            if (
                not isinstance(item, list)
                or len(item) != 2
                or type(item[0]) is not int
                or type(item[1]) is not int
            ):
                raise AssemblyError("invalid external bundle cells entry")
            if item[0] in cells:
                raise AssemblyError(f"duplicate cell address {item[0]}")
            cells[item[0]] = item[1]
        if not isinstance(symbols, dict) or not isinstance(constants, dict):
            raise AssemblyError("invalid external bundle symbols or constants")
        if not isinstance(lines_raw, list):
            raise AssemblyError("invalid external bundle lines")
        records: list[SourceRecord] = []
        for entry in lines_raw:
            if not isinstance(entry, dict) or entry.keys() != {
                "addr",
                "file",
                "line",
                "cells",
                "instruction",
            }:
                raise AssemblyError("invalid external bundle line entry")
            entry_cells = entry["cells"]
            if not isinstance(entry_cells, list):
                raise AssemblyError("invalid external bundle line cells")
            records.append(
                SourceRecord(
                    entry["addr"],
                    entry["file"],
                    entry["line"],
                    tuple(entry_cells),
                    entry["instruction"],
                )
            )
        return cls.from_external(
            mcu,
            cells=cells,
            sources=sources,
            main_key=main,
            records=records,
            symbols=symbols,
            constants=constants,
            case_sensitive_names=options["case_sensitive_names"],
        )

    @classmethod
    def _load_expanded(cls, mcu, data, source, filename):
        sources, options, includes = (
            data.get(key) for key in ("sources", "options", "includes")
        )
        required_option_keys = {"endian", "case_sensitive_names", "defines"}
        allowed_option_keys = required_option_keys | {
            "undefined_if_as_zero",
            "external_symbols",
        }
        if (
            not isinstance(sources, dict)
            or any(not isinstance(text, str) for text in sources.values())
            or not isinstance(options, dict)
            or not (required_option_keys <= options.keys() <= allowed_option_keys)
            or not isinstance(includes, list)
        ):
            raise AssemblyError("invalid sources, options or include bindings")
        if (
            "undefined_if_as_zero" in options
            and type(options["undefined_if_as_zero"]) is not bool
        ):
            raise AssemblyError("invalid options.undefined_if_as_zero")
        if (
            "external_symbols" in options
            and not isinstance(options["external_symbols"], dict)
        ):
            raise AssemblyError("invalid options.external_symbols")
        if data.get("main") != filename or sources.get(filename) != source:
            raise AssemblyError("main, filename and source disagree")
        expected_hashes = {key: _digest(text) for key, text in sources.items()}
        if data.get("sources_sha256") != expected_hashes:
            raise AssemblyError("sources_sha256 does not match captured sources")
        image = cls.__new__(cls)
        image._assemble(
            mcu,
            source,
            filename,
            (),
            options["defines"],
            options["endian"],
            options["case_sensitive_names"],
            (sources, includes),
            undefined_if_as_zero=options.get("undefined_if_as_zero"),
            external_symbols=options.get("external_symbols"),
        )
        return image

    def listing(self) -> str:
        width = (self._cell_bits + 3) // 4
        lines = {key: source.splitlines() for key, source in self._sources.items()}
        return (
            "\n".join(
                f"{addr:04x}  {' '.join(f'{cell:0{width}x}' for cell in cells)}  {file}:{line}  {lines[file][line - 1]}"
                for addr, cells, line, _, file in self._located_entries()
            )
            + "\n"
        )


def assemble(
    mcu: MCU,
    source: str,
    *,
    filename: str = "<string>",
    include_paths=(),
    defines: dict[str, int] | None = None,
    endian: str | None = None,
    case_sensitive_names: bool | None = None,
    undefined_if_as_zero: bool | None = None,
    external_symbols: dict[str, int] | None = None,
) -> Assembly:
    """Assemble source without executing instruction semantics."""
    return Assembly(
        mcu,
        source,
        filename=filename,
        include_paths=include_paths,
        defines=defines,
        endian=endian,
        case_sensitive_names=case_sensitive_names,
        undefined_if_as_zero=undefined_if_as_zero,
        external_symbols=external_symbols,
    )


def _assemble_file(mcu, path, **options):
    if not isinstance(mcu, MCU):
        raise AssemblyError(f"mcu={mcu!r}: expected MCU")
    mcu._validate()
    try:
        source = _read_source_file(_Path(path), mcu._dialect.source_encodings)
    except (OSError, UnicodeError) as error:
        raise LoadError(f"path={str(path)!r}: {error}") from error
    return assemble(mcu, source, filename=str(_Path(path).resolve()), **options)
