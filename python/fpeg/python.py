# SPDX-FileCopyrightText: 2026 Dominik Schwimmbeck
# SPDX-License-Identifier: MIT OR Apache-2.0

"""Python's own `ast` from the Python grammar that comes with fpeg, positions included.

`parse(source)` gives what `ast.parse(source)` gives, which the tests check over CPython's
library. `ToAst` is the transformer behind it, to extend together with the grammar: a grammar
that starts with `%extends "python"` and a subclass of `ToAst` with methods for its new rules.
Both build the `ast` of the running Python, 3.11 or newer, and raise `SyntaxError` for syntax
newer than it, as its own parser does.
"""

import __future__

import ast as python_ast
import re
import sys
import unicodedata
from typing import Any, cast

import fpeg

# The ast of Python 3.15, which the type checker, set to the oldest Python fpeg runs on, does
# not know whole.
ast: Any = python_ast

__all__ = ["GRAMMAR", "ToAst", "ToAstBase", "parse"]

#: The Python grammar that comes with fpeg, Python 3.15.
GRAMMAR = fpeg.Grammar('%extends "python"')

# The ast is that of the running Python: syntax newer than it is a SyntaxError, as its own
# parser has it.
_RUNNING = sys.version_info[:2]


def _needs(version: tuple[int, int], what: str) -> None:
    if version > _RUNNING:
        raise SyntaxError(f"{what} need Python {version[0]}.{version[1]} or newer")


def _lazy(lazy: Any) -> dict[str, int]:
    """Return the keyword of an import's field is_lazy, which Python 3.15 added."""
    if lazy is not None:
        _needs((3, 15), "lazy imports")
    return {"is_lazy": int(lazy is not None)} if _RUNNING >= (3, 15) else {}


def _default(default: Any) -> list[Any]:
    if default is not None:
        _needs((3, 13), "defaults of type parameters")
    return [default] if _RUNNING >= (3, 13) else []


def _check_except_types(node: Any) -> None:
    """Refuse the types of an except clause without parentheses before Python 3.14."""
    types = node.field("types")
    if isinstance(types, fpeg.Tree) and types.data == "tuple_expression":
        _needs((3, 14), "exception types without parentheses")


def _check_unpacked(unpacked: bool) -> None:
    """Refuse an unpacked element of a comprehension before Python 3.15."""
    if unpacked:
        _needs((3, 15), "starred elements in comprehensions")


def _type_params(params: Any) -> list[Any]:
    """Return the positional type_params of a definition, which Python 3.12 added."""
    return [params or []] if _RUNNING >= (3, 12) else []


# CPython's parser shares one instance of each context among its nodes, and so does this one.
_LOAD = ast.Load()
_STORE = ast.Store()
_DEL = ast.Del()

_BINARY = {
    "+": ast.Add,
    "-": ast.Sub,
    "*": ast.Mult,
    "/": ast.Div,
    "//": ast.FloorDiv,
    "%": ast.Mod,
    "**": ast.Pow,
    "<<": ast.LShift,
    ">>": ast.RShift,
    "&": ast.BitAnd,
    "|": ast.BitOr,
    "^": ast.BitXor,
    "@": ast.MatMult,
}
_AUGMENTED = {op + "=": kind for op, kind in _BINARY.items()}
_UNARY = {"+": ast.UAdd, "-": ast.USub, "~": ast.Invert}
# What CPython's messages call an expression that is no target, where not "expression".
_NO_TARGET = {ast.Constant: "literal", ast.Call: "function call"}
_COMPARE = {
    "==": ast.Eq,
    "!=": ast.NotEq,
    "<": ast.Lt,
    "<=": ast.LtE,
    ">": ast.Gt,
    ">=": ast.GtE,
    "in": ast.In,
    "is": ast.Is,
}
_SIMPLE_ESCAPES = {
    "\\": "\\",
    "'": "'",
    '"': '"',
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
}
# A \N escape in the source text of a string, whose backslash is not itself escaped.
_NAMED_ESCAPE = re.compile(r"(?<!\\)(?:\\\\)*\\N\{[^}]*\}")
# The hex digits that follow each letter of an escape by code.
_HEX_ESCAPES = {"x": 2, "u": 4, "U": 8}


def _name_of(value: Any) -> str:
    """Return the identifier of a NAME, which the transformer gives as a `Name`."""
    return value.id if isinstance(value, ast.Name) else str(value)


def _error_at(node: Any, message: str) -> SyntaxError:
    """Return a `SyntaxError` at the start of a node."""
    error = SyntaxError(message)
    if getattr(node, "lineno", None) is not None:
        error.lineno, error.offset = node.lineno, node.col_offset + 1
    return error


