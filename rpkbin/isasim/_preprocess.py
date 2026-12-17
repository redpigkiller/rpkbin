"""Preprocessing, expression parsing, and deterministic include replay."""

from __future__ import annotations

import ast as _ast
import os as _os
import re as _re
from dataclasses import dataclass as _dataclass
from pathlib import Path as _Path

from .mcu import _DEFAULT_DIALECT, _IDENTIFIER, AssemblerDialect

_PREPROC_COND_RE = _re.compile(
    r"^\.(if|elseif|elsif|elif|ifdef|ifndef)(?=$|[\s(])(.*)$", _re.IGNORECASE
)
_PREPROC_SIMPLE_RE = _re.compile(
    r"^\.(else|endif|include)(?=$|\s)(.*)$", _re.IGNORECASE
)
_DOTLESS_COND_RE = _re.compile(
    r"^(if|elseif|elsif|elif|ifdef|ifndef)(?=$|[\s(])(.*)$", _re.IGNORECASE
)
_DOTLESS_SIMPLE_RE = _re.compile(
    r"^(else|endif|include)(?=$|\s)(.*)$", _re.IGNORECASE
)

_CHAR_ESCAPES = {
    "n": 10,
    "r": 13,
    "t": 9,
    "0": 0,
    "\\": 92,
    "'": 39,
    '"': 34,
}


_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_BIN_DIGITS = frozenset("01")
_OCT_DIGITS = frozenset("01234567")
_DEC_DIGITS = frozenset("0123456789")
_ALPHA_HEX_START = frozenset("abcdefABCDEF")


def _is_alpha_leading_hex(token: str) -> bool:
    if len(token) < 2 or token[-1] not in ("h", "H"):
        return False
    body = token[:-1]
    if body[0] not in _ALPHA_HEX_START or body.endswith("_"):
        return False
    return all(ch in _HEX_DIGITS or ch == "_" for ch in body)


def _check_symbol_name(name: str, context) -> None:
    if context.dialect.allow_alpha_leading_hex and _is_alpha_leading_hex(name):
        context.fail(
            f"symbol name {name!r} conflicts with alpha-leading hex literal syntax"
        )


@_dataclass(frozen=True, slots=True)
class _CurrentAddr:
    symbol: str


@_dataclass(frozen=True, slots=True)
class _ShortCircuitOp:
    op: str
    left: object
    right: object


def _has_closing_single_quote(line: str, start: int) -> bool:
    escaped = False
    for index in range(start + 1, len(line)):
        ch = line[index]
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "'":
            return True
    return False


def _strip_comment(line: str, prefixes: tuple[str, ...] = (";",)) -> str:
    """Strip the earliest unquoted comment prefix from a source line."""
    in_double = False
    in_single = False
    escaped = False
    for index, ch in enumerate(line):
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
            for prefix in prefixes:
                if line.startswith(prefix, index):
                    return line[:index]
            if ch == '"':
                in_double = True
            elif ch == "'":
                prev_token_end = index > 0 and (
                    line[index - 1].isalnum() or line[index - 1] in ("_", ")", "]", "}")
                )
                if not prev_token_end and _has_closing_single_quote(line, index):
                    in_single = True
    return line


def _read_source_file(path: _Path, encodings: tuple[str, ...] = ("utf-8-sig",)) -> str:
    """Read a source file trying configured encodings in order."""
    raw = path.read_bytes()
    last_error: UnicodeDecodeError | None = None
    for encoding in encodings:
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError as error:
            last_error = error
            continue
        return text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    raise UnicodeError(
        f"cannot decode {str(path)!r} with encodings {encodings!r}: {last_error}"
    ) from last_error


def _label(text: str):
    return _re.match(rf"^({_IDENTIFIER})[ \t]*::?", text)


