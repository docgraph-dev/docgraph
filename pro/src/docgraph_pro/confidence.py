"""Transparent heuristic confidence in [0, 1]. Evidence gate is mandatory upstream;
this scores how well-supported a surviving relation is. No ML, fully auditable."""

import re


def _tokens(s: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", s.lower()))


def score_relation(
    subject: str,
    predicate: str,
    object_: str,
    evidence: str,
    *,
    known_predicates: frozenset[str] = frozenset(),
    subject_known: bool = False,
    has_valid_from: bool = False,
) -> float:
    score = 0.5
    if len(evidence.strip()) >= 40:
        score += 0.15
    ev_tokens = _tokens(evidence)
    claim_tokens = _tokens(subject) | _tokens(object_)
    if claim_tokens and len(claim_tokens & ev_tokens) / len(claim_tokens) >= 0.5:
        score += 0.15
    if predicate in known_predicates:
        score += 0.1
    if subject_known:
        score += 0.1
    if has_valid_from:
        score += 0.05
    return min(round(score, 3), 1.0)


DEFAULT_PREDICATES = frozenset(
    {"requires", "applies_to", "issued_by", "supersedes", "references", "entitled_to"}
)


def load_predicates(ontology_path: str = ".docgraph/ontology.yaml") -> frozenset[str]:
    """Read predicates from the core ontology scaffold without a YAML dependency."""
    from pathlib import Path

    p = Path(ontology_path)
    if not p.exists():
        return DEFAULT_PREDICATES
    text = p.read_text(encoding="utf-8")
    m = re.search(r"predicates:\s*\[([^\]]*)\]", text)
    if not m:
        return DEFAULT_PREDICATES
    items = {x.strip().strip("'\"") for x in m.group(1).split(",") if x.strip()}
    return frozenset(items) | DEFAULT_PREDICATES
