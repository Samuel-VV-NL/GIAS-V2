# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""Deterministic cleaner for Mistral OCR markdown (#126).

LaTeX math -> plain Unicode, emphasis markers removed, affiliation/ORCID markers dropped.
Never changes a number: check_numbers() proves it per document.
"""
import re
from collections import Counter

_SYMBOLS = {
    r"\pm": "±", r"\mp": "∓", r"\times": "×", r"\cdot": "·", r"\circ": "°", r"\degree": "°",
    r"\mu": "µ", r"\leq": "≤", r"\le": "≤", r"\geq": "≥", r"\ge": "≥", r"\approx": "≈", r"\sim": "~",
    r"\neq": "≠", r"\%": "%", r"\&": "&", r"\$": "$", r"\#": "#", r"\_": "_", r"\dagger": "†", r"\ddagger": "‡",
    r"\alpha": "α", r"\beta": "β", r"\gamma": "γ", r"\delta": "δ", r"\Delta": "Δ", r"\epsilon": "ε",
    r"\lambda": "λ", r"\sigma": "σ", r"\Sigma": "Σ", r"\chi": "χ", r"\rho": "ρ", r"\tau": "τ", r"\theta": "θ",
    r"\pi": "π", r"\omega": "ω", r"\eta": "η", r"\phi": "φ", r"\psi": "ψ", r"\kappa": "κ", r"\nu": "ν",
    r"\rightarrow": "→", r"\to": "→", r"\leftarrow": "←", r"\infty": "∞", r"\ldots": "…", r"\dots": "…",
    r"\prime": "′", r"\star": "*", r"\ast": "*", r"\langle": "⟨", r"\rangle": "⟩", r"\times10": "×10",
}
_SUP_CHARS, _SUP_TO = "0123456789+-=()", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾"
_SUB_CHARS, _SUB_TO = "0123456789+-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎"
_SUP, _SUB = str.maketrans(_SUP_CHARS, _SUP_TO), str.maketrans(_SUB_CHARS, _SUB_TO)
_BACK = str.maketrans(_SUP_TO + _SUB_TO, _SUP_CHARS + _SUB_CHARS)
_WRAPPERS = re.compile(r"\\(?:mathrm|text|textrm|mathit|mathbf|textit|textbf|operatorname|mathsf|boldsymbol|mathcal)\s*\{([^{}]*)\}")
_SPACES = re.compile(r"\\[,;:! ]|~|\\quad|\\qquad")
_INLINE = re.compile(r"\\\((.+?)\\\)|\$(?!\$)([^$\n]{1,200}?)\$", re.S)
_EMPH = re.compile(r"(?<![\w*\\])(\*\*|\*|__|_)(?=\S)([^*_\n]+?)(?<=\S)\1(?![\w*])")


def _script(body: str, table, chars: str) -> str:
    """^{..}/_{..} -> Unicode super/subscript when every char has one, else the plain text."""
    return body.translate(table) if body and all(c in chars for c in body) else body


def _math(expr: str, dropped: list) -> str:
    s = expr.strip()
    # Affiliation / ORCID / footnote markers: a bare superscript holding letters, daggers, stars or commas.
    bare = re.fullmatch(r"\^\{?([^{}]*)\}?", s)
    if bare and re.search(r"[A-Za-z†‡*,]|\\dagger|\\ast|\\star", bare.group(1)):
        dropped.append(s)
        return ""
    for _ in range(3):
        s = _WRAPPERS.sub(r"\1", s)
    s = _SPACES.sub(" ", s)
    for k in sorted(_SYMBOLS, key=len, reverse=True):
        s = re.sub(re.escape(k) + r"(?![A-Za-z])", lambda m, v=_SYMBOLS[k]: v, s)
    s = re.sub(r"\^\{?\s*°\s*\}?", "°", s)
    s = re.sub(r"\^\{([^{}]*)\}|\^(\S)", lambda m: _script((m.group(1) or m.group(2)).strip(), _SUP, _SUP_CHARS), s)
    s = re.sub(r"_\{([^{}]*)\}|_(\S)", lambda m: _script((m.group(1) or m.group(2)).strip(), _SUB, _SUB_CHARS), s)
    s = re.sub(r"\\frac\{([^{}]*)\}\{([^{}]*)\}", r"\1/\2", s)
    s = re.sub(r"\\left|\\right|\\big|\\Big", "", s)
    s = s.replace("{", "").replace("}", "")
    s = re.sub(r"\\([A-Za-z]+)", r"\1", s)  # unknown command: keep its name as text
    s = re.sub(r"\s*([±×≤≥≈→])\s*", r" \1 ", s)
    s = re.sub(r"(\d)\s*°\s*C\b", r"\1 °C", s)
    s = re.sub(r"(\d) +%", r"\1%", s)
    return re.sub(r"\s+", " ", s).strip()


def clean(md: str, dropped: list | None = None) -> str:
    dropped = [] if dropped is None else dropped
    out = _INLINE.sub(lambda m: _math(m.group(1) if m.group(1) is not None else m.group(2), dropped), md)
    out = _EMPH.sub(r"\2", out)
    out = re.sub(r"\\([%&#$_*\[\]])", r"\1", out)  # markdown/LaTeX escapes in running text
    out = re.sub(r"[ \t]+([,.;:)])", r"\1", out)    # space left before punctuation by a dropped marker
    out = re.sub(r"\([ \t]+(?=[±×≤≥≈~])", "(", out)   # "( ± 1)" -> "(± 1)": math that opened a bracket
    out = re.sub(r"(\w)-\n(?=[a-z])", r"\1-", out)    # word split across a line break
    return re.sub(r"[ \t]{2,}", " ", out)


def numbers(text: str) -> Counter:
    # A super/subscript run is its own number: 10³ is "10" and "3", as in 10^{3}.
    text = re.sub(f"[{_SUP_TO}{_SUB_TO}]+", lambda m: " " + m.group().translate(_BACK) + " ", text)
    return Counter(re.findall(r"\d+(?:[.,]\d+)?", text))


def check_numbers(before: str) -> dict:
    """Clean `before` and prove no number changed: numbers lost must all come from dropped
    markers, and no number may appear that wasn't there."""
    dropped: list = []
    after = clean(before, dropped)
    lost = numbers(before) - numbers(after)
    added = numbers(after) - numbers(before)
    from_markers = numbers(" ".join(dropped))
    return {"after": after, "dropped": len(dropped), "added": added,
            "unexplained_lost": lost - from_markers, "ok": not added and not (lost - from_markers)}