def _constant_or_set(
    text: str, dialect: AssemblerDialect = _DEFAULT_DIALECT
) -> tuple[str, str, str] | None:
    kind: str | None = None
    match = _re.fullmatch(rf"\.equ\s+({_IDENTIFIER})\s*,\s*(.+)", text, _re.IGNORECASE)
    if match is None and dialect.allow_dotless_directives:
        match = _re.fullmatch(rf"equ\s+({_IDENTIFIER})\s*,\s*(.+)", text, _re.IGNORECASE)
    if match is None:
        match = _re.fullmatch(rf"({_IDENTIFIER})\s+EQU\s+(.+)", text, _re.IGNORECASE)
    if match is not None:
        kind = "const"
    else:
        match = _re.fullmatch(
            rf"\.set\s+({_IDENTIFIER})\s*,\s*(.+)", text, _re.IGNORECASE
        )
        if match is None:
            match = _re.fullmatch(rf"({_IDENTIFIER})\s+SET\s+(.+)", text, _re.IGNORECASE)
        if match is not None:
            kind = "set"
        else:
            if dialect.allow_double_eq_const:
                match = _re.fullmatch(rf"({_IDENTIFIER})\s*==\s*(.+)", text)
            if match is None:
                match = _re.fullmatch(rf"({_IDENTIFIER})\s*=\s*(.+)", text)
            if match is not None:
                kind = "const"
    if match is None or kind is None:
        return None
    name, expr = match.groups()
    return kind, name, expr.strip()


def _constant(text: str, dialect: AssemblerDialect = _DEFAULT_DIALECT):
    parsed = _constant_or_set(text, dialect)
    if parsed is None or parsed[0] != "const":
        return None
    return parsed[1], parsed[2]


def _integer_atom(text, *, signed=False):
    node = _ast.parse(text, mode="eval").body
    sign = 1
    if signed and isinstance(node, _ast.UnaryOp) and isinstance(node.op, _ast.USub):
        sign, node = -1, node.operand
    if not isinstance(node, _ast.Constant) or type(node.value) is not int:
        raise ValueError(f"{text!r} is not an integer literal")
    return sign * node.value


def _define_argument(text):
    name, separator, value = text.partition("=")
    if _re.fullmatch(_IDENTIFIER, name) is None:
        raise ValueError(f"{name!r} is not an identifier")
    if not separator:
        return name, 1
    if _re.fullmatch(r"-?[0-9][A-Za-z_0-9]*", value) is None:
        raise ValueError(f"{value!r} is not an integer literal")
    return name, _integer_atom(value, signed=True)


def _parse_number_token(token: str, *, suffix_radix: bool) -> int:
    low = token.lower()
    if low.startswith("0x"):
        return int(token, 0)
    if suffix_radix and low.endswith("h"):
        body = token[:-1]
        if (
            not body
            or body.startswith("_")
            or body.endswith("_")
            or not all(ch in _HEX_DIGITS or ch == "_" for ch in body)
        ):
            raise ValueError(f"invalid hexadecimal literal {token!r}")
        return int(body, 16)
    if low.startswith(("0b", "0o")) and (not suffix_radix or len(low) > 2):
        return int(token, 0)
    if suffix_radix and low[-1] in ("b", "d", "o"):
        digits = {"b": _BIN_DIGITS, "d": _DEC_DIGITS, "o": _OCT_DIGITS}[low[-1]]
        radix = {"b": 2, "d": 10, "o": 8}[low[-1]]
        body = token[:-1]
        if (
            not body
            or body.startswith("_")
            or body.endswith("_")
            or not all(ch in digits or ch == "_" for ch in body)
        ):
            raise ValueError(f"invalid integer literal {token!r}")
        return int(body, radix)
    if not suffix_radix and len(token) > 1 and token[0] == "0":
        if any(ch not in ("0", "_") for ch in token):
            raise ValueError(f"leading zeros in decimal literal {token!r}")
    return int(token, 10)


def _parse_char_literal(text: str, offset: int) -> tuple[int, int]:
    pos = offset + 1
    if pos >= len(text):
        raise ValueError("unterminated character literal")
    ch = text[pos]
    if ch == "\\":
        pos += 1
        if pos >= len(text):
            raise ValueError("unterminated escape in character literal")
        esc = text[pos]
        if esc in _CHAR_ESCAPES:
            code = _CHAR_ESCAPES[esc]
            pos += 1
        elif esc == "x":
            if pos + 2 >= len(text):
                raise ValueError("incomplete \\xHH escape in character literal")
            digits = text[pos + 1 : pos + 3]
            if not all(c in "0123456789abcdefABCDEF" for c in digits):
                raise ValueError(f"invalid \\x escape in character literal: {digits!r}")
            code = int(digits, 16)
            if code > 127:
                raise ValueError(f"non-ASCII character code {code} in character literal")
            pos += 3
        else:
            raise ValueError(f"unsupported escape \\{esc} in character literal")
    elif ch in ("'", "\n", "\r"):
        raise ValueError("invalid character literal")
    else:
        code = ord(ch)
        if code > 127:
            raise ValueError(f"non-ASCII character {ch!r} in character literal")
        pos += 1
    if pos >= len(text) or text[pos] != "'":
        raise ValueError("expected closing single quote in character literal")
    return code, pos + 1


