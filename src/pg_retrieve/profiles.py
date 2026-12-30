"""Profiles: declared metadata fields and alias schemes (docs/spec.md 7, appendix A).

Deriving is pure: metadata in, filter values and aliases out, with a list of problems
instead of exceptions, so a write can report all of them at once (10.2).
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Any

from pg_retrieve import persons

INT_MAX = 2**63 - 1
"""The range of an `int` field: it is compared as `bigint`."""
FIELD_TYPES = ("keyword", "keyword[]", "int", "date", "person[]", "text")

BUILTIN: dict[str, dict[str, Any]] = {
    "generic": {
        "fields": {
            "title": {"type": "text"},
            "tags": {"type": "keyword[]"},
            "date": {"type": "date"},
        },
        "aliases": {},
    },
    "scientific": {
        "fields": {
            "year": {"type": "int"},
            "kind": {"type": "keyword"},
            "category": {"type": "keyword"},
            "languages": {"type": "keyword[]"},
            "authors": {"type": "person[]"},
            "supervisors": {"type": "person[]"},
            "collaborations": {"type": "keyword[]"},
            "keywords": {"type": "keyword[]"},
            "topics": {"type": "keyword[]", "from": "card.topics"},
            "detectors": {"type": "keyword[]", "from": "card.detectors"},
            "data_years": {"type": "keyword[]", "from": "card.data_years"},
            "title": {"type": "text"},
        },
        "listing": {"fields": ["year", "kind", "languages"], "summary": "card.summary"},
        "aliases": {
            "doi": {"from": "doi", "normalise": ["trim", "lower", "strip_prefix:https://doi.org/"]},
            "arxiv": {
                "from": "arxiv",
                "normalise": ["trim", "lower", "strip_prefix:arxiv:", "replace:v[0-9]+$:"],
            },
            "report": {"from": "report_numbers", "normalise": ["trim", "upper", "collapse_space"]},
            "inspire": {"from": "inspire"},
            "cds": {"from": "cds"},
        },
    },
}


@dataclass
class Derived:
    fields: dict[str, Any] = field(default_factory=dict)
    person_keys: dict[str, list[str]] = field(default_factory=dict)  # 7.3
    aliases: set[tuple[str, str]] = field(default_factory=set)
    problems: list[str] = field(default_factory=list)


def lookup(metadata: dict[str, Any], path: str) -> Any:
    """`card.topics` -> metadata["card"]["topics"]; None when any step is missing."""
    node: Any = metadata
    for key in path.split("."):
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


# field types (10.2) ----------------------------------------------------------------------

_SCALAR = str | int | float | bool


def _keyword(v: Any) -> str | None:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, _SCALAR):
        return str(v)
    return None


def coerce(kind: str, v: Any) -> tuple[Any, bool]:
    """(value, ok) for one declared type."""
    match kind:
        case "keyword":
            k = _keyword(v)
            return k, k is not None
        case "keyword[]" | "person[]":
            items = v if isinstance(v, list) else [v]
            out = [_keyword(i) for i in items]
            if any(o is None for o in out):
                return None, False
            return out, True
        case "int":
            if isinstance(v, str) and v.strip().isdecimal() and len(v) < 100:
                v = int(v.strip())
            ok = isinstance(v, int) and not isinstance(v, bool) and -INT_MAX <= v <= INT_MAX
            return (v, True) if ok else (None, False)
        case "date":
            if isinstance(v, dt.datetime):
                return v.date().isoformat(), True
            if isinstance(v, dt.date):
                return v.isoformat(), True
            if isinstance(v, str):
                try:
                    return dt.date.fromisoformat(v.strip()[:10]).isoformat(), True
                except ValueError:
                    return None, False
            return None, False
        case "text":
            return (v, True) if isinstance(v, str) else (None, False)
    return None, False


# alias normalisation (7.4) -------------------------------------------------------------


def normalise(steps: list[str], value: str) -> str:
    for step in steps:
        if step == "lower":
            value = value.lower()
        elif step == "upper":
            value = value.upper()
        elif step == "trim":
            value = value.strip()
        elif step == "collapse_space":
            value = " ".join(value.split())
        elif step.startswith("strip_prefix:"):
            prefix = step[len("strip_prefix:") :]
            if value.lower().startswith(prefix.lower()):
                value = value[len(prefix) :]
        elif step.startswith("replace:"):
            pattern, _, repl = step[len("replace:") :].rpartition(":")
            value = re.sub(pattern, repl, value)
        else:
            raise ValueError(f"unknown normalisation step {step!r}")
    return value


def derive(profile: dict[str, Any], metadata: dict[str, Any]) -> Derived:
    """Filter values and aliases from metadata, with every problem found."""
    out = Derived()
    for name, spec in profile.get("fields", {}).items():
        raw = lookup(metadata, spec.get("from", name))
        if raw is None:
            continue
        value, ok = coerce(spec["type"], raw)
        if ok:
            out.fields[name] = value
            if spec["type"] == "person[]":
                out.person_keys[name] = persons.keys(value)
        else:
            out.problems.append(f"field {name}: not a valid {spec['type']}: {raw!r:.80}")
    for scheme, spec in profile.get("aliases", {}).items():
        raw = lookup(metadata, spec.get("from", scheme))
        if raw is None:
            continue
        for item in raw if isinstance(raw, list) else [raw]:
            text = _keyword(item)
            if text is None:
                out.problems.append(f"alias {scheme}: not a string: {item!r:.80}")
                continue
            value = normalise(spec.get("normalise", []), text)
            if value:
                out.aliases.add((scheme, value))
    return out


def payload_aliases(profile: dict[str, Any], given: list[str]) -> Derived:
    """`scheme:value` strings from the payload, normalised by the declared scheme."""
    out = Derived()
    declared = profile.get("aliases", {})
    for entry in given:
        scheme, sep, value = entry.partition(":")
        scheme = scheme.strip()
        if not sep or not scheme or not value.strip():
            out.problems.append(f"alias {entry!r}: expected scheme:value")
            continue
        steps = declared.get(scheme, {}).get("normalise", ["trim"])
        value = normalise(steps, value)
        if value:
            out.aliases.add((scheme, value))
    return out
