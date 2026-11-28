"""Distinctive terms of a ledger fact.

The match is deterministic: ``casefold``, a fixed stopword list, and
sorted output. It does not use the locale, the clock, or a model.
Limits are written in ``docs/verify-ci.md``.
"""

from __future__ import annotations

import re

_STOP = frozenset(
    "about after again also always been before both because during "
    "each else from have here into just more must never only once onto "
    "other over same should some such than that their them then there "
    "these they this those under until using very were what when where "
    "which while will with within without your".split())
_TOKEN = re.compile(r"[a-z0-9]+")
_BT = re.compile(r"`([^`\n]+)`")
_IDENT = re.compile(r"[a-z0-9][a-z0-9_./+-]{2,199}")
_MIN = 4


def terms_of(text: str) -> frozenset[str]:
    """Content tokens and backtick identifiers from ``text``."""
    spans = [item.strip().casefold() for item in _BT.findall(text or "")]
    prose = _BT.sub(" ", text or "").casefold()
    found = set(_prose_tokens(prose))
    for span in spans:
        found.update(_span_terms(span))
    return frozenset(found)


def distinctive_terms(fact: str, cover: str) -> tuple[str, ...]:
    """Fact terms that do not also occur in ``cover``, sorted."""
    return tuple(sorted(terms_of(fact) - terms_of(cover)))


def term_in(term: str, surface: str) -> bool:
    """True when ``term`` occurs in ``surface`` as its own token.

    A plain token matches a ``[a-z0-9]+`` piece. ``sqlite_cache``
    therefore contains ``sqlite``. ``sqlitemode`` does not. A term
    with ``_``, ``.``, or ``/`` matches only as that whole string.
    """
    if not term or not surface:
        return False
    folded = surface.casefold()
    if _TOKEN.fullmatch(term):
        return term in _TOKEN.findall(folded)
    return re.search(
        rf"(?<![a-z0-9_]){re.escape(term)}(?![a-z0-9_])", folded,
    ) is not None


def _prose_tokens(prose: str) -> list[str]:
    out: list[str] = []
    for tok in _TOKEN.findall(prose):
        if len(tok) >= _MIN and tok not in _STOP and not tok.isdigit():
            out.append(tok)
    return out


def _span_terms(span: str) -> list[str]:
    if _IDENT.fullmatch(span) and len(span) >= _MIN:
        return [span]
    return _prose_tokens(span)
