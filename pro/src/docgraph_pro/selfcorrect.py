"""Phase 1 self-correction: standard verification + contradiction detection +
a correction feedback store.

- verify_facts: a sampled entailment-judge pass over a document's facts during
  normal ingestion. Unentailed facts are quarantined with an append-only
  'rejected' review; every verdict (human or judge) is recorded as feedback —
  the labeled data that later phases learn from.
- Contradiction detection lives in db.detect_contradictions (visible facts with
  the same subject+predicate but different objects).
"""

from . import db
from .ontology import Ontology


def verify_facts(conn, doc_id: str, llm, ontology: Ontology, settings,
                 run_id: str = "") -> float | None:
    """Judge a sample of the document's facts; quarantine unentailed ones.
    Returns the verified-rate (entailed / judged), or None if nothing judged."""
    from .refine import _judge  # lazy: refine imports pipeline, avoid a cycle

    rows = conn.execute(
        "SELECT id, subject, predicate, object, evidence FROM pro_facts "
        "WHERE doc_id = %s AND status <> 'rejected' ORDER BY id",
        (doc_id,),
    ).fetchall()
    if not rows:
        return None
    sample = rows[: settings.verify_sample]
    items = [{"idx": i, "subject": s, "predicate": p, "object": o, "evidence": ev}
             for i, (_fid, s, p, o, ev) in enumerate(sample)]
    try:
        verdicts = _judge(llm, ontology, items)
    except Exception:
        return None
    if not verdicts:
        return None
    entailed = 0
    for i, (fid, s, p, o, ev) in enumerate(sample):
        v = verdicts.get(i)
        if not v:
            continue
        ok = v["entailed"]
        entailed += int(ok)
        cp = v.get("corrected_predicate")
        db.record_feedback(
            conn, doc_id, fid, "auto-verify", s, p, o, ev,
            "accepted" if ok else "rejected",
            corrected_predicate=cp, reason=v.get("reason", ""),
        )
        if not ok:
            conn.execute(
                "INSERT INTO pro_reviews(fact_id, action, reason, reviewer) "
                "VALUES (%s,'rejected','auto-verify: not entailed','auto-verify')",
                (fid,),
            )
    db.audit(conn, "auto_verify", {"doc_id": doc_id, "judged": len(verdicts),
                                   "entailed": entailed}, "auto-verify")
    return entailed / len(verdicts)


def verify_and_detect(conn, doc_id: str, llm, ontology: Ontology, settings,
                      run_id: str = "") -> dict:
    """Verification stage + contradiction detection for one document."""
    rate = verify_facts(conn, doc_id, llm, ontology, settings, run_id)
    new_contras = db.detect_contradictions(conn, doc_id)
    if new_contras:
        db.audit(conn, "contradictions", {"doc_id": doc_id, "new": len(new_contras)},
                 "auto-verify")
    return {"verified_rate": rate, "contradictions": new_contras}