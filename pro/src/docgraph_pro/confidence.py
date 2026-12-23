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


def learn_calibration(conn, bins: int = 5) -> list[dict]:
    """Calibrate the heuristic confidence against real review outcomes.

    For every fact that has a review, pair its raw confidence with the latest
    verdict (accepted/rejected), bin by confidence, and record the empirical
    acceptance rate per bin. The result maps raw confidence -> observed
    probability of being accepted, so downstream prioritization reflects reality
    rather than the uncalibrated heuristic. Auditable and append-only friendly:
    fact rows are never mutated."""
    from . import db

    rows = conn.execute(
        """
        SELECT f.confidence, r.action
        FROM pro_facts f
        JOIN LATERAL (
            SELECT action FROM pro_reviews r
            WHERE r.fact_id = f.id
            ORDER BY r.reviewed_at DESC, r.id DESC LIMIT 1
        ) r ON true
        WHERE f.confidence IS NOT NULL
        """
    ).fetchall()
    counts = [[0, 0] for _ in range(bins)]  # [accepted, total] per bin
    for conf, action in rows:
        b = min(int(conf * bins), bins - 1)
        counts[b][1] += 1
        if action == "accepted":
            counts[b][0] += 1
    out = []
    for b in range(bins):
        acc, n = counts[b]
        rate = acc / n if n else None
        conn.execute(
            "INSERT INTO pro_conf_calibration(bin, lo, hi, n, accept_rate) "
            "VALUES (%s,%s,%s,%s,%s) ON CONFLICT (bin) DO UPDATE SET "
            "lo=EXCLUDED.lo, hi=EXCLUDED.hi, n=EXCLUDED.n, "
            "accept_rate=EXCLUDED.accept_rate, updated_at=now()",
            (b, b / bins, (b + 1) / bins, n, rate),
        )
        out.append({"bin": b, "lo": b / bins, "hi": (b + 1) / bins,
                    "n": n, "accept_rate": rate})
    db.audit(conn, "calibrate", {"bins": bins, "labeled": len(rows)}, "learner")
    conn.commit()
    return out


def calibration_map(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT bin, lo, hi, n, accept_rate FROM pro_conf_calibration ORDER BY bin"
    ).fetchall()
    return [{"bin": b, "lo": lo, "hi": hi, "n": n, "accept_rate": ar}
            for b, lo, hi, n, ar in rows]


def apply_calibration(conf: float, cal: list[dict]) -> float:
    """Map a raw confidence to its calibrated acceptance probability; fall back to
    the raw value when the bin has no labeled data."""
    if not cal:
        return conf
    b = min(int(conf * len(cal)), len(cal) - 1)
    rate = cal[b]["accept_rate"]
    return rate if rate is not None else conf


def corroborated_confidence(base: float, n_sources: int) -> float:
    """Effective confidence given independent corroboration. The stored fact
    confidence is never mutated (append-only); this computes a conservative boost
    that grows with the square root of the number of supporting sources."""
    import math

    if n_sources <= 0:
        return base
    return min(1.0, round(base + 0.05 * math.sqrt(n_sources), 3))