def _tokenize_expression(
    text: str,
    context,
    dialect: AssemblerDialect,
    *,
    conditional: bool,
) -> list[tuple[str, object]]:
    tokens: list[tuple[str, object]] = []
    offset = 0
    length = len(text)
    expect_operand = True
    kind_label = "conditional expression" if conditional else "expression"
    while offset < length:
        while offset < length and text[offset].isspace():
            offset += 1
        if offset >= length:
            break
        ch = text[offset]
        if expect_operand:
            if ch == "'":
                if not dialect.char_literals:
                    context.fail(
                        f"invalid {kind_label} near {text[offset:]!r}"
                    )
                try:
                    code, offset = _parse_char_literal(text, offset)
                except ValueError as error:
                    context.fail(f"invalid {kind_label}: {error}")
                tokens.append(("INT", code))
                expect_operand = False
            elif ch == "$":
                next_ch = text[offset + 1] if offset + 1 < length else ""
                if dialect.prefix_radix and (next_ch.isalnum() or next_ch == "_"):
                    end = offset + 1
                    while end < length and (text[end].isalnum() or text[end] == "_"):
                        end += 1
                    body = text[offset + 1 : end]
                    if (
                        body.startswith("_")
                        or body.endswith("_")
                        or not all(c in _HEX_DIGITS or c == "_" for c in body)
                    ):
                        context.fail(
                            f"invalid {kind_label} hex literal {text[offset:end]!r}"
                        )
                    try:
                        val = int(body, 16)
                    except ValueError as error:
                        context.fail(
                            f"invalid {kind_label} hex literal {text[offset:end]!r}: {error}"
                        )
                    tokens.append(("INT", val))
                    offset = end
                    expect_operand = False
                elif dialect.current_addr_symbol == "$":
                    tokens.append(("ADDR", "$"))
                    offset += 1
                    expect_operand = False
                else:
                    context.fail(f"invalid {kind_label} near {text[offset:]!r}")
            elif ch == ".":
                if dialect.current_addr_symbol == ".":
                    tokens.append(("ADDR", "."))
                    offset += 1
                    expect_operand = False
                else:
                    context.fail(f"invalid {kind_label} near {text[offset:]!r}")
            elif ch == "%":
                if not dialect.prefix_radix:
                    context.fail(f"invalid {kind_label} near {text[offset:]!r}")
                end = offset + 1
                while end < length and (text[end].isalnum() or text[end] == "_"):
                    end += 1
                body = text[offset + 1 : end]
                if (
                    not body
                    or body.startswith("_")
                    or body.endswith("_")
                    or not all(c in _BIN_DIGITS or c == "_" for c in body)
                ):
                    context.fail(
                        f"invalid {kind_label} binary literal {text[offset:end]!r}"
                    )
                try:
                    val = int(body, 2)
                except ValueError as error:
                    context.fail(
                        f"invalid {kind_label} binary literal {text[offset:end]!r}: {error}"
                    )
                tokens.append(("INT", val))
                offset = end
                expect_operand = False
            elif ch.isdigit():
                end = offset
                while end < length and (text[end].isalnum() or text[end] == "_"):
                    end += 1
                tok = text[offset:end]
                try:
                    val = _parse_number_token(tok, suffix_radix=dialect.suffix_radix)
                except ValueError as error:
                    context.fail(f"invalid {kind_label} integer {tok!r}: {error}")
                tokens.append(("INT", val))
                offset = end
                expect_operand = False
            elif ch == "(":
                tokens.append(("OP", "("))
                offset += 1
            elif ch in "+-~" or (conditional and ch == "!"):
                tokens.append(("OP", ch))
                offset += 1
            elif ch == "#":
                if not dialect.allow_const_hash_prefix or (
                    tokens and tokens[-1] == ("OP", "#")
                ):
                    context.fail(f"invalid {kind_label} near {text[offset:]!r}")
                tokens.append(("OP", "#"))
                offset += 1
            elif ch.isalpha() or ch == "_":
                end = offset
                while end < length and (text[end].isalnum() or text[end] == "_"):
                    end += 1
                tok = text[offset:end]
                offset = end
                inside_defined = (
                    conditional
                    and len(tokens) >= 2
                    and tokens[-2][0] == "IDENT"
                    and str(tokens[-2][1]).lower() == "defined"
                    and tokens[-1] == ("OP", "(")
                )
                if conditional and tok == "not" and not inside_defined:
                    tokens.append(("OP", "not"))
                elif tok in ("True", "False", "None"):
                    context.fail(f"unsupported {kind_label} literal {tok!r}")
                elif dialect.allow_alpha_leading_hex and _is_alpha_leading_hex(tok):
                    try:
                        val = int(tok[:-1], 16)
                    except ValueError as error:
                        context.fail(
                            f"invalid {kind_label} hex literal {tok!r}: {error}"
                        )
                    tokens.append(("INT", val))
                    expect_operand = False
                else:
                    tokens.append(("IDENT", tok))
                    expect_operand = False
            else:
                context.fail(f"invalid {kind_label} near {text[offset:]!r}")
        else:
            two = text[offset : offset + 2]
            if ch == "(" and tokens and tokens[-1][0] == "IDENT":
                tokens.append(("OP", "("))
                offset += 1
                expect_operand = True
            elif ch == ")":
                tokens.append(("OP", ")"))
                offset += 1
            elif two in ("//", "<<", ">>") or (
                conditional and two in ("==", "!=", "<=", ">=", "&&", "||")
            ):
                tokens.append(("OP", two))
                offset += 2
                expect_operand = True
            elif ch in "+-*%&|^" or (conditional and ch in "<>"):
                tokens.append(("OP", ch))
                offset += 1
                expect_operand = True
            elif ch == "/":
                if not dialect.allow_slash_division:
                    context.fail(
                        f"invalid {kind_label}: operator '/' requires dialect allow_slash_division=True"
                    )
                tokens.append(("OP", "/"))
                offset += 1
                expect_operand = True
            elif conditional and (ch.isalpha() or ch == "_"):
                end = offset
                while end < length and (text[end].isalnum() or text[end] == "_"):
                    end += 1
                tok = text[offset:end]
                if tok in ("and", "or"):
                    tokens.append(("OP", tok))
                    offset = end
                    expect_operand = True
                else:
                    context.fail(f"unexpected {kind_label} token {tok!r}")
            else:
                context.fail(f"invalid {kind_label} near {text[offset:]!r}")
        if len(tokens) > 128:
            context.fail(f"{kind_label} too complex")
    tokens.append(("EOF", ""))
    return tokens