def _with_context(expr: Any, context: Any) -> Any:
    """Give a target and the targets inside it the context of a store or a deletion.

    An expression that is no target raises `SyntaxError`, as in CPython's parser.
    """
    todo = [expr]
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
            node.ctx = context
        elif isinstance(node, ast.Starred):
            if context is _DEL:
                raise _error_at(node, "cannot delete starred")
            node.ctx = context
            todo.append(node.value)
        elif isinstance(node, (ast.Tuple, ast.List)):
            node.ctx = context
            todo.extend(node.elts)
        else:
            verb = "delete" if context is _DEL else "assign to"
            what = _NO_TARGET.get(type(node), "expression")
            raise _error_at(node, f"cannot {verb} {what}")
    return expr


def _flat(statements: list[Any]) -> list[Any]:
    """Return the statements with each list among them, at any depth, in its place.

    A line of simple statements gives a list of them, and the method of a subclass may give a
    list for one statement.
    """
    out: list[Any] = []
    pending = statements[::-1]
    while pending:
        statement = pending.pop()
        if isinstance(statement, list):
            pending.extend(cast(list[Any], statement)[::-1])
        else:
            out.append(statement)
    return out


def _block(statements: list[Any]) -> list[Any]:
    """Return the statements of a block or a module, each compound one ending with its last."""
    out = _flat(statements)
    for statement in out:
        _statement_end(statement)
    return out


def _statement_end(statement: Any) -> tuple[int | None, int | None]:
    """Return where a statement ends, a compound one where its last statement ends.

    The end of a compound statement is set here. The node of a block also holds the line
    breaks after that statement.
    """
    for name in ("finalbody", "orelse", "handlers", "cases", "body"):
        items = getattr(statement, name, None)
        if items:
            end = _statement_end(items[-1])
            if "end_lineno" not in statement._attributes:
                return end
            # A statement that a method built inside has no end, and leaves the stamped one.
            if end[0] is not None:
                statement.end_lineno, statement.end_col_offset = end
            break
    return statement.end_lineno, statement.end_col_offset


def _spanning(value: Any, first: Any, last: Any) -> Any:
    """Give a value the position from the start of one node to the end of another."""
    value.lineno, value.col_offset = first.lineno, first.col_offset
    value.end_lineno, value.end_col_offset = last.end_lineno, last.end_col_offset
    return value


def _parameter_arg(name: Any, annotation: Any) -> Any:
    """Return a parameter from its name to its annotation.

    Its node also holds its stars or default.
    """
    return _spanning(ast.arg(_name_of(name), annotation), name, annotation or name)


def _no_arguments() -> Any:
    return ast.arguments([], [], None, [], [], None, [])


def _arguments_of(items: list[Any]) -> Any:
    """Sort the parameters of a function or a lambda into the lists of `ast.arguments`."""
    posonly: list[Any] = []
    args: list[Any] = []
    defaults: list[Any] = []
    vararg = kwarg = None
    kwonly: list[Any] = []
    kw_defaults: list[Any] = []
    keyword_only = False
    for item in items:
        if item == "/":
            posonly, args = args, []
            continue
        if item == "*":
            keyword_only = True
            continue
        stars, default = _take(item, "fpeg_star", 0), _take(item, "fpeg_default")
        if stars == 1:
            vararg = item
            keyword_only = True
        elif stars == 2:
            kwarg = item
        elif keyword_only:
            kwonly.append(item)
            kw_defaults.append(default)
        else:
            args.append(item)
            if default is not None:
                defaults.append(default)
    return ast.arguments(posonly, args, vararg, kwonly, kw_defaults, kwarg, defaults)


def _take(node: Any, marker: str, default: Any = None) -> Any:
    """Return a marker that one method left on a node for another, and remove it."""
    value = getattr(node, marker, default)
    if hasattr(node, marker):
        delattr(node, marker)
    return value


def _dotted(parts: list[Any]) -> Any:
    """Names joined by dots as attributes of the first, each spanning the names up to it."""
    value = parts[0]
    for part in parts[1:]:
        value = _spanning(ast.Attribute(value, _name_of(part), _LOAD), value, part)
    return value


