"""Hits when a pull request restates a superseded or retracted fact."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from .term_match import distinctive_terms, term_in


@dataclass(frozen=True)
class ReassertHit:
    """One distinctive term found on one surface."""

    fact_id: str
    location: str
    term: str


def reassert_hits(
    rows: Sequence[tuple[str, str, str]],
    surfaces: Sequence[tuple[str, str]],
) -> tuple[ReassertHit, ...]:
    """``rows`` are ``(fact_id, fact_text, cover_text)``.

    ``surfaces`` are ``(location, text)``. Order is
    ``(fact_id, location, term)``. Duplicate triples collapse.
    """
    found: list[ReassertHit] = []
    for fact_id, text, cover in rows:
        terms = distinctive_terms(text, cover)
        found.extend(_scan(fact_id, terms, surfaces))
    found.sort(key=lambda hit: (hit.fact_id, hit.location, hit.term))
    return _uniq(found)


def _scan(
    fact_id: str,
    terms: Sequence[str],
    surfaces: Sequence[tuple[str, str]],
) -> list[ReassertHit]:
    hits: list[ReassertHit] = []
    for location, surface in surfaces:
        for term in terms:
            if term_in(term, surface):
                hits.append(ReassertHit(fact_id, location, term))
    return hits


def _uniq(found: Sequence[ReassertHit]) -> tuple[ReassertHit, ...]:
    out: list[ReassertHit] = []
    seen: set[tuple[str, str, str]] = set()
    for hit in found:
        key = (hit.fact_id, hit.location, hit.term)
        if key in seen:
            continue
        seen.add(key)
        out.append(hit)
    return tuple(out)