_BINARY_ALL = {
    "or": (1, _ast.Or),
    "||": (1, _ast.Or),
    "and": (2, _ast.And),
    "&&": (2, _ast.And),
    "==": (3, _ast.Eq),
    "!=": (3, _ast.NotEq),
    "<": (3, _ast.Lt),
    "<=": (3, _ast.LtE),
    ">": (3, _ast.Gt),
    ">=": (3, _ast.GtE),
    "|": (4, _ast.BitOr),
    "^": (5, _ast.BitXor),
    "&": (6, _ast.BitAnd),
    "<<": (7, _ast.LShift),
    ">>": (7, _ast.RShift),
    "+": (8, _ast.Add),
    "-": (8, _ast.Sub),
    "*": (9, _ast.Mult),
    "//": (9, _ast.FloorDiv),
    "/": (9, _ast.Div),
    "%": (9, _ast.Mod),
}
_PREFIX = {
    "+": _ast.UAdd,
    "-": _ast.USub,
    "~": _ast.Invert,
    "#": _ast.UAdd,
    "not": _ast.Not,
    "!": _ast.Not,
}


class _ExpressionParser:
    def __init__(
        self,
        text: str,
        context,
        dialect: AssemblerDialect,
        *,
        conditional: bool = False,
        allow_leading_hash: bool = True,
    ):
        self.context = context
        self.conditional = conditional
        self.kind_label = "conditional expression" if conditional else "expression"
        cleaned = text.strip()
        if not cleaned:
            context.fail(f"empty {self.kind_label}")
        if len(cleaned) > 4096:
            context.fail(f"{self.kind_label} too long")
        if not allow_leading_hash and cleaned.startswith("#"):
            context.fail(f"invalid {self.kind_label} near {cleaned!r}")
        self.tokens = _tokenize_expression(
            cleaned, context, dialect, conditional=conditional
        )
        self.index = 0
        self.node_count = 0

    def _node(self, node):
        self.node_count += 1
        if self.node_count > 128:
            self.context.fail(f"{self.kind_label} too complex")
        return node

    def _peek(self) -> tuple[str, object]:
        return self.tokens[self.index]

    def _take(self) -> tuple[str, object]:
        token = self.tokens[self.index]
        if token[0] != "EOF":
            self.index += 1
        return token

    def parse(self):
        result = self._expression(1, depth=0)
        kind, value = self._peek()
        if kind != "EOF":
            self.context.fail(f"unexpected {self.kind_label} token {value!r}")
        return result

    def _expression(self, precedence: int, depth: int):
        if depth > 64:
            self.context.fail(f"{self.kind_label} nesting depth exceeds limit")
        kind, value = self._take()
        if kind == "OP" and value in _PREFIX:
            if not self.conditional and value in ("not", "!"):
                self.context.fail(f"expected operand, got {value!r}")
            left = self._node(
                _ast.UnaryOp(
                    op=_PREFIX[value](),
                    operand=self._expression(10, depth + 1),
                )
            )
        elif kind == "OP" and value == "(":
            left = self._expression(1, depth + 1)
            if self._take() != ("OP", ")"):
                self.context.fail(f"expected closing parenthesis in {self.kind_label}")
        elif kind == "INT":
            left = self._node(_ast.Constant(value=value))
        elif kind == "ADDR":
            left = self._node(_CurrentAddr(str(value)))
        elif kind == "IDENT":
            name = str(value)
            if self._peek() == ("OP", "("):
                self._take()
                lowered = name.lower()
                if self.conditional and lowered == "defined":
                    arg_kind, arg_val = self._take()
                    if arg_kind == "OP" and arg_val == "not":
                        arg_id = "not"
                    elif arg_kind == "IDENT":
                        arg_id = str(arg_val)
                    else:
                        self.context.fail(
                            f"defined() expects an identifier, got {arg_val!r}"
                        )
                    if self._take() != ("OP", ")"):
                        self.context.fail("expected closing parenthesis in defined()")
                    left = self._node(
                        _ast.Call(
                            func=_ast.Name(id="defined"),
                            args=[self._node(_ast.Name(id=arg_id))],
                            keywords=[],
                        )
                    )
                elif lowered in ("low", "high"):
                    arg = self._expression(1, depth + 1)
                    if self._take() != ("OP", ")"):
                        self.context.fail(
                            f"expected closing parenthesis in {lowered}()"
                        )
                    left = self._node(
                        _ast.Call(
                            func=_ast.Name(id=lowered),
                            args=[arg],
                            keywords=[],
                        )
                    )
                else:
                    self.context.fail(f"unsupported expression call {name!r}")
            elif self.conditional and name in ("and", "or"):
                self.context.fail(f"expected conditional operand, got {name!r}")
            else:
                left = self._node(_ast.Name(id=name))
        else:
            self.context.fail(f"expected {self.kind_label} operand, got {value!r}")

        while self._peek()[0] == "OP":
            op_tok = str(self._peek()[1])
            entry = _BINARY_ALL.get(op_tok)
            if entry is None:
                break
            level, operation = entry
            if not self.conditional and level <= 3:
                break
            if level < precedence:
                break
            self._take()
            right = self._expression(level + 1, depth + 1)
            if op_tok in ("&&", "||"):
                left = self._node(_ShortCircuitOp(op_tok, left, right))
                continue
            operator = operation()
            if isinstance(operator, _ast.boolop):
                left = self._node(_ast.BoolOp(op=operator, values=[left, right]))
            elif isinstance(operator, _ast.cmpop):
                left = self._node(
                    _ast.Compare(left=left, ops=[operator], comparators=[right])
                )
            else:
                left = self._node(_ast.BinOp(left=left, op=operator, right=right))
        return left


