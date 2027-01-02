"""The `physics` normaliser: parity with the original, cases, split, lexicon (docs/spec.md 2)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from pg_retrieve import normalising
from pg_retrieve.normalising import NormaliserError, cases
from pg_retrieve.normalising.physics import Physics

LEXICON = normalising.shipped("physics-lexicon")
CASES = normalising.shipped("physics-cases")
PARITY = json.loads((Path(__file__).parent / "fixtures" / "physics-parity.json").read_text())


@pytest.fixture(scope="module")
def norm() -> Physics:
    return Physics(LEXICON)


# where code version 2 says more than the original, on purpose (2.8)
BEYOND = {
    "$\\bar{B}^0$": "b0 bbar",
    "$$\\sigma_{hA}=1$h$or$\\tau$$\n\nthe calorimeter text\n\n$$\\Gamma_Z=2$$": (
        "sigmaha 1 tau or the calorimeter text gammaz 2"
    ),
    "$$\\Gamma_{b\\bar b}/\\Gamma_{had} = R_b$$": "gammab gammahad rb bbar",
}


@pytest.mark.parametrize(("text", "expected"), PARITY)
def test_parity_with_searchnorm_mjs(norm: Physics, text: str, expected: str) -> None:
    """Outputs of the original `normalizeDocument`, generated with Node (fixture)."""
    if text in BEYOND:
        assert sorted(norm.normalize(text).split()) == sorted(BEYOND[text].split())
    else:
        assert norm.normalize(text) == expected


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("$\\mathrm{CaWO_4}$", "cawo4"),  # an upright name with scripts
        ("$ggHH$", "gghh"),
        ("$W\\text{+jets}$", "jets"),
        ("$\\langle\\rm SNR\\rangle$", "snr"),
        ("$\\mathrm{NaI(Tl)}$", "nai"),
        ("$\\tilde{\\chi}^0_1$", "chi01"),
        ("$α_s$", "alphasx"),  # a Greek letter inside a formula
    ],
)
def test_formulas_lose_no_name(norm: Physics, text: str, found: str) -> None:
    assert found in norm.normalize(text).split()


def test_what_is_no_isotope(norm: Physics) -> None:
    assert "12b" not in norm.normalize("$^{12}$B. Author").lower().split()
    assert "2h" not in norm.normalize("$m^{2}H$").split()


@pytest.mark.parametrize(
    "text",
    ["{" * 3000, r"\mathrm{a_{" * 600, r"\bar{" * 1000, "^{" * 2000, "a " * 3000, "Al2O3" * 1000],
    ids=["braces", "fonts", "bars", "scripts", "letters", "compounds"],
)
def test_odd_formulas_take_no_time(norm: Physics, text: str) -> None:
    start = time.perf_counter()
    norm.normalize(f"$${text}$$")
    assert time.perf_counter() - start < 2


def test_no_marks_are_left(norm: Physics) -> None:
    marks = "\ue000\ue001\ue002\ue003"
    out = norm.normalize(f"${marks}x \\mathrm{{CaWO_4}} J/\\psi$ {marks}")
    assert not set(out) & set(marks)


def test_aliases_in_formulas() -> None:
    norm = Physics({**LEXICON, "aliases": {"jpsi": ["J/\\psi"], "rk": ["R(K)"]}})
    for text in ("$J/\\psi$", "$\\mathrm{J}/\\psi\\,K^+$", "$B\\to J / \\psi K$", "J/\\psi"):
        assert "jpsi" in norm.split(text)[1], text
    assert norm.split("$R ( K )$")[1] == ["rk"]
    assert "jpsi" not in norm.split("$XJ/\\psi$")[1]  # not inside another name


def test_the_shipped_cases_pass(norm: Physics) -> None:
    assert cases.python_failures(norm, CASES) == []


def test_version_follows_the_lexicon() -> None:
    a, b = Physics(LEXICON), Physics({**LEXICON, "units": ["GeV"]})
    assert a.version.startswith("physics-2-")
    assert len(a.version) == len("physics-2-") + 12
    assert a.version != b.version
    assert Physics(json.loads(json.dumps(LEXICON))).version == a.version


def test_split(norm: Physics) -> None:
    prose, symbols = norm.split("the Z° peak at √s = 91.2 GeV with $\\alpha_s$")
    assert symbols == ["z0", "sqrtsx", "alphasx"]
    assert prose.split() == ["the", "peak", "at", "=", "91.2", "GeV", "with"]
    # a lone Greek letter stays a word, not a symbol
    assert norm.split("α decay") == ("alpha decay", [])
    text = "a line with αs\nand $Z^0$ here\n\nlast √s line"
    assert norm.split(text)[0].count("\n") == text.count("\n")


def test_aliases() -> None:
    lex: dict[str, Any] = {
        **LEXICON,
        "aliases": {
            "alphasx": ["strong coupling constant", "strong coupling"],
            "sqrtsx": ["/centre[- ]of[- ]mass energy/"],
        },
    }
    norm = Physics(lex)
    prose, symbols = norm.split("The Strong  Coupling Constant at the centre-of-mass energy")
    assert symbols == ["alphasx", "sqrtsx"]
    assert prose.split() == ["The", "at", "the"]
    assert norm.split("strong coupling")[1] == ["alphasx"]
    assert norm.split("strongcoupling")[1] == []  # word boundaries


def test_unusable_lexicons() -> None:
    with pytest.raises(NormaliserError):
        Physics({"aliases": {"x": ["/(/"]}})
    with pytest.raises(NormaliserError):
        normalising.build("physics", None)
    with pytest.raises(NormaliserError):
        normalising.build("none", LEXICON)


def test_cases_shape() -> None:
    assert cases.shape_problems({"same": [["a"]], "has": [["t", ["x"]]], "keep": ["k"]}) == []
    assert cases.shape_problems({"same": "x", "extra": 1}) == [
        "unknown section 'extra'",
        "same: must be a list of lists of strings",
    ]
