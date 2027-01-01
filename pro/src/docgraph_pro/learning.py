# SPDX-License-Identifier: AGPL-3.0-or-later
"""Phase 2 self-learning: turn the correction feedback store into better extraction.

- learn_aliases: mine repeated predicate corrections from pro_feedback and
  promote them to pro_learned_aliases; normalization then applies them, so the
  ontology learns phrasing drift instead of being hand-maintained.
- mine_examples / few_shot_examples: harvest high-confidence verified facts into
  a few-shot bank, selected by document type and injected into the extraction
  prompt — the prompt improves from its own best outputs.
- export_training: emit verified (evidence -> relations) pairs as JSONL for LoRA
  fine-tuning of a domain extraction model.

`pro learn` runs the mining; learning is explicit and auditable (every promoted
alias / example is traceable to the feedback that produced it).
"""

import json

from .ontology import SYSTEM_PROMPT


def learn_aliases(conn, min_count: int = 3) -> list[dict]:
    """Promote predicate corrections seen >= min_count times to learned aliases."""
    rows = conn.execute(
        """
        SELECT predicate, corrected_predicate, count(*) AS n
        FROM pro_feedback
        WHERE corrected_predicate IS NOT NULL
          AND corrected_predicate <> predicate
        GROUP BY predicate, corrected_predicate
        HAVING count(*) >= %s
        ORDER BY n DESC
        """,
        (min_count,),
    ).fetchall()
    promoted = []
    for raw, canonical, n in rows:
        conn.execute(
            "INSERT INTO pro_learned_aliases(raw, canonical, count) VALUES (%s,%s,%s) "
            "ON CONFLICT (raw) DO UPDATE SET canonical=EXCLUDED.canonical, "
            "count=EXCLUDED.count, promoted_at=now()",
            (raw, canonical, n),
        )
        promoted.append({"raw": raw, "canonical": canonical, "count": n})
    return promoted


def learned_alias_map(conn) -> dict[str, str]:
    rows = conn.execute("SELECT raw, canonical FROM pro_learned_aliases").fetchall()
    return {raw: canonical for raw, canonical in rows}


def mine_examples(conn, min_conf: float = 0.8, limit: int = 1000) -> int:
    """Harvest high-confidence accepted facts into the few-shot bank."""
    rows = conn.execute(
        """
        SELECT d.doc_type, f.subject, f.predicate, f.object, f.evidence, f.confidence
        FROM pro_facts f JOIN pro_documents d ON d.id = f.doc_id
        WHERE f.confidence >= %s AND f.status = 'accepted'
        ORDER BY f.confidence DESC LIMIT %s
        """,
        (min_conf, limit),
    ).fetchall()
    n = 0
    for doc_type, s, p, o, ev, conf in rows:
        ins = conn.execute(
            "INSERT INTO pro_examples(doc_type, subject, predicate, object, evidence, confidence) "
            "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (subject, predicate, object, evidence) "
            "DO NOTHING RETURNING id",
            (doc_type, s, p, o, ev, conf),
        ).fetchone()
        n += int(ins is not None)
    return n


def mine_negatives(conn, limit: int = 500) -> int:
    """Harvest rejected extractions (with reasons) into a negative-example bank —
    contrastive 'do not extract this' signal. Hard examples (low confidence) are
    prioritized so learning focuses on the model's actual failure modes."""
    rows = conn.execute(
        """
        SELECT d.doc_type, f.subject, f.predicate, f.object, f.evidence,
               fb.reason, f.confidence
        FROM pro_feedback fb
        JOIN pro_facts f ON f.id = fb.fact_id
        LEFT JOIN pro_documents d ON d.id = f.doc_id
        WHERE fb.verdict = 'rejected' AND fb.fact_id IS NOT NULL
        ORDER BY f.confidence ASC LIMIT %s
        """,
        (limit,),
    ).fetchall()
    n = 0
    for doc_type, s, p, o, ev, reason, conf in rows:
        ins = conn.execute(
            "INSERT INTO pro_negative_examples(doc_type, subject, predicate, object, evidence, reason) "
            "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (subject, predicate, object, evidence) "
            "DO NOTHING RETURNING id",
            (doc_type, s, p, o, ev, reason),
        ).fetchone()
        n += int(ins is not None)
    return n


