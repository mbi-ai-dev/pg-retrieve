"""Lexical queries: terms, phrases and exclusions as tsquery expressions (docs/spec.md 13.3).

    lifetime "b quark" -charm        terms are ORed and scored; a phrase in double quotes
                                     restricts the candidates; a term or phrase with a
                                     leading "-" excludes them

The index's normaliser runs on every part, and its prose and symbol tokens become
queries in the configurations they were stored with (2.4, 6.3). A phrase that mixes
prose and symbols cannot be matched by position, because the two are stored as separate
parts of the tsvector; it then requires all of its tokens.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from psycopg import sql

from pg_retrieve.lexical import PROSE_CONFIG, SYMBOL_CONFIG
from pg_retrieve.normalising import Normaliser

_PIECE = re.compile(r'(-?)"([^"]*)"|(-?)(\S+)')
EMPTY = sql.SQL("''::tsquery")


@dataclass(frozen=True)
class LexQuery:
    score: sql.Composable  # the ORed terms, or the phrases' words without any, ranked
    candidates: sql.Composable  # score AND phrases AND NOT exclusions
    constraints: sql.Composable | None  # phrases AND NOT exclusions, if any
    lexemes: sql.Composable  # text[] of the lexemes `score` matches, for BM25 (6.4)


@dataclass(frozen=True)
class Parsed:
    terms: list[str]
    phrases: list[str]
    excluded: list[tuple[str, bool]]  # (text, is a phrase)


def parse(text: str) -> Parsed:
    terms: list[str] = []
    phrases: list[str] = []
    excluded: list[tuple[str, bool]] = []
    for m in _PIECE.finditer(text):
        if m[2] is not None:  # a quoted phrase
            if not m[2].strip():
                continue
            if m[1]:
                excluded.append((m[2], True))
            else:
                phrases.append(m[2])
        elif m[3] and m[4] not in ("", "-"):
            excluded.append((m[4], False))
        else:
            terms.append(m[4])
    return Parsed(terms, phrases, excluded)


def _cast(expr: sql.Composable) -> sql.Composable:
    return sql.SQL("({})::tsquery").format(expr)


def _any(config: str, text: str) -> sql.Composable:
    """Any word of `text`, as the configuration stores it (plainto ANDs; OR instead)."""
    if not text.strip():
        return EMPTY
    return _cast(
        sql.SQL("replace(plainto_tsquery({}, {})::text, ' & ', ' | ')").format(
            sql.Literal(config), sql.Literal(text)
        )
    )


def _or(*qs: sql.Composable) -> sql.Composable:
    return sql.SQL("(") + sql.SQL(" || ").join(qs) + sql.SQL(")")


def _and(*qs: sql.Composable) -> sql.Composable:
    return sql.SQL("(") + sql.SQL(" && ").join(qs) + sql.SQL(")")


def _any_token(norm: Normaliser, text: str) -> sql.Composable:
    prose, symbols = norm.split(text)
    return _or(_any(PROSE_CONFIG, prose), _any(SYMBOL_CONFIG, " ".join(symbols)))


def _phrase(norm: Normaliser, text: str) -> sql.Composable:
    prose, symbols = norm.split(text)
    has_prose = bool(prose.strip())
    if has_prose and symbols:  # stored in separate parts: no positions to compare
        return _and(
            sql.SQL("plainto_tsquery({}, {})").format(
                sql.Literal(PROSE_CONFIG), sql.Literal(prose)
            ),
            sql.SQL("plainto_tsquery({}, {})").format(
                sql.Literal(SYMBOL_CONFIG), sql.Literal(" ".join(symbols))
            ),
        )
    config, words = (PROSE_CONFIG, prose) if has_prose else (SYMBOL_CONFIG, " ".join(symbols))
    if not words.strip():
        return EMPTY
    return sql.SQL("phraseto_tsquery({}, {})").format(sql.Literal(config), sql.Literal(words))


def _lexemes(norm: Normaliser, text: str) -> sql.Composable:
    """The distinct lexemes `_any_token` matches, as the stored text has them (6.4)."""
    prose, symbols = norm.split(text)
    return sql.SQL("tsvector_to_array(to_tsvector({}, {}) || to_tsvector({}, {}))").format(
        sql.Literal(PROSE_CONFIG),
        sql.Literal(prose),
        sql.Literal(SYMBOL_CONFIG),
        sql.Literal(" ".join(symbols)),
    )


def build(norm: Normaliser, text: str) -> LexQuery:
    p = parse(text)
    terms, words = " ".join(p.terms), " ".join(p.phrases)
    score, lexemes = _any_token(norm, terms), _lexemes(norm, terms)
    if p.phrases:  # scored by their words when no term is left, stopwords being none
        score = sql.SQL("(CASE WHEN numnode({0}) > 0 THEN {0} ELSE {1} END)").format(
            score, _any_token(norm, words)
        )
        lexemes = sql.SQL("(CASE WHEN cardinality({0}) > 0 THEN {0} ELSE {1} END)").format(
            lexemes, _lexemes(norm, words)
        )
    rest = [_phrase(norm, ph) for ph in p.phrases]
    rest += [
        sql.SQL("!!{}").format(_phrase(norm, e) if is_phrase else _any_token(norm, e))
        for e, is_phrase in p.excluded
    ]
    return LexQuery(
        score,
        _and(score, *rest),
        _and(*rest) if rest else None,
        lexemes,
    )