def _parse_expression(
    text: str,
    context,
    dialect: AssemblerDialect = _DEFAULT_DIALECT,
    *,
    conditional: bool = False,
    allow_leading_hash: bool = True,
):
    return _ExpressionParser(
        text,
        context,
        dialect,
        conditional=conditional,
        allow_leading_hash=allow_leading_hash,
    ).parse()


def _split_preproc_directive(text: str, allow_dotless: bool) -> tuple[str, str]:
    match = _PREPROC_COND_RE.match(text)
    if match is not None:
        return "." + match.group(1).lower(), match.group(2).strip()
    match = _PREPROC_SIMPLE_RE.match(text)
    if match is not None:
        return "." + match.group(1).lower(), match.group(2).strip()
    if allow_dotless and not text.startswith(".") and _label(text) is None:
        match = _DOTLESS_COND_RE.match(text)
        if match is not None:
            return "." + match.group(1).lower(), match.group(2).strip()
        match = _DOTLESS_SIMPLE_RE.match(text)
        if match is not None:
            return "." + match.group(1).lower(), match.group(2).strip()
    return "", ""


@_dataclass
class _Branch:
    line: int
    active: bool
    taken: bool
    otherwise: bool = False


@_dataclass
class _Expansion:
    sources: dict[str, str]
    lines: list[tuple[str, int, str, tuple[str, ...]]]
    includes: list[dict]
    used: bool = False