def negative_examples(conn, doc_type: str | None, k: int = 2) -> list[dict]:
    rows = conn.execute(
        "SELECT subject, predicate, object, evidence, reason FROM pro_negative_examples "
        "WHERE doc_type = %s ORDER BY id DESC LIMIT %s",
        (doc_type, k),
    ).fetchall()
    if not rows:
        rows = conn.execute(
            "SELECT subject, predicate, object, evidence, reason FROM pro_negative_examples "
            "ORDER BY id DESC LIMIT %s",
            (k,),
        ).fetchall()
    return [{"subject": s, "predicate": p, "object": o, "evidence": ev, "reason": r}
            for s, p, o, ev, r in rows]


def few_shot_examples(conn, doc_type: str | None, k: int = 3) -> list[dict]:
    """Select few-shot examples preferring predicate diversity.

    Rows arrive highest-confidence first; we take the best example of each
    distinct predicate before repeating any, so the prompt demonstrates a spread
    of relation types rather than k copies of the most common one. Remaining
    slots fill by confidence."""
    rows = conn.execute(
        "SELECT subject, predicate, object, evidence FROM pro_examples "
        "WHERE doc_type = %s ORDER BY confidence DESC",
        (doc_type,),
    ).fetchall()
    if not rows:
        rows = conn.execute(
            "SELECT subject, predicate, object, evidence FROM pro_examples "
            "ORDER BY confidence DESC"
        ).fetchall()
    selected: list[tuple] = []
    seen_pred: set[str] = set()
    for row in rows:  # one best example per distinct predicate
        if row[1] not in seen_pred:
            selected.append(row)
            seen_pred.add(row[1])
        if len(selected) >= k:
            break
    if len(selected) < k:  # fill remaining slots by confidence
        chosen = set(selected)
        for row in rows:
            if row not in chosen:
                selected.append(row)
                chosen.add(row)
            if len(selected) >= k:
                break
    return [{"subject": s, "predicate": p, "object": o, "evidence": ev}
            for s, p, o, ev in selected]


def build_prompt(doc_type: str, examples: list[dict] | None = None,
                 negatives: list[dict] | None = None) -> str:
    base = SYSTEM_PROMPT.format(doc_type=doc_type)
    if examples:
        lines = [json.dumps({k: ex[k] for k in ("subject", "predicate", "object", "evidence")},
                            ensure_ascii=False) for ex in examples]
        base += "\nLearned examples of correct extractions:\n" + "\n".join(lines)
    if negatives:
        nlines = [json.dumps({k: ex[k] for k in ("subject", "predicate", "object", "evidence")},
                             ensure_ascii=False) for ex in negatives]
        base += ("\nDo NOT extract relations like these rejected examples "
                 "(wrong predicate, unsupported, or metadata):\n" + "\n".join(nlines))
    return base


def export_training(conn, out: str, min_conf: float = 0.8, limit: int = 5000) -> int:
    """Export verified facts as instruction-tuning JSONL (evidence -> relation)."""
    rows = conn.execute(
        """
        SELECT f.subject, f.predicate, f.object, f.evidence, d.doc_type
        FROM pro_facts f JOIN pro_documents d ON d.id = f.doc_id
        WHERE f.confidence >= %s AND f.status = 'accepted'
        ORDER BY f.confidence DESC LIMIT %s
        """,
        (min_conf, limit),
    ).fetchall()
    n = 0
    with open(out, "w", encoding="utf-8") as fh:
        for s, p, o, ev, doc_type in rows:
            sample = {
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT.format(doc_type=doc_type or "document")},
                    {"role": "user", "content": ev},
                    {"role": "assistant", "content": json.dumps(
                        {"relations": [{"subject": s, "predicate": p, "object": o, "evidence": ev}]},
                        ensure_ascii=False)},
                ]
            }
            fh.write(json.dumps(sample, ensure_ascii=False) + "\n")
            n += 1
    return n


def learn(conn, min_count: int = 3, min_conf: float = 0.8) -> dict:
    """Run the full mining pass; returns a summary (auditable)."""
    from . import confidence, db

    aliases = learn_aliases(conn, min_count)
    examples = mine_examples(conn, min_conf)
    negatives = mine_negatives(conn)
    calibration = confidence.learn_calibration(conn)
    feature_model = confidence.learn_feature_calibration(conn)
    db.audit(conn, "learn", {"aliases_promoted": len(aliases), "examples_mined": examples,
                             "negatives_mined": negatives}, "learner")
    conn.commit()
    return {"aliases_promoted": aliases, "examples_mined": examples,
            "negatives_mined": negatives, "calibration_bins": calibration,
            "feature_calibration": feature_model}