def _line_feeds(text: str) -> str:
    """Source text with each line break as one line feed, as CPython reads it."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _decode(text: str, raw: bool, braces: bool) -> str:
    """Return the value of the text of a string part.

    Escapes are taken where it is not raw, and doubled braces made single in an f-string or
    t-string.
    """
    out: list[str] = []
    i = 0
    while i < len(text):
        c = text[i]
        if braces and c in "{}" and text.startswith(c * 2, i):
            out.append(c)
            i += 2
            continue
        if c != "\\" or raw:
            out.append(c)
            i += 1
            continue
        nxt = text[i + 1 : i + 2]
        if nxt in _SIMPLE_ESCAPES:
            out.append(_SIMPLE_ESCAPES[nxt])
            i += 2
        elif nxt == "\r":
            i += 3 if text.startswith("\r\n", i + 1) else 2
        elif nxt == "\n":
            i += 2
        elif "0" <= nxt <= "7":
            j = i + 1
            while j < len(text) and j < i + 4 and "0" <= text[j] <= "7":
                j += 1
            out.append(chr(int(text[i + 1 : j], 8)))
            i = j
        elif nxt in _HEX_ESCAPES or (nxt == "N" and text.startswith("{", i + 2)):
            # An escape that Python cannot decode is a syntax error, as in a string without `f`.
            try:
                if nxt == "N":
                    end = text.index("}", i + 3)
                    out.append(unicodedata.lookup(text[i + 3 : end]))
                    i = end + 1
                else:
                    size = _HEX_ESCAPES[nxt]
                    out.append(chr(int(text[i + 2 : i + 2 + size], 16)))
                    i += 2 + size
            except (KeyError, ValueError) as error:
                raise SyntaxError(f"(unicode error) {error}") from None
        else:
            out.append("\\")
            i += 1
    return "".join(out)


def _finished(pieces: list[Any], raw: bool, braces: bool) -> list[Any]:
    """Return the values of an f-string, a t-string or a format spec.

    The texts are decoded, the format specs of fields finished, the text of a field with "="
    put before the field, and adjacent texts joined.
    """
    out: list[Any] = []
    for piece in pieces:
        if isinstance(piece, ast.Constant):
            piece.value = _decode(_line_feeds(piece.value), raw, braces)
            out.append(piece)
            continue
        spec = piece.format_spec
        if spec is not None:
            source = "".join(v.value for v in spec.values if isinstance(v, ast.Constant))
            texts = all(isinstance(v, ast.Constant) for v in spec.values)
            spec.values = _finished(spec.values, raw, False)
            # From Python 3.12 a format spec of text alone is a bare constant when it holds a \N
            # escape, from 3.13 when more text follows the escape. Before 3.14 the constant
            # starts after the colon.
            ends = [m.end() for m in _NAMED_ESCAPE.finditer(source)]
            last = len(source) if _RUNNING >= (3, 13) else len(source) + 1
            if _RUNNING >= (3, 12) and texts and not raw and any(end < last for end in ends):
                piece.format_spec = ast.copy_location(spec.values[0], spec)
                if _RUNNING < (3, 14):
                    piece.format_spec.col_offset += 1
        debug = _take(piece, "fpeg_debug")
        if not braces:
            # A field inside a format spec stays a field, in a t-string too.
            _take(piece, "fpeg_source")
        if debug is not None:
            text = _text_at(debug, piece.lineno, piece.col_offset + 1)
            spec = piece.format_spec
            if isinstance(spec, ast.Constant) and _RUNNING < (3, 14) and piece.conversion == -1:
                # There the text runs up to the bare constant of the format spec.
                text.end_lineno, text.end_col_offset = spec.lineno, spec.col_offset
            out.append(text)
        out.append(piece)
    return _joined(out)


def _joined(pieces: list[Any]) -> list[Any]:
    """Join each run of adjacent texts into one constant that spans the run.

    Empty texts are left out.
    """
    out: list[Any] = []
    run: list[Any] = []
    for piece in [*pieces, None]:
        if isinstance(piece, ast.Constant):
            run.append(piece)
            continue
        text = "".join(p.value for p in run)
        if text:
            out.append(_spanning(ast.Constant(text), run[0], run[-1]))
        run = []
        if piece is not None:
            out.append(piece)
    return out


def _text_at(text: str, lineno: int, col_offset: int) -> Any:
    """Return a constant of source text that starts at a position and ends with the text."""
    lines = text.split("\n")
    end = len(lines[-1].encode()) + (col_offset if len(lines) == 1 else 0)
    constant = ast.Constant(text)
    constant.lineno, constant.col_offset = lineno, col_offset
    constant.end_lineno, constant.end_col_offset = lineno + len(lines) - 1, end
    return constant


def _field_source(node: Any, ends: tuple[str, ...]) -> str:
    """Return the text of a replacement field from after its brace.

    It ends where the first of the fields `ends` or the closing brace starts.
    """
    text = node.text[1:]
    end = len(text) - 1
    for name in ends:
        item = node.field(name)
        if item is not None:
            start = item.start_pos if isinstance(item, fpeg.Token) else item.meta.start_pos
            end = min(end, start - node.meta.start_pos - 1)
    return _line_feeds(text[:end])


def _old_fstring_positions(joined: Any, parts: list[Any]) -> None:
    """Give the values of an f-string the positions Python 3.11 gives them.

    Before Python 3.12 a text or field of an f-string spans the whole string expression, and a
    format spec the f-string it is in, as does a text that ends the spec.
    """
    whole = _spanning(ast.Constant(None), parts[0], parts[-1])
    for part in parts:
        values = part.values if isinstance(part, ast.JoinedStr) else [part]
        todo = [v for v in values if isinstance(v, ast.FormattedValue)]
        while todo:
            field = todo.pop()
            # A tuple after a line break behind the brace starts at the f-string's line.
            if _take(field.value, "fpeg_line_start"):
                same = part.lineno == field.value.lineno
                field.value.col_offset = part.col_offset if same else 0
            if field.format_spec is None:
                continue
            ast.copy_location(field.format_spec, part)
            specs = field.format_spec.values
            for inner in specs:
                ends = inner is specs[-1] and isinstance(inner, ast.Constant)
                ast.copy_location(inner, part if ends else whole)
                if isinstance(inner, ast.FormattedValue):
                    todo.append(inner)
    for value in joined.values:
        ast.copy_location(value, whole)


def _check_old_fstring(quote: str, pieces: list[Any], depth: int = 0) -> None:
    """Raise `SyntaxError` for a field Python 3.11 rejects in an f-string.

    Before Python 3.12 the string ends at its own quote and a single-quoted one at a line break,
    the expression of a field is not starred and holds no backslash or comment, and a format
    spec holds fields whose own format spec holds none.
    """
    for piece in pieces:
        if not isinstance(piece, ast.FormattedValue):
            continue
        if depth > 1:
            raise SyntaxError("f-string: expressions nested too deeply")
        if isinstance(piece.value, ast.Starred):
            raise SyntaxError("f-string: cannot use starred expression here")
        source = getattr(piece, "fpeg_source", "")
        if quote in source:
            raise SyntaxError("f-string: expecting '}'")
        if len(quote) == 1 and "\n" in source:
            raise SyntaxError("unterminated string literal")
        if "\\" in source:
            raise SyntaxError("f-string expression part cannot include a backslash")
        if "#" in source:
            raise SyntaxError("f-string expression part cannot include '#'")
        if piece.format_spec is not None:
            _check_old_fstring(quote, piece.format_spec.values, depth + 1)


def _interpolation(value: Any) -> Any:
    """Turn a replacement field of a t-string into an `Interpolation` with its source text."""
    if not isinstance(value, ast.FormattedValue):
        return value
    source = _take(value, "fpeg_source")
    out = ast.Interpolation(value.value, source, value.conversion, value.format_spec)
    return ast.copy_location(out, value)


class ToAstBase(fpeg.Transformer):
    """The methods that turn the tree of the Python grammar into Python's `ast`.

    They read the positions of the values they get, which a subclass gives them. They build
    the `ast` of the running Python and raise `SyntaxError` for syntax newer than it.
    """

    # Statements

    def start(self, statements: Any) -> Any:
        module = ast.Module(body=_block(statements), type_ignores=[])
        if _RUNNING >= (3, 14):
            # Python 3.14 checks the features of the future imports that start a module, after
            # its docstring.
            first = int(ast.get_docstring(module, clean=False) is not None)
            for statement in module.body[first:]:
                if not isinstance(statement, ast.ImportFrom) or statement.level:
                    break
                if statement.module != "__future__":
                    break
                for alias in statement.names:
                    if alias.name == "braces":
                        raise _error_at(alias, "not a chance")
                    if alias.name not in __future__.all_feature_names:
                        raise _error_at(alias, f"future feature {alias.name} is not defined")
        return module

    def simple_statements(self, items: Any) -> Any:
        return _flat(items)

    def indented_block(self, statements: Any) -> Any:
        return _block(statements)

    def annotated_assign(self, target: Any, annotation: Any, value: Any, *, node: Any) -> Any:
        if isinstance(target, (ast.Tuple, ast.List)):
            kind = "tuple" if isinstance(target, ast.Tuple) else "list"
            raise _error_at(target, f"only single target (not {kind}) can be annotated")
        written = node.field("target")
        simple = int(isinstance(target, ast.Name) and not isinstance(written, fpeg.Tree))
        return ast.AnnAssign(_with_context(target, _STORE), annotation, value, simple)

    def assign(self, targets: Any, value: Any) -> Any:
        return ast.Assign([_with_context(t, _STORE) for t in targets], value)

    def augmented_assign(self, target: Any, op: Any, value: Any) -> Any:
        if isinstance(target, (ast.Tuple, ast.List)):
            kind = "tuple" if isinstance(target, ast.Tuple) else "list"
            raise _error_at(target, f"'{kind}' is an illegal expression for augmented assignment")
        return ast.AugAssign(_with_context(target, _STORE), _AUGMENTED[str(op)](), value)

    def type_alias(self, name: Any, params: Any, value: Any) -> Any:
        _needs((3, 12), "type statements")
        return ast.TypeAlias(_with_context(name, _STORE), params or [], value)

    def return_(self, value: Any) -> Any:
        return ast.Return(value)

    def raise_(self, exception: Any, cause: Any) -> Any:
        return ast.Raise(exception, cause)

    def pass_(self) -> Any:
        return ast.Pass()

    def break_(self) -> Any:
        return ast.Break()

    def continue_(self) -> Any:
        return ast.Continue()

    def del_(self, targets: Any, *, node: Any) -> Any:
        bare = getattr(node.field("targets"), "data", None) == "tuple_expression"
        items = targets.elts if bare else [targets]
        return ast.Delete([_with_context(t, _DEL) for t in items])

    def yield_statement(self, value: Any) -> Any:
        return ast.Expr(value)

    def assert_(self, test: Any, message: Any) -> Any:
        return ast.Assert(test, message)

    def global_(self, names: Any) -> Any:
        return ast.Global([_name_of(n) for n in names])

    def nonlocal_(self, names: Any) -> Any:
        return ast.Nonlocal([_name_of(n) for n in names])

    def expression_statement(self, value: Any) -> Any:
        return ast.Expr(value)

    def import_name(self, lazy: Any, names: Any) -> Any:
        return ast.Import(names, **_lazy(lazy))

    def dotted_as_name(self, name: str, alias: Any) -> Any:
        return ast.alias(name, None if alias is None else _name_of(alias))

    def dotted_name(self, parts: Any) -> str:
        return ".".join(_name_of(p) for p in parts)

    def import_from(self, lazy: Any, levels: Any, module: Any, names: Any) -> Any:
        level = sum(len(str(dots)) for dots in levels)
        listed = cast(list[Any], names) if isinstance(names, list) else [names]
        if lazy is not None and module == "__future__" and not level:
            raise SyntaxError("lazy from __future__ import is not allowed")
        return ast.ImportFrom(module, listed, level, **_lazy(lazy))

    def import_all(self) -> Any:
        return ast.alias("*")

    def import_list(self, items: Any) -> Any:
        return items

    def import_as_name(self, name: Any, alias: Any) -> Any:
        return ast.alias(_name_of(name), None if alias is None else _name_of(alias))

    def decorated(self, decorators: Any, definition: Any) -> Any:
        if isinstance(definition, list):
            raise TypeError("a decorated definition is one statement, not a list of them")
        # Before any that the method of a subclass gave the definition, which stay last.
        definition.decorator_list = [*decorators, *definition.decorator_list]
        return definition

    def decorator(self, value: Any) -> Any:
        return value

    def function_def(
        self, name: Any, params: Any, parameters: Any, returns: Any, body: Any, *, node: Any
    ) -> Any:
        # The field async names no parameter, so the node tells.
        kind = ast.AsyncFunctionDef if node.field("async") is not None else ast.FunctionDef
        arguments = parameters or _no_arguments()
        return kind(_name_of(name), arguments, body, [], returns, None, *_type_params(params))

    def class_def(self, name: Any, params: Any, bases: Any, body: Any) -> Any:
        none: tuple[list[Any], list[Any]] = ([], [])
        args, keywords = bases or none
        return ast.ClassDef(_name_of(name), args, keywords, body, [], *_type_params(params))

    def if_(self, test: Any, body: Any, branches: Any, orelse: Any) -> Any:
        rest: list[Any] = orelse or []
        for branch in reversed(branches):
            branch.orelse = rest
            rest = [branch]
        return ast.If(test, body, rest)

    def elif_(self, test: Any, body: Any) -> Any:
        return ast.If(test, body, [])

    def while_(self, test: Any, body: Any, orelse: Any) -> Any:
        return ast.While(test, body, orelse or [])

    def for_(self, targets: Any, iter: Any, body: Any, orelse: Any, *, node: Any) -> Any:
        kind = ast.AsyncFor if node.field("async") is not None else ast.For
        return kind(_with_context(targets, _STORE), iter, body, orelse or [])

    def with_(self, items: Any, body: Any, *, node: Any) -> Any:
        kind = ast.AsyncWith if node.field("async") is not None else ast.With
        return kind(items, body)

    def with_list(self, items: Any) -> Any:
        return items

    def with_item(self, context: Any, target: Any) -> Any:
        return ast.withitem(context, None if target is None else _with_context(target, _STORE))

    def try_(self, body: Any, handlers: Any, orelse: Any, final: Any, *, node: Any) -> Any:
        star = any(getattr(h, "data", None) == "except_star" for h in node.field("handlers"))
        kind = ast.TryStar if star else ast.Try
        for handler in handlers:
            _statement_end(handler)
        return kind(body, handlers, orelse or [], final or [])

    def except_(self, types: Any, name: Any, body: Any, *, node: Any) -> Any:
        _check_except_types(node)
        return ast.ExceptHandler(types, None if name is None else _name_of(name), body)

    def except_star(self, types: Any, name: Any, body: Any, *, node: Any) -> Any:
        _check_except_types(node)
        return ast.ExceptHandler(types, None if name is None else _name_of(name), body)

    def match(self, subject: Any, cases: Any) -> Any:
        return ast.Match(subject, cases)

    def case(self, pattern: Any, guard: Any, body: Any) -> Any:
        return ast.match_case(pattern, guard, body)

    # Patterns

    def sequence_pattern(self, items: Any) -> Any:
        return ast.MatchSequence(items)

    def as_pattern(self, pattern: Any, target: Any) -> Any:
        return ast.MatchAs(pattern, _name_of(target))

    def or_pattern(self, alternatives: Any) -> Any:
        return ast.MatchOr(alternatives)

    def literal_pattern(self, value: Any) -> Any:
        if isinstance(value, fpeg.Token):
            return ast.MatchSingleton({"None": None, "True": True, "False": False}[str(value)])
        return ast.MatchValue(value)

    def complex_number(self, real: Any, op: Any, imaginary: Any) -> Any:
        return ast.BinOp(real, _BINARY[str(op)](), imaginary)

    def signed_number(self, sign: Any, number: Any) -> Any:
        if sign is None:
            return number
        if str(sign) == "+":
            _needs((3, 15), "plus signs in patterns")
        return ast.UnaryOp(_UNARY[str(sign)](), number)

    def class_pattern(self, children: Any) -> Any:
        # The field class names no parameter, and comes first.
        class_, arguments = children[0], children[1:]
        positional = [a for a in arguments if not isinstance(a, tuple)]
        keywords = [cast(tuple[Any, Any], a) for a in arguments if isinstance(a, tuple)]
        return ast.MatchClass(
            class_, positional, [k for k, _ in keywords], [p for _, p in keywords]
        )

    def keyword_pattern(self, name: Any, pattern: Any) -> Any:
        return (_name_of(name), pattern)

    def value_pattern(self, parts: Any) -> Any:
        return ast.MatchValue(_dotted(parts))

    def wildcard_pattern(self) -> Any:
        return ast.MatchAs()

    def capture_pattern(self, name: Any) -> Any:
        return ast.MatchAs(name=_name_of(name))

    def group_pattern(self, pattern: Any) -> Any:
        return pattern

    def star_pattern(self, target: Any) -> Any:
        name = _name_of(target)
        return ast.MatchStar(None if name == "_" else name)

    def mapping_pattern(self, items: Any) -> Any:
        pairs = [cast(tuple[Any, Any], i) for i in items if isinstance(i, tuple)]
        rest = next((i for i in items if isinstance(i, str)), None)
        return ast.MatchMapping([k for k, _ in pairs], [p for _, p in pairs], rest)

    def key_pattern(self, key: Any, pattern: Any) -> Any:
        if isinstance(key, ast.MatchSingleton):
            value = ast.Constant(key.value)
            ast.copy_location(value, key)
            return (value, pattern)
        return (key.value, pattern)

    def double_star_pattern(self, target: Any) -> str:
        return _name_of(target)

    def pattern_name(self, parts: Any) -> Any:
        return _dotted(parts)

    # Parameters and arguments

    def parameters(self, items: Any) -> Any:
        return _arguments_of(items)

    def lambda_parameters(self, items: Any) -> Any:
        return _arguments_of(items)

    def positional_only(self) -> str:
        return "/"

    def parameter(self, name: Any, annotation: Any, default: Any) -> Any:
        arg = _parameter_arg(name, annotation)
        arg.fpeg_default = default
        return arg

    def var_positional(self, name: Any, annotation: Any) -> Any:
        if name is None:
            return "*"
        arg = _parameter_arg(name, annotation)
        arg.fpeg_star = 1
        return arg

    def var_keyword(self, name: Any, annotation: Any) -> Any:
        arg = _parameter_arg(name, annotation)
        arg.fpeg_star = 2
        return arg

    def type_params(self, items: Any) -> Any:
        return items

    # Python 3.12 added type parameters, and 3.13 their defaults.

    def param_spec(self, name: Any, default: Any) -> Any:
        _needs((3, 12), "type parameters")
        return ast.ParamSpec(_name_of(name), *_default(default))

    def type_var_tuple(self, name: Any, default: Any) -> Any:
        _needs((3, 12), "type parameters")
        return ast.TypeVarTuple(_name_of(name), *_default(default))

    def type_var(self, name: Any, bound: Any, default: Any) -> Any:
        _needs((3, 12), "type parameters")
        return ast.TypeVar(_name_of(name), bound, *_default(default))

    def arguments(self, items: Any) -> Any:
        keywords = [i for i in items if isinstance(i, ast.keyword)]
        return [i for i in items if not isinstance(i, ast.keyword)], keywords

    def starred(self, value: Any) -> Any:
        return ast.Starred(value, _LOAD)

    def double_starred(self, value: Any) -> Any:
        return ast.keyword(None, value)

    def keyword(self, name: Any, value: Any) -> Any:
        return ast.keyword(_name_of(name), value)

    # Expressions

    def tuple_expression(self, items: Any) -> Any:
        return ast.Tuple(items, _LOAD)

    def named_expression(self, target: Any, value: Any) -> Any:
        return ast.NamedExpr(_with_context(target, _STORE), value)

    def yield_from(self, value: Any) -> Any:
        return ast.YieldFrom(value)

    def yield_(self, value: Any) -> Any:
        return ast.Yield(value)

    def lambda_(self, parameters: Any, body: Any) -> Any:
        return ast.Lambda(parameters or _no_arguments(), body)

    def if_expression(self, body: Any, test: Any, orelse: Any) -> Any:
        return ast.IfExp(test, body, orelse)

    def bool_or(self, values: Any) -> Any:
        return ast.BoolOp(ast.Or(), values)

    def bool_and(self, values: Any) -> Any:
        return ast.BoolOp(ast.And(), values)

    def not_(self, operand: Any) -> Any:
        return ast.UnaryOp(ast.Not(), operand)

    def compare(self, left: Any, operators: Any, comparators: Any) -> Any:
        return ast.Compare(left, operators, comparators)

    def not_in(self) -> Any:
        return ast.NotIn()

    def is_not(self) -> Any:
        return ast.IsNot()

    def operator(self, op: Any) -> Any:
        return _COMPARE[str(op)]()

    def binary(self, left: Any, op: Any, right: Any, base: Any, exponent: Any) -> Any:
        if base is not None:
            return ast.BinOp(base, ast.Pow(), exponent)
        return ast.BinOp(left, _BINARY[str(op)](), right)

    def unary(self, op: Any, operand: Any) -> Any:
        return ast.UnaryOp(_UNARY[str(op)](), operand)

    def await_(self, value: Any) -> Any:
        return ast.Await(value)

    def call(self, func: Any, arguments: Any) -> Any:
        if isinstance(arguments, ast.GeneratorExp):
            return ast.Call(func, [arguments], [])
        none: tuple[list[Any], list[Any]] = ([], [])
        args, keywords = arguments or none
        return ast.Call(func, args, keywords)

    def subscript(self, value: Any, slices: Any) -> Any:
        return ast.Subscript(value, slices, _LOAD)

    def slices(self, items: Any, *, node: Any) -> Any:
        # A starred item alone is a tuple of one, as in CPython.
        if (
            len(items) == 1
            and not isinstance(items[0], ast.Starred)
            and not node.text.rstrip().endswith(",")
        ):
            return items[0]
        return ast.Tuple(items, _LOAD)

    def slice(self, lower: Any, upper: Any, step: Any) -> Any:
        return ast.Slice(lower, upper, step)

    def attribute(self, value: Any, attribute: Any) -> Any:
        return ast.Attribute(value, _name_of(attribute), _LOAD)

    def true(self) -> Any:
        return ast.Constant(True)

    def false(self) -> Any:
        return ast.Constant(False)

    def none(self) -> Any:
        return ast.Constant(None)

    def ellipsis(self) -> Any:
        return ast.Constant(Ellipsis)

    def NAME(self, token: fpeg.Token) -> Any:
        # Python reads identifiers in NFKC.
        # A plain str: up to Python 3.14, normalize gives back a normalized token itself.
        return ast.Name(unicodedata.normalize("NFKC", str(token)), _LOAD)

    def NUMBER(self, token: fpeg.Token) -> Any:
        text = str(token)
        # Most numbers are plain decimal integers, which int reads without running the compiler.
        # Past the digit limit of int, literal_eval gives the error that Python gives.
        if text.isdigit():
            try:
                return ast.Constant(int(text))
            except ValueError:
                pass
        return ast.Constant(ast.literal_eval(text))

    def tuple(self, items: Any) -> Any:
        return ast.Tuple(items, _LOAD)

    def group(self, value: Any) -> Any:
        return value

    def generator_expression(self, element: Any, clauses: Any) -> Any:
        _check_unpacked(isinstance(element, ast.Starred))
        return ast.GeneratorExp(element, clauses)

    def list(self, items: Any) -> Any:
        return ast.List(items, _LOAD)

    def list_comprehension(self, element: Any, clauses: Any) -> Any:
        _check_unpacked(isinstance(element, ast.Starred))
        return ast.ListComp(element, clauses)

    def dict(self, items: Any) -> Any:
        keys = [None if isinstance(i, ast.keyword) else i[0] for i in items]
        values = [i.value if isinstance(i, ast.keyword) else i[1] for i in items]
        return ast.Dict(keys, values)

    def pair(self, key: Any, value: Any) -> Any:
        return (key, value)

    def set(self, items: Any) -> Any:
        return ast.Set(items)

    def dict_comprehension(self, key: Any, value: Any, element: Any, clauses: Any) -> Any:
        if element is not None:
            _check_unpacked(True)
            return ast.DictComp(element.value, None, clauses)
        return ast.DictComp(key, value, clauses)

    def set_comprehension(self, element: Any, clauses: Any) -> Any:
        _check_unpacked(isinstance(element, ast.Starred))
        return ast.SetComp(element, clauses)

    def comprehension(self, clauses: Any) -> Any:
        return clauses

    def for_if(self, targets: Any, iter: Any, conditions: Any, *, node: Any) -> Any:
        target = _with_context(targets, _STORE)
        return ast.comprehension(target, iter, conditions, int(node.field("async") is not None))

    # Strings

    def STRING(self, token: fpeg.Token) -> Any:
        text = str(token)
        # A string in single quotes without prefix or escape means the text between its quotes,
        # which needs no compiler. A null character keeps the error that literal_eval gives.
        short = text[0] in "'\"" and not text.startswith(("'''", '"""'))
        if short and "\\" not in text and "\0" not in text:
            return ast.Constant(text[1:-1])
        return ast.Constant(ast.literal_eval(text))

    def BYTES(self, token: fpeg.Token) -> Any:
        return ast.literal_eval(str(token))

    def strings(self, parts: Any, *, node: Any) -> Any:
        if isinstance(parts[0], bytes):
            return ast.Constant(b"".join(parts))
        if all(isinstance(p, ast.Constant) for p in parts):
            kind = "u" if node.text[:1] in "uU" else None
            return ast.Constant("".join(p.value for p in parts), kind)
        # Python 3.14 added t-strings, an older one has no TemplateStr (and makes none).
        template = getattr(ast, "TemplateStr", None)
        kind = template if template and isinstance(parts[0], template) else ast.JoinedStr
        out = kind(_joined([v for p in parts for v in (p.values if isinstance(p, kind) else [p])]))
        if _RUNNING < (3, 12):
            _old_fstring_positions(out, parts)
        return out

    # The f-string or t-string decodes the texts in it, since it knows whether it is raw.

    def F_TEXT(self, token: fpeg.Token) -> Any:
        return ast.Constant(str(token))

    def F_SPEC_TEXT(self, token: fpeg.Token) -> Any:
        return ast.Constant(str(token))

    def fstring(self, prefix: Any, parts: Any, *, node: Any) -> Any:
        if _RUNNING < (3, 12):
            text = node.text[len(str(prefix)) :]
            _check_old_fstring(text[:3] if text[:3] in ('"""', "'''") else text[:1], parts)
        values = _finished(parts, "r" in str(prefix).lower(), True)
        if "t" in str(prefix).lower():
            _needs((3, 14), "t-strings")
            return ast.TemplateStr([_interpolation(v) for v in values])
        for value in values:
            _take(value, "fpeg_source")
        return ast.JoinedStr(values)

    def replacement_field(
        self, value: Any, debug: Any, conversion: Any, format: Any, *, node: Any
    ) -> Any:
        if _RUNNING < (3, 12) and conversion is not None:
            # Python 3.11 ends a conversion at the colon or brace right after its letter.
            item = node.field("conversion")
            end = (
                item.end_pos if isinstance(item, fpeg.Token) else item.meta.end_pos
            ) - node.meta.start_pos
            if node.text[end] not in ":}":
                raise SyntaxError("f-string: expecting '}'")
        code = ord(conversion) if conversion is not None else -1
        if debug is not None and conversion is None and format is None:
            code = ord("r")
        formatted = ast.FormattedValue(value, code, format)
        # An interpolation keeps the text of its expression, and "=" puts it before the field.
        formatted.fpeg_source = _field_source(node, ("debug", "conversion", "format"))
        item = node.field("value")
        if _RUNNING < (3, 12) and isinstance(item, fpeg.Tree) and item.data == "tuple_expression":
            # Python 3.11 parses the text of the field in parentheses, which take the places of
            # its brace and of the character that ends the expression.
            leading = _line_feeds(node.text[1 : item.meta.start_pos - node.meta.start_pos])
            lineno = value.lineno - leading.count("\n")
            col_offset = value.col_offset - len(leading.encode()) - 1
            end = _text_at(f"({formatted.fpeg_source})", lineno, col_offset)
            value.lineno, value.end_lineno = lineno, end.end_lineno
            value.end_col_offset = end.end_col_offset
            if "\n" in leading:
                value.fpeg_line_start = True
            else:
                value.col_offset = col_offset
        if debug is not None:
            formatted.fpeg_debug = _field_source(node, ("conversion", "format"))
        return formatted

    def conversion(self, name: Any) -> str:
        return str(name)

    def format_spec(self, parts: Any) -> Any:
        return ast.JoinedStr(parts)


class ToAst(ToAstBase, positions="ast"):
    """The tree of the Python grammar as Python's `ast`, with positions stamped natively."""


def parse(
    source: str,
    *,
    max_steps: int | None = None,
    max_depth: int | None = None,
    max_memory: int | None = None,
) -> Any:
    """Return the `ast` of a source as the Python grammar reads it, positions included.

    The limits are those of `Grammar.parse`. Syntax newer than the running Python raises
    `SyntaxError`, as its own parser does.
    """
    transformer = ToAst()
    tree = GRAMMAR.parse(source, max_steps=max_steps, max_depth=max_depth, max_memory=max_memory)
    return transformer.transform(tree)
