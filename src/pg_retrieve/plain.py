"""Values PostgreSQL cannot store, refused where they enter (docs/spec.md 11.1).

A `text` or `jsonb` value holds no NUL character and no lone surrogate, and JSON no
infinity or NaN. All of them get through a JSON parser.
"""

from __future__ import annotations

import math
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, model_validator
from pydantic_core import PydanticCustomError

_BAD = re.compile("[\x00\ud800-\udfff]")
_INT_BITS = 14_000  # about 4,200 digits; Python writes no integer of more than 4,300


def unstorable(value: Any) -> str | None:
    """What is wrong with a string or number, or None."""
    if isinstance(value, str):
        m = _BAD.search(value)
        if m is None:
            return None
        what = "a NUL character" if m[0] == "\x00" else "a lone surrogate"
        return f"{what} in line {value.count(chr(10), 0, m.start()) + 1}"
    if isinstance(value, float) and not math.isfinite(value):
        return "a number that is not finite"
    if isinstance(value, int) and value.bit_length() > _INT_BITS:
        return "a number that is too large"
    return None


def problem(value: Any) -> str | None:
    """The first unstorable value in parsed JSON, as `path: what`; safe to print."""
    todo: list[tuple[str, Any]] = [("", value)]
    while todo:
        path, v = todo.pop()
        if isinstance(v, dict):
            for k in v:
                if (what := unstorable(k)) is not None:
                    return _at(path, f"{what} of a key")
            todo += [(f"{path}.{k}" if path else str(k), x) for k, x in reversed(v.items())]
        elif isinstance(v, list | tuple):
            for i, x in enumerate(v):  # scalars at once: a vector has a thousand numbers
                if (what := unstorable(x)) is not None:
                    return _at(f"{path}[{i}]", what)
            nested = [(f"{path}[{i}]", x) for i, x in enumerate(v) if isinstance(x, dict | list)]
            todo += reversed(nested)
        elif (what := unstorable(v)) is not None:
            return _at(path, what)
    return None


def _at(path: str, what: str) -> str:
    return f"{path}: {what}" if path else what


class Body(BaseModel):
    """A request body: no unknown fields, nothing that cannot be stored."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _storable(cls, data: Any) -> Any:
        if (found := problem(data)) is not None:
            raise PydanticCustomError("unstorable", "{problem}", {"problem": found})
        return data
