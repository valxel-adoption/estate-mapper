"""Shared pieces for the parser packs: grammars, tree walking and string literals.

A pack turns one file into `UnitFacts` deterministically. The facts are the ground truth the map
stage's model output is checked against (C3), so packs favour precision over recall: a fact a pack
reports must be in the code."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from functools import cache
from typing import Protocol

import tree_sitter as ts

from ..models import Evidence, UnitFacts


class ParserPack(Protocol):
    languages: tuple[str, ...]

    def facts(self, path: str, source: bytes) -> UnitFacts: ...


@cache
def language(name: str) -> ts.Language:
    if name == "java":
        import tree_sitter_java as m

        return ts.Language(m.language())
    if name == "typescript":
        import tree_sitter_typescript as m

        return ts.Language(m.language_typescript())
    if name == "tsx":
        import tree_sitter_typescript as m

        return ts.Language(m.language_tsx())
    if name == "python":
        import tree_sitter_python as m

        return ts.Language(m.language())
    if name == "go":
        import tree_sitter_go as m

        return ts.Language(m.language())
    if name == "csharp":
        import tree_sitter_c_sharp as m

        return ts.Language(m.language())
    raise KeyError(name)


def parse(lang: str, source: bytes) -> ts.Node:
    return ts.Parser(language(lang)).parse(source).root_node


def walk(node: ts.Node) -> Iterator[ts.Node]:
    """Every node, depth first, without recursion."""
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))


def text(node: ts.Node | None) -> str:
    if node is None or node.text is None:
        return ""
    return node.text.decode("utf-8", "replace")


def line(node: ts.Node) -> int:
    return node.start_point[0] + 1


def evidence(path: str, node: ts.Node, max_quote: int = 160) -> Evidence:
    quote = text(node).splitlines()[0] if text(node) else ""
    return Evidence(path=path, line=line(node), quote=quote[:max_quote] or None)


_INTERP = re.compile(r"\$\{[^}]*\}|\{[^}]*\}|%[sdv]")


def unquote(raw: str, normalize: bool = True) -> str | None:
    """The value of a string or template literal, with interpolations written as {param} (unless
    normalize is False). None when the literal isn't a plain or template string."""
    raw = raw.strip()
    for prefix in ("r", "b", "f", "rb", "br", "u"):
        if raw.lower().startswith(prefix) and raw[len(prefix) : len(prefix) + 1] in "\"'":
            raw = raw[len(prefix) :]
            break
    if len(raw) >= 6 and raw[:3] in ('"""', "'''") and raw[-3:] == raw[:3]:
        body = raw[3:-3]
    elif len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'`":
        body = raw[1:-1]
    else:
        return None
    return _INTERP.sub("{param}", body) if normalize else body


def first_string_arg(args: ts.Node | None, string_types: tuple[str, ...]) -> tuple[str, ts.Node] | None:
    """The first argument, when it is a string literal."""
    if args is None:
        return None
    for child in args.named_children:
        if child.type in ("comment",):
            continue
        if child.type in string_types:
            value = unquote(text(child))
            return (value, child) if value is not None else None
        return None
    return None


HTTP_METHODS = {"get", "post", "put", "delete", "patch", "head", "options"}


def looks_like_route(path: str) -> bool:
    return path.startswith("/") and " " not in path and len(path) < 300


def looks_like_url(value: str) -> bool:
    return value.startswith(("http://", "https://", "/", "{param}", "${")) and " " not in value


Visitor = Callable[[ts.Node], None]


def empty() -> UnitFacts:
    return UnitFacts()