def _absolute(path):
    return _Path(_os.path.abspath(path))


def _source_key(path, root):
    if root is not None and path.is_relative_to(root):
        return path.relative_to(root).as_posix()
    return path.as_posix()


class _Preprocessor:
    def __init__(
        self,
        filename,
        source,
        include_paths,
        defines,
        context,
        replay,
        dialect: AssemblerDialect = _DEFAULT_DIALECT,
    ):
        self.context = context
        self.dialect = dialect
        self.context.constants = {
            context.name_key(name): value for name, value in defines.items()
        }
        self.context.const_names = set(self.context.constants)
        self.expansion = _Expansion({filename: source}, [], [])
        self.replay = replay
        virtual = filename.startswith("<") and filename.endswith(">")
        main = None if virtual or replay is not None else _absolute(filename)
        self.root = None if main is None else main.parent
        self.search = (
            ()
            if replay is not None
            else tuple(_absolute(path) for path in include_paths)
        )
        self.cache = (
            {} if main is None else {_os.path.normcase(str(main)): (filename, source)}
        )
        self._walk(filename, source, main, (filename,), ())
        if replay is not None:
            sources, includes = replay
            if len(self.expansion.includes) != len(includes):
                self.context.fail("unconsumed include bindings")
            if self.expansion.sources.keys() != sources.keys():
                self.context.fail("unreferenced source keys in bundle")

    def _locate(self, including, text, path):
        if self.replay is not None:
            sources, includes = self.replay
            index = len(self.expansion.includes)
            if index >= len(includes):
                self.context.fail(f"missing include binding for {text!r}")
            record = includes[index]
            site = (including, self.context.line, text)
            if (
                not isinstance(record, dict)
                or (record.get("from"), record.get("line"), record.get("text")) != site
            ):
                self.context.fail(f"include binding {index} does not match {site!r}")
            key = record.get("to")
            if not isinstance(key, str) or key not in sources:
                self.context.fail(f"unknown include source key {key!r}")
            return key, sources[key], None
        dirs = self.search if path is None else (path.parent, *self.search)
        for directory in dirs:
            candidate = _absolute(directory / text)
            identity = _os.path.normcase(str(candidate))
            if identity not in self.cache:
                try:
                    source = _read_source_file(candidate, self.dialect.source_encodings)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except (OSError, UnicodeError) as error:
                    self.context.fail(
                        f"cannot read include {str(candidate)!r}: {error}"
                    )
                self.cache[identity] = (_source_key(candidate, self.root), source)
            key, source = self.cache[identity]
            return key, source, candidate
        self.context.fail(
            f"include {text!r} not found; searched {[str(item) for item in dirs]!r}"
        )

    def _condition(self, directive, rest):
        if directive in (".ifdef", ".ifndef"):
            if not _re.fullmatch(_IDENTIFIER, rest):
                self.context.fail(f"{directive} expects an identifier, got {rest!r}")
            _check_symbol_name(rest, self.context)
            key = self.context.name_key(rest)
            present = (
                key in self.context.constants or key in self.context.set_names
            )
            return present if directive == ".ifdef" else not present
        node = _parse_expression(rest, self.context, self.dialect, conditional=True)
        return bool(self.context._evaluate(node, (), True, conditional=True))

    def _branch(self, directive, rest, stack, opening):
        if directive in (".elsif", ".elif"):
            directive = ".elseif"
        active = not stack or stack[-1].active
        if directive in (".if", ".ifdef", ".ifndef"):
            taken = active and self._condition(directive, rest)
            stack.append(_Branch(self.context.line, taken, taken))
            return
        if not stack:
            origin = f" (condition opened at {opening})" if opening is not None else ""
            self.context.fail(
                f"unmatched {directive}; conditions must open and close in the same file{origin}"
            )
        if directive in (".else", ".endif") and rest:
            self.context.fail(f"unexpected text {rest!r} after {directive}")
        if directive == ".endif":
            stack.pop()
            return
        branch = stack[-1]
        if branch.otherwise:
            self.context.fail(
                f"{directive} after .else for condition opened at line {branch.line}"
            )
        parent = len(stack) < 2 or stack[-2].active
        branch.active = (
            parent
            and not branch.taken
            and (directive == ".else" or self._condition(directive, rest))
        )
        branch.taken |= branch.active
        branch.otherwise = directive == ".else"

    def _walk(self, key, source, path, keys, chain, opening=None):
        stack = []
        for number, original in enumerate(source.splitlines(), 1):
            self.context.filename, self.context.line, self.context.chain = (
                key,
                number,
                chain,
            )
            text = _strip_comment(original, self.dialect.comment_prefixes).strip()
            directive, rest = _split_preproc_directive(
                text, self.dialect.allow_dotless_directives
            )
            if directive in (
                ".if",
                ".elseif",
                ".elsif",
                ".elif",
                ".else",
                ".endif",
                ".ifdef",
                ".ifndef",
            ):
                self.expansion.used = True
                self._branch(directive, rest, stack, opening)
                continue
            if directive == ".include":
                self.expansion.used = True
            if stack and not stack[-1].active:
                continue
            if directive == ".include":
                include = _re.fullmatch(r'"([^"]+)"|\'([^\']+)\'', rest)
                if not include:
                    self.context.fail(f"invalid include syntax: {original!r}")
                inc_target = include[1] if include[1] is not None else include[2]
                if len(keys) > 16:
                    self.context.fail("include depth exceeds 16")
                target, content, target_path = self._locate(key, inc_target, path)
                if target in keys:
                    self.context.fail(f"include cycle: {' -> '.join((*keys, target))}")
                self.expansion.sources[target] = content
                self.expansion.includes.append(
                    {"from": key, "line": number, "text": inc_target, "to": target}
                )
                self._walk(
                    target,
                    content,
                    target_path,
                    (*keys, target),
                    (*chain, f"{key}:{number}"),
                    f"{key}:{stack[-1].line}" if stack else opening,
                )
                continue
            if label := _label(text):
                _check_symbol_name(label[1], self.context)
                self.context.label_names.add(self.context.name_key(label[1]))
                text = text[label.end() :].strip()
            if assigned := _constant_or_set(text, self.dialect):
                kind, name, expression = assigned
                _check_symbol_name(name, self.context)
                sym_key = self.context.name_key(name)
                if kind == "set":
                    self.expansion.used = True
                    if (
                        sym_key in self.context.const_names
                        or sym_key in self.context.label_names
                    ):
                        self.context.fail(f"duplicate name {name!r}")
                    self.context.set_names.add(sym_key)
                    try:
                        val = self.context.expression(expression, without_labels=True)
                    except Exception:
                        self.context.set_values.pop(sym_key, None)
                    else:
                        self.context.set_values[sym_key] = val
                else:
                    if sym_key in self.context.set_names:
                        self.context.fail(f"duplicate name {name!r}")
                    self.context.const_names.add(sym_key)
                    self.context.constants.setdefault(sym_key, expression)
            self.expansion.lines.append((key, number, original, chain))
        if stack:
            self.context.filename, self.context.line, self.context.chain = (
                key,
                stack[-1].line,
                chain,
            )
            self.context.fail(
                "unterminated condition; expected .endif in the same file"
            )
