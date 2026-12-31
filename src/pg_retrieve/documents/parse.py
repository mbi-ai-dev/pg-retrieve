"""Frontmatter, title and line counts of a stored Markdown text (docs/spec.md 9.2, 10.2)."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import yaml

from pg_retrieve import plain

_H1 = re.compile(r"^#[ \t]+(.+?)[ \t]*#*[ \t]*$", re.M)


@dataclass(frozen=True)
class Parsed:
    frontmatter: dict[str, Any]
    body_start: int  # character offset where the body begins
    warnings: list[str] = field(default_factory=list)


_UNREADABLE = (yaml.YAMLError, ValueError, LookupError, AttributeError, TypeError, RecursionError)
"""PyYAML's constructors raise plain errors for values such as `1995-00-00` or `!!int ""`."""
_LEFT_OUT = object()

MAX_COPIED = 100_000
"""What the aliases of one frontmatter may repeat, in values plus characters."""


class _CopiedTooMuch(yaml.MarkedYAMLError):
    pass


class _Loader(yaml.SafeLoader):
    """Refuses aliases that would repeat more than `MAX_COPIED`. A few nested aliases or
    merge keys can stand for billions of values, so this counts them while the document is
    composed, where an alias is still a reference and nothing has been copied."""

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._size = 0  # of what was composed so far, with every alias written out
        self._copied = 0
        self._sizes: dict[yaml.Node, int] = {}

    def compose_node(self, parent: yaml.Node | None, index: Any) -> yaml.Node | None:
        alias = self.check_event(yaml.AliasEvent)
        mark = self.peek_event().start_mark  # type: ignore[no-untyped-call]
        before = self._size
        node = super().compose_node(parent, index)
        if node is None:
            return None
        if alias:
            size = self._sizes.get(node)
            if size is None:
                raise yaml.MarkedYAMLError(problem="alias to itself", problem_mark=mark)
            self._size += size
            self._copied += size
            if self._copied > MAX_COPIED:
                raise _CopiedTooMuch(problem="aliases repeat too much", problem_mark=mark)
        else:
            self._size += 1 + (len(node.value) if isinstance(node, yaml.ScalarNode) else 0)
            self._sizes[node] = self._size - before
        return node


def _plain(value: Any, path: str, left_out: list[str]) -> Any:
    """The value as plain JSON, with dates and timestamps as ISO strings. What JSON or the
    database cannot hold is left out, and its path added to `left_out`."""
    if isinstance(value, dict):
        keys = ((k if isinstance(k, str) else str(k), v) for k, v in value.items())
        return dict(_kept(((k, f"{path}.{k}" if path else k, v) for k, v in keys), left_out))
    if isinstance(value, list | tuple):
        items = ((i, f"{path}[{i}]", v) for i, v in enumerate(value))
        return [v for _, v in _kept(items, left_out)]
    if isinstance(value, dt.datetime | dt.date):
        return value.isoformat()
    if isinstance(value, str | int | float | None) and plain.unstorable(value) is None:
        return value
    left_out.append(ascii(path)[1:-1])
    return _LEFT_OUT


def _kept(items: Iterable[tuple[Any, str, Any]], left_out: list[str]) -> Iterable[tuple[Any, Any]]:
    for key, path, value in items:
        if plain.unstorable(key) is not None:
            left_out.append(ascii(path)[1:-1])
        elif (v := _plain(value, path, left_out)) is not _LEFT_OUT:
            yield key, v


def split_frontmatter(text: str) -> Parsed:
    """The YAML mapping between `---` and `---` (or `...`) at the start, if any."""
    if not text.startswith("---\n"):
        return Parsed({}, 0)
    pos = 4
    while True:
        end = text.find("\n", pos)
        line = text[pos:] if end < 0 else text[pos:end]
        if line.rstrip() in ("---", "..."):
            header = text[4:pos]
            body_start = len(text) if end < 0 else end + 1
            break
        if end < 0:
            return Parsed({}, 0, ["frontmatter is not closed; read as body"])
        pos = end + 1
    try:
        data = yaml.load(header, _Loader)
        left_out: list[str] = []
        values = _plain(data, "", left_out)
    except _UNREADABLE as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 2}" if mark is not None else ""
        what = "aliases repeat too much" if isinstance(exc, _CopiedTooMuch) else "does not parse"
        return Parsed({}, body_start, [f"frontmatter {what}{where}; ignored"])
    if data is None:
        return Parsed({}, body_start)
    if not isinstance(data, dict):
        return Parsed({}, body_start, ["frontmatter is not a mapping; ignored"])
    warnings = []
    if left_out:
        more = f" and {len(left_out) - 5} more" if len(left_out) > 5 else ""
        names = ", ".join(left_out[:5])
        warnings.append(f"frontmatter values that cannot be stored were left out: {names}{more}")
    return Parsed(values, body_start, warnings)


def title_of(metadata: dict[str, Any], text: str, body_start: int, doc_id: str) -> str:
    title = metadata.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    m = _H1.search(text, body_start)
    if m:
        return m.group(1).strip()
    return doc_id


def count_lines(text: str) -> int:
    """Lines as an editor shows them; a final newline does not start a new line."""
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)
