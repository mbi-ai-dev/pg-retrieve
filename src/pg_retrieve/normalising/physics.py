"""The `physics` normaliser, which began as a port of `searchnorm.mjs` (docs/spec.md 2.3).

All spellings of a physics symbol meet on one canonical token:

    αs, α_s, alpha_s, $\\alpha_{S}$  -> alphasx     Z0, Z⁰, Z°, $Z^0$     -> z0
    e+e−, e+e-, $e^+e^-$            -> epem        W±, $W^{\\pm}$         -> wpm
    √s, \\sqrt{s}, sqrt(s), sqrt s   -> sqrtsx      pT, p_T, $p_{\\rm T}$  -> pt
    CaWO4, $\\mathrm{CaWO_4}$        -> cawo4       HH, $HH$             -> hh

Math spans become the tokens of their symbols; plain words stay as they are; newlines
outside math are kept. The code does what needs a parser; the vocabulary is the lexicon.
Code version 1 gave the original's output character for character; version 2 loses nothing
that a formula names, and lets more spellings meet (2.8). Each call records the symbol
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

CODE_VERSION = "2"
_PRODUCED: contextvars.ContextVar[set[str]] = contextvars.ContextVar("produced")

LN = r"[^\W_]"  # a letter or a number, as \p{L}\p{N} in the original
NW = r"(?<![A-Za-z0-9_])"  # the original's \b before a word (ASCII, as in JavaScript)
WE = r"(?![A-Za-z0-9_])"  # and after one

DEFAULT_UNITS = ["TeV", "GeV", "MeV", "keV", "eV", "pb", "fb", "nb", "mb", "mrad", "rad",
                 "cm", "mm", "ns", "ps"]  # fmt: skip
LATEX_ALIAS = {"varepsilon": "epsilon", "vartheta": "theta", "varphi": "phi", "varrho": "rho",
               "varsigma": "sigma", "ell": "l"}  # fmt: skip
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
_NESTED = r"(?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*"  # braces up to two deep
WRAPPERS = re.compile(
    r"\\(?:mathrm|text|textrm|textit|textbf|textsf|textnormal|mathit|mathbf|mathsf|mathcal"
    r"|mathbb|mathscr|mathop|boldsymbol|bm|ensuremath|operatorname|mbox|rm|it|bf)"
    rf"\s*\{{({_NESTED})\}}"
)
FONT_SWITCH = re.compile(
    r"(\\[A-Za-z]+)?\\(?:rm|it|bf|sf|tt|cal|mathrm|mathit)" + WE + r"(?!\s*\{)\s*"
)
SCRIPT_FONT = re.compile(r"([_^])\s*\\(?:mathrm|text|textrm|mathit|rm|it)\s*\{([^{}]*)\}")
SCRIPT_WRAP = re.compile(r"([_^])\s*\{\s*\\(?:mathrm|text|textrm|mathit|rm|it)\s*\{([^{}]*)\}\s*\}")
UP, DOWN = "\ue000", "\ue001"  # around an upright name inside a formula, such as CaWO4
KEEP, KEPT = "\ue002", "\ue003"  # around a token that is final
_BARRED = rf"{UP}?(\\?[A-Za-z]+){DOWN}?"
_SCRIPTS = r"((?:\s*[_^]\s*(?:\{[^{}]*\}|\\[A-Za-z]+|[A-Za-z0-9+−\-*′]))*)"
BARS = re.compile(
    r"\\(?:bar|overline|tilde|hat|widetilde|widehat)\s*"
    rf"(?:\{{\s*{_BARRED}\s*\}}|{_BARRED}){_SCRIPTS}"
)
LETTER_GROUP = re.compile(r"\{\s*\{\s*([A-Za-z])\s*\}")  # {{s}_{NN}}
SPACED = re.compile(r"(?<![A-Za-z\\])([A-Za-z])[ ]+(?=[A-Za-z](?![A-Za-z]))")  # $V H$ is VH
DOUBLE_BRACES = re.compile(r"\{\s*\{([^{}]*)\}\s*\}")
FRACTION = re.compile(r"\\[dt]?frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}")
# an element or compound, its numbers as subscripts: CaWO_4, Al_{2}O_{3}, CO2
COMPOUND = re.compile(r"(?:[A-Z][a-z]?(?:_?\{?[0-9]+\}?)?){2,}|[A-Z][a-z]?_\{?[0-9]+\}?")
# a mass number before an element: ^{210}Pb
ISOTOPE = re.compile(
    rf"\^\s*(?:\{{\s*([0-9]{{1,3}})\s*\}}|([0-9]))\s*(?:{UP}([A-Z][a-z]?){DOWN}|([A-Z])(?![A-Za-z]))"
)
# the same where only the number is a formula: CaWO$_4$, $^{210}$Pb. After the number of an
# affiliation comes an initial with its full stop.
TEXT_SUBSCRIPT = re.compile(
    r"(?<![A-Za-z0-9])((?:[A-Z][a-z]?[0-9]*)+)\$\s*_\s*\{?\s*([0-9]{1,2})\s*\}?\s*\$"
)
TEXT_ISOTOPE = re.compile(
    r"(?<![A-Za-z0-9.,;)])\$\s*(?:\{\s*\})?\^\s*\{?\s*([0-9]{2,3})\s*\}?\s*\$"
    r"([A-Z][a-z]|[A-Z](?!\.))(?![A-Za-z])"
)
LAYOUT = re.compile(
    r"\\(?:label|tag|eqno)\s*\{[^{}]*\}|\\(?:begin|end)\s*\{[^{}]*\}(?:\{[^{}]*\})?"
    r"|\\(?:left|right|big|Big|bigg|Bigg)[lr]?|\\[,;:> ]|\\q?quad"
    r"|\\(?:displaystyle|textstyle|nonumber|notag|limits)|&|\\\\"
)
_PRIME = r"(?:['′]|\^\s*\{?\s*\\prime\s*\}?)"
SQRT_TEX = re.compile(
    rf"\\sqrt\s*\{{\s*s\s*(?:({_PRIME})|_\s*\{{?\s*{UP}?([A-Za-z]+){DOWN}?\s*\}}?)?\s*\}}"
    rf"|\\sqrt\s+s{WE}"
)
ATOM = re.compile(
    rf"(\\[A-Za-z]+|{UP}[A-Za-z0-9]+{DOWN}|{KEEP}[^{KEPT}]+{KEPT}|[A-Za-z]|[0-9]+(?:\.[0-9]+)?)"
    + _SCRIPTS
)
SCRIPT = re.compile(
    r"(?<![A-Za-z0-9])((?:[A-Z][a-z]?[0-9]*)+)\$\s*_\s*\{?\s*([0-9]{1,2})\s*\}?\s*\$"
)
TEXT_ISOTOPE = re.compile(
    r"(?<![A-Za-z0-9.,;)])\$\s*(?:\{\s*\})?\^\s*\{?\s*([0-9]{2,3})\s*\}?\s*\$"
    r"([A-Z][a-z]|[A-Z](?!\.))(?![A-Za-z])"
)
LAYOUT = re.compile(
    r"\\(?:label|tag|eqno)\s*\{[^{}]*\}|\\(?:begin|end)\s*\{[^{}]*\}(?:\{[^{}]*\})?"
    r"|\\(?:left|right|big|Big|bigg|Bigg)[lr]?|\\[,;:> ]|\\q?quad"
    r"|\\(?:displaystyle|textstyle|nonumber|notag|limits)|&|\\\\"
)
_PRIME = r"(?:['′]|\^\s*\{?\s*\\prime\s*\}?)"
SQRT_TEX = re.compile(
    rf"\\sqrt\s*\{{\s*s\s*(?:({_PRIME})|_\s*\{{?\s*{UP}?([A-Za-z]+){DOWN}?\s*\}}?)?\s*\}}"
    rf"|\\sqrt\s+s{WE}"
)
ATOM = re.compile(
    rf"(\\[A-Za-z]+|{UP}[A-Za-z0-9]+{DOWN}|{KEEP}[^{KEPT}]+{KEPT}|[A-Za-z]|[0-9]+(?:\.[0-9]+)?)"
    r"((?:\s*[_^]\s*(?:\{[^{}]*\}|\\[A-Za-z]+|[A-Za-z0-9+−\-*′]))*)"
)
SCRIPT = re.compile(r"([_^])\s*(\{[^{}]*\}|\\[A-Za-z]+|[A-Za-z0-9+−\-*′])")
CHARGE_SUP = re.compile(r"0|p|m|pm|mp|star")
DIGITS = re.compile(r"[0-9]*")
CHARGE = re.compile(r"(star)?(p|m|pm|mp)")
PAIRED = re.compile(r"(e|mu|tau|w|pi|k|l)([pm])")
TRIG_TOKEN = re.compile(r"(sin|cos|tan)2?")
LETTER = re.compile(r"[a-z]")
NAME = re.compile(r"[A-Za-z][A-Za-z0-9]+")
SENTENCE = re.compile(r"[A-Za-z]+(?:\s+[A-Za-z]+)+")
WORD = re.compile(r"[A-Za-z]{2,}")

_SCRIPT_CMD = {"pm": "pm", "mp": "mp", "ast": "star", "prime": ""}


def script_token(s: str) -> str:
    """A sub- or superscript: "s", "{S}", "\\pm", "{0}", "{\\rm T}" -> s, s, pm, 0, t."""
    s = re.sub(r"^\{|\}$", "", s).strip()
    s = re.sub(r"\\([A-Za-z]+)", lambda m: _SCRIPT_CMD.get(m[1], LATEX_ALIAS.get(m[1], m[1])), s)
    s = re.sub(r"[−-]", "m", s.replace("+", "p")).replace("*", "star").replace("′", "")
    return re.sub(r"[^A-Za-z0-9]", "", s).lower()


def compose(base: str, scripts: str) -> str:
    """One token of a symbol and its scripts: B^0_s, B_s^0 -> b0s; \\chi^2 -> chi2.

    The charge comes first, then the subscript. A numeric power after a subscript is dropped
    (\\alpha_s^2 -> alphas), and so is a sign beside a subscript or a star, which text
    mostly leaves out (\\Lambda_c^+ -> lambdac, D^{*+} -> dstar)."""
    sub = sup = ""
    for s in SCRIPT.finditer(scripts):
        if s[1] == "_":
            sub += script_token(s[2])
        else:
            sup += script_token(s[2])
    charge = CHARGE.fullmatch(sup)
    if charge and (sub or charge[1]):
        sup = charge[1] or ""
    tok = base.lower()
    if CHARGE_SUP.fullmatch(sup):
        return tok + sup + sub
    if sub and DIGITS.fullmatch(sup):
        return tok + sub
    return tok + sub + sup


def flatten(tex: str) -> str:
    """A formula with only the braces of its scripts, so that a symbol is next to them.

    `{p}_{T}` -> `p_{T}`, `{H}{H}` -> `HH`. The argument of a command ends with a space."""
    out: list[str] = []
    stack: list[str] = []  # of each open brace: script, argument or group
    last = ""  # what came before: "command", "argument" or ""
    for m in re.finditer(r"\\[A-Za-z]+|.", tex, re.S):
        t = m[0]
        if t == "{":
            before = "".join(out[-3:]).rstrip()[-1:]
            inside = "script" in stack
            kind = "group" if inside else "script" if before in ("_", "^") and before else last
            stack.append(kind or "group")
            out.append("{" if kind == "script" else " " if kind == "command" else "")
            last = ""
        elif t == "}":
            kind = stack.pop() if stack else "group"
            out.append("}" if kind == "script" else " " if kind == "command" else "")
            last = "command" if kind == "command" else ""
        else:
            out.append(t)
            if not t.isspace():
                last = "command" if len(t) > 1 else ""
    return "".join(out) + "}" * stack.count("script")


def _class(chars: str) -> str:
    return "".join(re.escape(c) for c in chars)


def _alias(token: str) -> Callable[[re.Match[str]], str]:
    def f(_: re.Match[str]) -> str:
        # the lexicon names the token as it is; J/ψK is two symbols
        return f" {sym(token, protected=False)} "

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
        self.greek_names = set(names)
        greek_chars = _class("".join(greek)) or r"\x00"
        self.re_greek_char = re.compile(f"[{greek_chars}]")
        self.greek_prefix = re.compile(f"^(?:{greek_names})")
        units = "|".join(map(re.escape, lex.get("units") or DEFAULT_UNITS))
        # a unit with its power, GeV^2 or fb^{-1}; an escaped or longer name is none
        self.tex_units = re.compile(
            rf"{UP}?(?<![\\A-Za-z])({units})(?![A-Za-z0-9]){DOWN}?"
            r"(?:\s*\^\s*(?:\{\s*[−-]?\s*[0-9]\s*\}|[0-9]))?"
        )

        keys = sorted(self.pairs, key=len, reverse=True)
        pair_keys = "|".join(map(re.escape, keys)) or "(?!)"
        self.re_pair = re.compile(rf"(?<!{LN})({pair_keys})\s?\+\s?\1\s?[−-](?!{LN}|\+)")
        self.re_pair_rev = re.compile(rf"(?<!{LN})({pair_keys})\s?[−-]\s?\1\s?\+(?!{LN})")
        self.re_pair_sup = re.compile(rf"(?<!{LN})({pair_keys})\^\{{?\+\}}?\s?\1\^\{{?[−-]\}}?")
        # also where TeX is written without dollar signs: \\sqrt{s}
        particles = _class(lex.get("particles", "")) or r"\x00"
        self.re_particle = re.compile(
            rf"(?<!{LN}|[/.])([{particles}])(0|°|[+−±∓∗*]|-(?!{LN}))([sdSL]?)(?!{LN}|[.,]\d)"
        )
        self.re_sqrt = re.compile(
            rf"√\s?s_?\{{?(NN){WE}\}}?|√\s?(s[′']?)(?!{LN})|\\sqrt\{{s\}}|{NW}sqrt\s?\(\s?s\s?\)|{NW}sqrt\s(s){WE}|{NW}sqrts{WE}"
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
        # one script, or one of each kind: a name with two underscores is none
        one = r"(?:\{[A-Za-z0-9+−*-]{1,4}\}|[A-Za-z0-9]{1,4}|[+−*-]{1,2})"
        self.re_script = re.compile(
            rf"(?<!\w)([A-Za-z]{{1,7}})(_{one}(?:\^{one})?|\^{one}(?:_{one})?)(?!\w)"
        )
        # K0s, D*+ and Λc+ with the sign that LaTeX writes as a script
        self.re_star_sign = re.compile(rf"(?<!{LN}|[/.])([{particles}])([*∗])(0|[+−±]?)(?!{LN})")
        self.re_bar = re.compile(rf"(?<!{LN})([A-Za-z{greek_chars}])[\u0304\u0305]")
        self.re_caps = re.compile(rf"(?<!{LN})(p|m|M)([TZWH]|t|b|c)(?!{LN})")
        aliases: dict[str, list[str]] = lex.get("aliases", {})
        self.aliases = self._aliases(aliases)
        self.tex_aliases = self._tex_aliases(aliases)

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
                    # a Latin letter after a Greek one starts the next symbol: J/ψK
                    end = r"(?!\w)" if p[-1:].isascii() else r"(?![^\WA-Za-z])"
                    out.append((p, re.compile(rf"(?<!\w){words}{end}", re.I), token))
        out.sort(key=lambda x: len(x[0]), reverse=True)
        return [(pattern, token) for _, pattern, token in out]

    @staticmethod
    def _tex_aliases(aliases: dict[str, list[str]]) -> list[tuple[re.Pattern[str], str]]:
        """The phrases as they are looked for inside a formula, where spaces mean nothing."""
        out: list[tuple[str, str]] = [
            (p, token)
            for token, phrases in aliases.items()
            for p in phrases
            if not (len(p) > 2 and p.startswith("/") and p.endswith("/"))
        ]
        out.sort(key=lambda x: len(x[0]), reverse=True)
        return [
            (
                re.compile(
                    rf"(?<![A-Za-z0-9\\{KEEP}])"
                    + r"\s*".join(map(re.escape, re.findall(r"\\[A-Za-z]+|\S", p)))
                    + r"(?![A-Za-z])",
                    re.I,
                ),
                token,
            )
            for p, token in out
        ]

    # math ---------------------------------------------------------------------------------

    def _math(self, tex: str) -> str:
        words: list[str] = []  # words of \text{...}, units, bars: after the symbols

        def unit(m: re.Match[str]) -> str:
            words.append(m[1].lower())
            return " "

        def wrapper(m: re.Match[str]) -> str:
            w = m[1].strip()
            if NAME.fullmatch(w):
                return f"{UP}{w}{DOWN}"
            if COMPOUND.fullmatch(w):
                return UP + re.sub(r"[_{}]", "", w) + DOWN
            if SENTENCE.fullmatch(w):
                words.extend(x.lower() for x in w.split() if WORD.fullmatch(x))
                return " "
            return f"{{{w}}}"

        def bar(m: re.Match[str]) -> str:
            x = m[1] or m[2]
            name = LATEX_ALIAS.get(x[1:], x[1:].lower()) if x.startswith("\\") else x.lower()
            words.append(sym(f"{name}bar"))
            return f" {x}{m[3]} " if m[3] else " "  # \bar{B}_s^0 is a B_s^0 too

        def root(m: re.Match[str]) -> str:
            words.append(sym("sqrts" + ("prime" if m[1] else (m[2] or "").lower())))
            return " "

        def isotope(m: re.Match[str]) -> str:
            if re.search(rf"[A-Za-z0-9)\]|}}{DOWN}{KEPT}]\s*$", m.string[: m.start()]):
                return m[0]  # the power of what stands before
            return f" {UP}{m[1] or m[2]}{m[3] or m[4]}{DOWN}"

        tex = self.re_greek_char.sub(lambda m: f"\\{self.greek[m[0]]} ", tex)
        tex = FONT_SWITCH.sub(lambda m: f"{m[1]} " if m[1] else "", tex)
        tex = SPACED.sub(r"\1", tex)
        if COMPOUND.fullmatch(tex.strip()) and re.search("[a-z]", tex):  # $Al_{2}O_{3}$
            tex = f"{UP}{re.sub(r'[_{}]', '', tex.strip())}{DOWN}"
        for _ in range(6):  # from the inside out
            before = tex
            tex = SCRIPT_FONT.sub(r"\1{\2}", SCRIPT_WRAP.sub(r"\1{\2}", tex))
            tex = WRAPPERS.sub(wrapper, LETTER_GROUP.sub(r"{\1", DOUBLE_BRACES.sub(r"{\1}", tex)))
            if tex == before:
                break
        tex = self.tex_units.sub(unit, tex)
        tex = BARS.sub(bar, tex)
        tex = LAYOUT.sub(" ", tex.replace("\\!", ""))
        tex = SQRT_TEX.sub(root, tex)
        tex = flatten(FRACTION.sub(r" \1 / \2 ", tex))
        for pattern, token in self.tex_aliases:
            tex = pattern.sub(f" {KEEP}{token}{KEPT} ", tex)
        tex = ISOTOPE.sub(isotope, tex)
        return self._atoms(tex, words)

    def _atoms(self, tex: str, words: list[str]) -> str:
        """The tokens of a formula without fonts and layout: its symbols, then its words.

        Letters that stand together without scripts are read as a name, as in text: HH, CP,
        1S. A letter alone is noise, unless it is all there is (the $b$ quark)."""
        out: list[str] = []
        final: set[str] = set()
        letters = 0
        run, end, doubled = "", -1, ""  # letters so far and where they end; the last Greek name

        def flush() -> None:
            nonlocal run
            if run.isdigit():
                out.append(run)
            elif len(run) > 1:
                words.append(run.lower())
            run = ""

        for m in ATOM.finditer(tex):
            base, scripts = m[1], m[2]
            gap = tex[end : m.start()] if end >= 0 else "?"
            greek_before, doubled = doubled, ""
            if base.startswith("\\"):
                name = base[1:]
                lower = LATEX_ALIAS.get(name, name.lower())
                if lower not in self.latex_keep and name not in self.latex_keep:
                    flush()
                    end = -1
                    continue  # \cdot, \to, ...
                if lower in self.greek_names and not scripts:
                    flush()
                    end, doubled = m.end(), lower
                    if greek_before == lower and not gap.strip():
                        out[-1] += lower  # \gamma\gamma, as γγ in text
                    else:
                        out.append(lower)
                    continue
                base = lower
            single = len(base) == 1 and base.isalpha()
            if not scripts and (single or base.isdigit()):
                letters += single
                if gap and not (base == "l" and not gap.strip()):
                    flush()
                run += base
                end = m.end()
                continue
            flush()
            end = m.end()
            if base.startswith(KEEP):
                out.append(base[1:-1])
                final.add(base[1:-1])
                continue
            if base.startswith(UP):
                base = base[1:-1].lower()
                power = all(x[1] == "^" and x[2].strip("{} ").isdigit()
                            for x in SCRIPT.finditer(scripts))  # fmt: skip
                if power:
                    words.append(base)
                    continue
            tok = compose(base, scripts)
            if LETTER.fullmatch(tok):
                continue
            out.append(tok)
        flush()
        if not out and not words and letters == 1:
            return tex.strip().lower()  # all there is
        return " ".join([*(sym(t, t not in final) for t in self._join(out)), *words])

    def _join(self, toks: list[str]) -> list[str]:
        """e^+ e^-, e^- e^+ -> epem; sin2 thetaw -> sin2thetaw; tan beta -> tanbeta."""
        out: list[str] = []
        i = 0
        while i < len(toks):
            a = toks[i]
            b = toks[i + 1] if i + 1 < len(toks) else None
            pa = PAIRED.fullmatch(a)
            if pa and b == pa[1] + ("m" if pa[2] == "p" else "p"):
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

        def star(m: re.Match[str]) -> str:
            return sym(f"{m[1]}star{'0' if m[3] == '0' else ''}".lower())

        def script(m: re.Match[str]) -> str:
            braced = re.sub(r"([_^])([^{}_^]+)", r"\1{\2}", m[2])
            return sym(compose(m[1], braced))

        def over(m: re.Match[str]) -> str:
            return f" {sym(self.greek.get(m[1], m[1].lower()) + 'bar')} "

        def greek(m: re.Match[str]) -> str:
            g, tail = m[1], m[2]
            t = "".join(self.greek[c] for c in g) + tail.lower()
            return sym(t) if tail or len(g) > 1 else t  # a lone α stays the word alpha

        s = self.re_pair_sup.sub(lambda m: f" {pair(m)} ", s)
        s = self.re_pair.sub(pair, s)
        s = self.re_pair_rev.sub(pair, s)
        s = self.re_sqrt.sub(
            lambda m: sym(
                "sqrtsnn" if m[1] else "sqrtsprime" if m[2] and len(m[2]) > 1 else "sqrts"
            ),
            s,
        )
        s = self.re_bar.sub(over, s)
        s = self.re_star_sign.sub(star, s)
        s = self.re_particle.sub(particle, s)
        s = self.re_trig_greek.sub(
            lambda m: sym((m[1] + m[2] + self.greek[m[3]] + m[4]).lower()), s
        )
        s = self.re_greek.sub(greek, s)
        s = self.re_trig.sub(
            lambda m: sym((m[1] + m[2] + m[3] + re.sub("x$", "", m[4])).lower()), s
        )
        s = self.re_script.sub(script, s)
        return self.re_caps.sub(lambda m: sym((m[1] + m[2]).lower()), s)

    # entry points -------------------------------------------------------------------------

    def _marked(self, text: str) -> str:
        s = unicodedata.normalize("NFKC", text).replace("µ", "μ")
        s = re.sub(f"[\u00ad{UP}{DOWN}{KEEP}{KEPT}]", "", re.sub("[−–]", "−", s))
        while (t := TEXT_SUBSCRIPT.sub(r"\1\2", s)) != s:
            s = t
        s = TEXT_ISOTOPE.sub(r"\1\2", s)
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
