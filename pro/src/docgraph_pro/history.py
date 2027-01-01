# SPDX-License-Identifier: AGPL-3.0-or-later
"""Append-only governance.

- correct_fact inserts a NEW fact row linked by supersedes; the old row is
  never touched. Time travel (as_of + known_at) reconstructs every past state.
- review_fact appends a review row; effective status = latest review at known_at.
- Every action lands in pro_audit.
"""

from datetime import date

from . import db


def get_fact(conn, fact_id: int):
    row = conn.execute(
        "SELECT id, doc_id, subject, predicate, object, evidence, valid_from, "
        "valid_to, recorded_at, status, supersedes, confidence "
        "FROM pro_facts WHERE id = %s",
        (fact_id,),
    ).fetchone()
    if not row:
        raise SystemExit(f"No fact {fact_id}")
    return row


def correct_fact(
    conn,
    fact_id: int,
    *,
    subject: str | None = None,
    predicate: str | None = None,
    object: str | None = None,
    valid_from: str | None = None,
    valid_to: str | None = None,
    reason: str = "",
    actor: str = "cli",
) -> int:
    old = get_fact(conn, fact_id)
    (oid, doc_id, s, p, o, ev, vf, vt, _rec, _st, _sup, conf) = old
    new = conn.execute(
        "INSERT INTO pro_facts "
        "(doc_id, subject, predicate, object, evidence, valid_from, valid_to, "
        " status, supersedes, confidence) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,'accepted',%s,%s) RETURNING id",
        (
            doc_id,
            subject if subject is not None else s,
            predicate if predicate is not None else p,
            object if object is not None else o,
            ev,
            date.fromisoformat(valid_from) if valid_from else vf,
            date.fromisoformat(valid_to) if valid_to else vt,
            oid,
            conf,
        ),
    ).fetchone()[0]
    _copy_vector(conn, oid, new)
    db.audit(conn, "correct", {"old": oid, "new": new, "reason": reason}, actor)
    conn.commit()
    return new


def _copy_vector(conn, old_id: int, new_id: int) -> None:
    conn.execute(
        "INSERT INTO pro_fact_vectors(fact_id, vec) "
        "SELECT %s, vec FROM pro_fact_vectors WHERE fact_id = %s "
        "ON CONFLICT (fact_id) DO NOTHING",
        (new_id, old_id),
    )


def review_fact(
    conn, fact_id: int, action: str, reason: str = "", reviewer: str = "cli"
) -> None:
    if action not in ("accepted", "rejected"):
        raise SystemExit("action must be 'accepted' or 'rejected'")
    fact = get_fact(conn, fact_id)
    conn.execute(
        "INSERT INTO pro_reviews(fact_id, action, reason, reviewer) VALUES (%s,%s,%s,%s)",
        (fact_id, action, reason, reviewer),
    )
    db.record_feedback(
        conn, fact[1], fact_id, "human", fact[2], fact[3], fact[4], fact[5],
        action, reason=reason,
    )
    db.audit(conn, "review", {"fact_id": fact_id, "action": action, "reason": reason}, reviewer)
    conn.commit()


def fact_history(conn, fact_id: int) -> list[dict]:
    """Full supersession component (both directions, all branches), oldest first."""
    get_fact(conn, fact_id)
    chain = [r[0] for r in conn.execute(
        """
        WITH RECURSIVE chain AS (
            SELECT id, supersedes FROM pro_facts WHERE id = %(root)s
            UNION
            SELECT f.id, f.supersedes FROM pro_facts f
            JOIN chain c ON f.supersedes = c.id OR f.id = c.supersedes
        )
        SELECT id FROM chain
        """,
        {"root": fact_id},
    ).fetchall()]
    out = []
    for fid in sorted(chain):
        r = get_fact(conn, fid)
        reviews = conn.execute(
            "SELECT action, reason, reviewer, reviewed_at FROM pro_reviews "
            "WHERE fact_id = %s ORDER BY reviewed_at, id",
            (fid,),
        ).fetchall()
        out.append(
            {
                "id": r[0], "document": r[1], "subject": r[2], "predicate": r[3],
                "object": r[4], "evidence": r[5],
                "valid_from": r[6].isoformat() if r[6] else None,
                "valid_to": r[7].isoformat() if r[7] else None,
                "recorded_at": r[8].isoformat(), "status": r[9],
                "supersedes": r[10], "confidence": r[11],
                "reviews": [
                    {"action": a, "reason": rs, "reviewer": rv, "at": at.isoformat()}
                    for a, rs, rv, at in reviews
                ],
            }
        )
    return out


def term_history(conn, term: str, known_at: str | None = None,
                 show_sensitive: bool = True) -> list[dict]:
    """Every version of every fact matching term, including superseded ones."""
    p = db.defaults(conn, None, known_at, show_sensitive=show_sensitive)
    rows = conn.execute(
        f"""
        SELECT {db.FACT_COLUMNS}
        FROM pro_facts f
        {db.STATUS_LATERAL.format(alias="f", rev="rev")}
        WHERE (f.subject ILIKE %(like)s OR f.object ILIKE %(like)s)
          AND f.recorded_at <= %(known_at)s
          AND (%(show_sensitive)s OR NOT EXISTS (
              SELECT 1 FROM pro_documents sd WHERE sd.id = f.doc_id AND sd.sensitive))
        ORDER BY f.subject, f.predicate, f.recorded_at, f.id
        """,
        {**p, "like": f"%{term}%"},
    ).fetchall()
    from .search import _rows_to_hits

    return [h.as_dict() for h in _rows_to_hits(rows)]


def audit_log(conn, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        "SELECT id, at, actor, action, detail FROM pro_audit ORDER BY id DESC LIMIT %s",
        (limit,),
    ).fetchall()
    return [
        {"id": i, "at": at.isoformat(), "actor": a, "action": act, "detail": d}
        for i, at, a, act, d in rows
    ]
