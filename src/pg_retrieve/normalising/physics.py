"""The `physics` normaliser: a port of the sibling repository's `searchnorm.mjs` (2.3).

All spellings of a physics symbol meet on one canonical token:

    αs, α_s, alpha_s, $\\alpha_{S}$  -> alphasx     Z0, Z⁰, Z°, $Z^0$     -> z0
    e+e−, e+e-, $e^+e^-$            -> epem        W±, $W^{\\pm}$         -> wpm
    √s, \\sqrt{s}, sqrt(s), sqrt s   -> sqrtsx      pT, p_T, $p_{\\rm T}$  -> pt

Math spans become the tokens of their symbols; plain words stay as they are; newlines
outside math are kept. The code does what needs a parser; the vocabulary is the lexicon.
The output equals the original's character for character. Each call records the symbol
tokens it produced, so `split` can hand prose and symbols to different text-search
configurations (2.4); a word of the text equal to a produced token counts as a symbol.
The `x` suffix on tokens with a word-like ending is kept from the original, so tokens
equal qmd's; it is harmless here.
"""

from __future__ import annotations

import contextvars
import hashlib
import re
import unicodedata
from collections.abc import Callable
from typing import Any

from pg_retrieve.client.hashing import canonical_json
from pg_retrieve.normalising import NormaliserError

CODE_VERSION = "1"
_PRODUCED: contextvars.ContextVar[set[str]] = contextvars.ContextVar("produced")

LN = r"[^\W_]"  # a letter or a number, as \p{L}\p{N} in the original
NW = r"(?<![A-Za-z0-9_])"  # the original's \b before a word (ASCII, as in JavaScript)
WE = r"(?![A-Za-z0-9_])"  # and after one

DEFAULT_UNITS = ["TeV", "GeV", "MeV", "keV", "eV", "pb", "fb", "nb", "mb", "mrad", "rad",
                 "cm", "mm", "ns", "ps"]  # fmt: skip
LATEX_ALIAS = {"varepsilon": "epsilon", "vartheta": "theta", "varphi": "phi", "ell": "l"}
TRIG = "sin|cos|tan"

PORTER_RISK = re.compile(
    r"(s|e|y|ed|ing|al|er|ic|ate|ive|ize|ous|ent|ant|ion|ism|iti|ance|ence|able|ible|ment"
    r"|ness|ful|li)$"
)


def protect(tok: str) -> str:
    return f"{tok}x" if len(tok) > 2 and PORTER_RISK.search(tok) else tok


def sym(tok: str, protected: bool = True) -> str:
    """A symbol token, protected, and recorded for `split`."""
    t = protect(tok) if protected else tok
    _PRODUCED.get().add(t)
    return t


# math spans ---------------------------------------------------------------------------

DISPLAY_LINE = re.compile(r"^[ \t]*\$\$(.+)\$\$[ \t]*$", re.M)
MATH_SPAN = re.compile(
    r"\$\$([^\n]+?)\$\$|\\\[([^\n]+?)\\\]|\\\(([^\n]+?)\\\)|(?<![\\$])\$(?!\$)([^$\n]{1,300}?)\$"
)
WRAPPERS = re.compile(
    r"\\(?:mathrm|text|textrm|textit|textbf|mathit|mathbf|mathsf|mathcal|boldsymbol"
    r"|operatorname|mbox|rm|it|bf)\s*\{([^{}]*)\}"
)
FONT_SWITCH = re.compile(r"\\(?:rm|it|bf|sf|tt|cal|mathrm|mathit)" + WE + r"\s*(?!\{)")
SCRIPT_WRAP = re.compile(r"([_^])\s*\{\s*\\(?:mathrm|text|textrm|mathit|rm|it)\s*\{([^{}]*)\}\s*\}")
BARS = re.compile(r"\\(?:bar|overline|tilde|hat|widetilde|widehat)\s*\{?\s*(\\?[A-Za-z]+)\s*\}?")
LAYOUT = re.compile(
    r"\\(?:label|tag|eqno)\s*\{[^{}]*\}|\\(?:begin|end)\s*\{[^{}]*\}(?:\{[^{}]*\})?"
    r"|\\(?:left|right|big|Big|bigg|Bigg)[lr]?|\\[,;:!> ]|\\q?quad"
    r"|\\(?:displaystyle|textstyle|nonumber|notag|limits)|&|\\\\"
)
SQRT_TEX = re.compile(r"\\sqrt\s*\{\s*s\s*\}|\\sqrt\s+s" + WE)
ATOM = re.compile(
    r"(\\[A-Za-z]+|[A-Za-z]|[0-9]+(?:\.[0-9]+)?)"
    r"((?:\s*[_^]\s*(?:\{[^{}]*\}|\\[A-Za-z]+|[A-Za-z0-9+\-*′]))*)"
)
SCRIPT = re.compile(r"([_^])\s*(\{[^{}]*\}|\\[A-Za-z]+|[A-Za-z0-9+\-*′])")
CHARGE_SUP = re.compile(r"0|p|m|pm|mp|star")
DIGITS = re.compile(r"[0-9]*")
PAIRED = re.compile(r"(e|mu|tau|w|pi|k|l)p")
TRIG_TOKEN = re.compile(r"(sin|cos|tan)2?")
LETTER = re.compile(r"[a-z]")
WORD = re.compile(r"[A-Za-z]{2,}")

