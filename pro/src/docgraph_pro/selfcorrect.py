# SPDX-License-Identifier: AGPL-3.0-or-later
"""Phase 1 self-correction: robust verification + contradiction handling +
a correction feedback store.

- verify_facts: a targeted entailment-judge pass over a document's least-confident
  facts during ingestion. A single judge reject is NOT enough to quarantine:
  * grounding guard — if the subject and object are strongly anchored in the
    evidence (token coverage >= verify_guard), the reject is treated as a likely
    judge false-negative and the fact is kept;
  * consensus — genuinely suspect rejects (weak grounding) are re-judged once and
    quarantined only if the second verdict also rejects.
  Every verdict (human or judge) is recorded as feedback — the labeled data later
  phases learn from.
- resolve_contradictions: conservatively auto-resolves detected contradictions
  (keep the newer / clearly higher-confidence fact, reject the other, append-only);
  ambiguous pairs are left open for human review.
"""

from . import db, evidence
from .ontology import Ontology


def verify_facts(conn, doc_id: str, llm, ontology: Ontology, settings,
                 run_id: str = "") -> float | None:
    """Judge the document's least-confident facts; quarantine only confirmed,
    weakly-grounded rejects. Returns the kept-rate (kept / judged), or None."""
    from .refine import _judge  # lazy: refine imports pipeline, avoid a cycle

    rows = conn.execute(
        "SELECT id, subject, predicate, object, evidence, confidence FROM pro_facts "
        "WHERE doc_id = %s AND status <> 'rejected' ORDER BY confidence ASC, id",
        (doc_id,),
    ).fetchall()
    if not rows:
        return None
    sample = rows[: settings.verify_sample]
    items = [{"idx": i, "subject": s, "predicate": p, "object": o, "evidence": ev}
             for i, (_fid, s, p, o, ev, _c) in enumerate(sample)]
    try:
        verdicts = _judge(llm, ontology, items)
    except Exception:
        return None
    if not verdicts:
        return None

    kept = 0
    guard_overrides = 0
    suspect: list[tuple] = []  # weakly-grounded rejects awaiting consensus
    for i, (fid, s, p, o, ev, _c) in enumerate(sample):
        v = verdicts.get(i)
        if not v:
            continue
        if v["entailed"]:
            kept += 1
            db.record_feedback(
                conn, doc_id, fid, "auto-verify", s, p, o, ev, "accepted",
                corrected_predicate=v.get("corrected_predicate"), reason=v.get("reason", ""),
            )
            continue
        ev_tokens = evidence.tokens(evidence.norm(ev))
        cov = min(evidence.coverage(s, ev_tokens), evidence.coverage(o, ev_tokens))
        if cov >= settings.verify_guard:
            # strongly anchored -> likely judge false-negative; keep the fact
            guard_overrides += 1
            kept += 1
            db.record_feedback(
                conn, doc_id, fid, "auto-verify", s, p, o, ev, "accepted",
                reason=f"grounding guard overrode judge reject (coverage {cov:.2f})",
            )
            continue
        suspect.append((fid, s, p, o, ev))

    if suspect and settings.verify_consensus:
        items2 = [{"idx": k, "subject": s, "predicate": p, "object": o, "evidence": ev}
                  for k, (_fid, s, p, o, ev) in enumerate(suspect)]
        try:
            verdicts2 = _judge(llm, ontology, items2)
        except Exception:
            verdicts2 = {}
        for k, (fid, s, p, o, ev) in enumerate(suspect):
            v2 = verdicts2.get(k)
            if v2 and not v2["entailed"]:
                db.record_feedback(conn, doc_id, fid, "auto-verify", s, p, o, ev,
                                   "rejected", reason="consensus: not entailed")
                conn.execute(
                    "INSERT INTO pro_reviews(fact_id, action, reason, reviewer) "
                    "VALUES (%s,'rejected','auto-verify: consensus not entailed','auto-verify')",
                    (fid,),
                )
            else:
                kept += 1
                db.record_feedback(conn, doc_id, fid, "auto-verify", s, p, o, ev,
                                   "accepted", reason="judge inconsistent on re-check; kept")
    else:
        for fid, s, p, o, ev in suspect:
            db.record_feedback(conn, doc_id, fid, "auto-verify", s, p, o, ev,
                               "rejected", reason="not entailed")
            conn.execute(
                "INSERT INTO pro_reviews(fact_id, action, reason, reviewer) "
                "VALUES (%s,'rejected','auto-verify: not entailed','auto-verify')",
                (fid,),
            )

    db.audit(conn, "auto_verify", {"doc_id": doc_id, "judged": len(verdicts),
                                   "kept": kept, "guard_overrides": guard_overrides},
             "auto-verify")
    return kept / len(verdicts)


def resolve_contradictions(conn, doc_id: str | None = None,
                           min_conf_gap: float = 0.15) -> list[dict]:
    """Conservatively auto-resolve open contradictions. Keep the fact with the
    newer valid_from, or (absent dates) the clearly higher-confidence one; reject
    the other with an append-only review. Ambiguous pairs stay open for humans."""
    scope = "AND doc_id = %s" if doc_id else ""
    params = (doc_id,) if doc_id else ()
    contras = conn.execute(
        f"SELECT id, fact_a, fact_b, subject, predicate, object_a, object_b, doc_id "
        f"FROM pro_contradictions WHERE resolved_at IS NULL {scope} ORDER BY id",
        params,
    ).fetchall()
    resolved = []
    for cid, fa, fb, subj, pred, oa, ob, did in contras:
        rows = conn.execute(
            "SELECT id, confidence, valid_from, evidence FROM pro_facts WHERE id IN (%s,%s)",
            (fa, fb),
        ).fetchall()
        by_id = {r[0]: r for r in rows}
        if fa not in by_id or fb not in by_id:
            continue
        a, b = by_id[fa], by_id[fb]
        winner, reason = None, ""
        va, vb = a[2], b[2]
        if va and vb and va != vb:
            winner, reason = (fa, "newer valid_from") if va > vb else (fb, "newer valid_from")
        elif abs((a[1] or 0) - (b[1] or 0)) >= min_conf_gap:
            winner = fa if (a[1] or 0) > (b[1] or 0) else fb
            reason = "higher confidence"
        if winner is None:
            continue
        loser = fb if winner == fa else fa
        loser_obj = ob if loser == fb else oa
        loser_ev = by_id[loser][3]
        conn.execute(
            "INSERT INTO pro_reviews(fact_id, action, reason, reviewer) "
            "VALUES (%s,'rejected',%s,'auto-resolve')",
            (loser, f"contradiction: {reason}"),
        )
        conn.execute(
            "UPDATE pro_contradictions SET resolved_at=now(), resolution=%s WHERE id=%s",
            (f"kept fact {winner} ({reason})", cid),
        )
        db.record_feedback(conn, did, loser, "auto-resolve", subj, pred, loser_obj,
                           loser_ev, "rejected", reason=f"contradiction resolved: {reason}")
        resolved.append({"id": cid, "kept": winner, "rejected": loser, "reason": reason})
    if resolved:
        db.audit(conn, "resolve_contradictions", {"resolved": len(resolved)}, "auto-resolve")
    conn.commit()
    return resolved


def verify_and_detect(conn, doc_id: str, llm, ontology: Ontology, settings,
                      run_id: str = "") -> dict:
    """Verification stage + contradiction detection/resolution for one document."""
    rate = verify_facts(conn, doc_id, llm, ontology, settings, run_id)
    new_contras = db.detect_contradictions(conn, doc_id)
    if new_contras:
        db.audit(conn, "contradictions", {"doc_id": doc_id, "new": len(new_contras)},
                 "auto-verify")
    resolved = resolve_contradictions(conn, doc_id=doc_id)
    corroborated = db.detect_corroboration(conn, doc_id)
    return {"verified_rate": rate, "contradictions": new_contras, "resolved": resolved,
            "corroborated": corroborated}