_SCRIPT_CMD = {"pm": "pm", "mp": "mp", "ast": "star", "prime": ""}


def script_token(s: str) -> str:
    """A sub- or superscript: "s", "{S}", "\\pm", "{0}", "{\\rm T}" -> s, s, pm, 0, t."""
    s = re.sub(r"^\{|\}$", "", s).strip()
    s = re.sub(r"\\([A-Za-z]+)", lambda m: _SCRIPT_CMD.get(m[1], LATEX_ALIAS.get(m[1], m[1])), s)
    s = re.sub(r"[+−]", "p", s).replace("-", "m").replace("*", "star").replace("′", "")
    return re.sub(r"[^A-Za-z0-9]", "", s).lower()


def _class(chars: str) -> str:
    return "".join(re.escape(c) for c in chars)


def _alias(token: str) -> Callable[[re.Match[str]], str]:
    def f(_: re.Match[str]) -> str:
        return sym(token, protected=False)  # the lexicon names the token as it is

    return f


class Physics:
    name = "physics"

    def __init__(self, lexicon: dict[str, Any]) -> None:
        try:
            self._build(lexicon)
        except (KeyError, TypeError, AttributeError, re.error) as exc:
            raise NormaliserError(f"physics: the lexicon cannot be used: {exc}") from exc
        digest = hashlib.sha256(canonical_json(lexicon).encode()).hexdigest()[:12]
        self.version = f"physics-{CODE_VERSION}-{digest}"

    def _build(self, lex: dict[str, Any]) -> None:
        greek: dict[str, str] = dict(lex.get("greek", {}))
        self.greek = greek
        self.charges: dict[str, str] = dict(lex.get("charges", {}))
        self.pairs: dict[str, str] = dict(lex.get("pairs", {}))
        self.latex_keep = {s.lower() for s in lex.get("latex_greek", [])} | set(
            lex.get("latex_names", [])
        )
        names = sorted(set(greek.values()), key=len, reverse=True)
        greek_names = "|".join(map(re.escape, names)) or "(?!)"
        greek_chars = _class("".join(greek)) or r"\x00"
        self.greek_prefix = re.compile(f"^(?:{greek_names})")
        units = "|".join(map(re.escape, lex.get("units") or DEFAULT_UNITS))
        self.units = re.compile(rf"(?<![\\A-Za-z])({units})(?![A-Za-z])")

        keys = sorted(self.pairs, key=len, reverse=True)
        pair_keys = "|".join(map(re.escape, keys)) or "(?!)"
        self.re_pair = re.compile(rf"(?<!{LN})({pair_keys})\s?\+\s?\1\s?[−-](?!{LN}|\+)")
        self.re_pair_rev = re.compile(rf"(?<!{LN})({pair_keys})\s?[−-]\s?\1\s?\+(?!{LN})")
        self.re_pair_sup = re.compile(rf"(?<!{LN})({pair_keys})\^\{{?\+\}}?\s?\1\^\{{?[−-]\}}?")
        particles = _class(lex.get("particles", "")) or r"\x00"
        self.re_particle = re.compile(
            rf"(?<!{LN}|[/.])([{particles}])(0|°|[+−±∓∗*]|-(?!{LN}))([sdSL]?)(?!{LN}|[.,]\d)"
        )
        self.re_sqrt = re.compile(
            rf"√\s?(s′?)(?!{LN})|{NW}sqrt\s?\(\s?s\s?\)|{NW}sqrt\s(s){WE}|{NW}sqrts{WE}"
            rf"|{NW}s\*\*\(?1/2\)?"
        )
        self.re_greek = re.compile(
            rf"(?<![A-Za-z])([{greek_chars}]+)([A-Za-z0-9]{{0,4}})(?![A-Za-z0-9])"
        )
        self.re_trig_greek = re.compile(
            rf"(?<![A-Za-z])({TRIG})\s?(2?)\s?([{greek_chars}])([A-Za-z0-9]{{0,3}})(?![A-Za-z0-9])"
        )
        self.re_trig = re.compile(
            rf"{NW}({TRIG})\s?(2?)\s?({greek_names})([a-z0-9]{{0,3}}){WE}", re.I
        )
        self.re_script = re.compile(r"(?<!\w)([A-Za-z]{1,6})[_^]\{?([A-Za-z0-9+\-]{1,4})\}?(?!\w)")
        self.re_caps = re.compile(rf"(?<!{LN})(p|m|M)([TZWH]|t|b|c)(?!{LN})")
        self.aliases = self._aliases(lex.get("aliases", {}))

    @staticmethod
    def _aliases(aliases: dict[str, list[str]]) -> list[tuple[re.Pattern[str], str]]:
        """Phrases and /regexes/ for each canonical token, longest pattern first (2.3)."""
        out: list[tuple[str, re.Pattern[str], str]] = []
        for token, phrases in aliases.items():
            for p in phrases:
                if len(p) > 2 and p.startswith("/") and p.endswith("/"):
                    out.append((p, re.compile(p[1:-1], re.I), token))
                else:
                    words = r"\s+".join(map(re.escape, p.split()))
                    out.append((p, re.compile(rf"(?<!\w){words}(?!\w)", re.I), token))
        out.sort(key=lambda x: len(x[0]), reverse=True)
        return [(pattern, token) for _, pattern, token in out]

    # math ---------------------------------------------------------------------------------

    def _math(self, tex: str) -> str:
        words: list[str] = []  # words of \text{...}, units, bars: after the symbols

        def keep(token: str) -> Callable[[re.Match[str]], str]:
            def f(m: re.Match[str]) -> str:
                words.append(token or m[0].lower())
                return " "

            return f

        def wrapper(m: re.Match[str]) -> str:
            w = m[1]
            words.extend(x.lower() for x in w.split() if WORD.fullmatch(x))
            return w if len(w) == 1 else " "

        def bar(m: re.Match[str]) -> str:
            x = m[1]
            name = LATEX_ALIAS.get(x[1:], x[1:].lower()) if x.startswith("\\") else x.lower()
            words.append(sym(f"{name}bar"))
            return " "

        tex = FONT_SWITCH.sub("", tex)
        tex = SCRIPT_WRAP.sub(r"\1{\2}", tex)
        tex = WRAPPERS.sub(wrapper, tex)
        tex = self.units.sub(keep(""), tex)
        tex = BARS.sub(bar, tex)
        tex = LAYOUT.sub(" ", tex)
        tex = SQRT_TEX.sub(keep(sym("sqrts")), tex)

        out: list[str] = []
        for m in ATOM.finditer(tex):
            base, scripts = m[1], m[2] or ""
            if base.startswith("\\"):
                name = base[1:]
                lower = LATEX_ALIAS.get(name, name.lower())
                if lower not in self.latex_keep and name not in self.latex_keep:
                    continue  # \frac, \cdot, \to, ...
                base = lower
            elif base[0] in "0123456789" and not scripts:
                out.append(base)
                continue
            # charge first, then subscript: B^0_s, B_s^0 -> b0s; a numeric power after a
            # subscript is dropped (\alpha_s^2 -> alphas); \chi^2 -> chi2
            sub = sup = ""
            for s in SCRIPT.finditer(scripts):
                if s[1] == "_":
                    sub += script_token(s[2])
                else:
                    sup += script_token(s[2])
            tok = base.lower()
            if CHARGE_SUP.fullmatch(sup):
                tok += sup + sub
            elif sub and DIGITS.fullmatch(sup):
                tok += sub
            else:
                tok += sub + sup
            if LETTER.fullmatch(tok):
                continue  # a bare x, i, m: noise
            out.append(tok)
        return " ".join([*(sym(t) for t in self._join(out)), *words])

    def _join(self, toks: list[str]) -> list[str]:
        """e^+ e^- -> epem; sin2 thetaw -> sin2thetaw; tan beta -> tanbeta."""
        out: list[str] = []
        i = 0
        while i < len(toks):
            a = toks[i]
            b = toks[i + 1] if i + 1 < len(toks) else None
            pa = PAIRED.fullmatch(a)
            if pa and b == f"{pa[1]}m":
                out.append(f"{pa[1]}p{pa[1]}m")
                i += 2
                continue
            if TRIG_TOKEN.fullmatch(a) and b and self.greek_prefix.match(b):
                out.append(a + b)
                i += 2
                continue
            out.append(a)
            i += 1
        return out

    # prose --------------------------------------------------------------------------------

    def _prose(self, s: str) -> str:
        for pattern, token in self.aliases:
            s = pattern.sub(_alias(token), s)

        def pair(m: re.Match[str]) -> str:
            p = self.pairs[m[1]]
            return sym(f"{p}p{p}m")

        def particle(m: re.Match[str]) -> str:
            charge = self.charges.get(m[2])  # a sign the lexicon does not name is no charge
            return m[0] if charge is None else sym((m[1] + charge + m[3]).lower())

        def greek(m: re.Match[str]) -> str:
            g, tail = m[1], m[2]
            t = "".join(self.greek[c] for c in g) + tail.lower()
            return sym(t) if tail or len(g) > 1 else t  # a lone α stays the word alpha

        s = self.re_pair_sup.sub(lambda m: f" {pair(m)} ", s)
        s = self.re_pair.sub(pair, s)
        s = self.re_pair_rev.sub(pair, s)
        s = self.re_sqrt.sub(
            lambda m: sym("sqrtsprime" if m[1] and m[1].endswith("′") else "sqrts"), s
        )
        s = self.re_particle.sub(particle, s)
        s = self.re_trig_greek.sub(
            lambda m: sym((m[1] + m[2] + self.greek[m[3]] + m[4]).lower()), s
        )
        s = self.re_greek.sub(greek, s)
        s = self.re_trig.sub(
            lambda m: sym((m[1] + m[2] + m[3] + re.sub("x$", "", m[4])).lower()), s
        )
        s = self.re_script.sub(lambda m: sym((m[1] + script_token(m[2])).lower()), s)
        return self.re_caps.sub(lambda m: sym((m[1] + m[2]).lower()), s)

    # entry points -------------------------------------------------------------------------

    def _marked(self, text: str) -> str:
        s = unicodedata.normalize("NFKC", text).replace("µ", "μ")
        s = re.sub("[−–]", "−", s).replace("\u00ad", "")
        s = DISPLAY_LINE.sub(lambda m: f" {self._math(m[1])} ", s)
        s = MATH_SPAN.sub(
            lambda m: f" {self._math(next(g for g in m.groups() if g is not None))} ", s
        )
        return self._prose(s)

    def normalize(self, text: str) -> str:
        return self._run(text)[0]

    def split(self, text: str) -> tuple[str, list[str]]:
        """Prose, with each symbol replaced by a space, and the symbol tokens in order."""
        out, produced = self._run(text)
        symbols: list[str] = []

        def take(m: re.Match[str]) -> str:
            if m[0] in produced:
                symbols.append(m[0])
                return " "
            return m[0]

        return _WORD.sub(take, out), symbols

    def _run(self, text: str) -> tuple[str, set[str]]:
        if not text:
            return text, set()
        token = _PRODUCED.set(set())
        try:
            return self._marked(text), _PRODUCED.get()
        finally:
            _PRODUCED.reset(token)


_WORD = re.compile(LN + "+")


class PhysicsFactory:
    uses_lexicon = True

    def __call__(self, lexicon: dict[str, Any] | None) -> Physics:
        if lexicon is None:
            raise NormaliserError("normaliser 'physics' needs a lexicon")
        return Physics(lexicon)
