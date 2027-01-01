# SPDX-License-Identifier: AGPL-3.0-or-later
"""Entity resolution: canonical names + alias table + trigram fuzzy matching.

Safety rules:
- names carrying different version/year digits never auto-merge
  ('Annual Leave Policy 2025' vs '...2026' are distinct entities)
- borderline similarities (review_threshold..threshold) create a REVIEW alias
  (source='review') instead of merging; resolution ignores review aliases until
  approved via `pro alias-approve`
- every auto-merge and review candidate is auditable
"""

import re
import unicodedata

REVIEW_THRESHOLD = 0.70


def norm_name(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).casefold()
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def digits(s: str) -> frozenset[str]:
    return frozenset(re.findall(r"\d+", s))


def mergeable(a: str, b: str) -> bool:
    da, db_ = digits(a), digits(b)
    if da and db_ and da != db_:
        return False
    return True


def _lookup(conn, alias: str):
    return conn.execute(
        "SELECT e.canonical, e.id FROM pro_aliases a "
        "JOIN pro_entities e ON e.id = a.entity_id "
        "WHERE a.alias = %s AND a.source <> 'review' LIMIT 1",
        (alias,),
    ).fetchone()


def _best_match(conn, n: str, min_sim: float):
    return conn.execute(
        "SELECT e.canonical, e.id, similarity(a.alias, %s) AS sim "
        "FROM pro_aliases a JOIN pro_entities e ON e.id = a.entity_id "
        "WHERE a.source <> 'review' AND similarity(a.alias, %s) >= %s "
        "ORDER BY sim DESC, e.id LIMIT 1",
        (n, n, min_sim),
    ).fetchone()


def _create(conn, name: str, n: str, etype: str) -> tuple[str, int]:
    row = conn.execute(
        "INSERT INTO pro_entities(canonical, type) VALUES (%s,%s) "
        "ON CONFLICT (canonical, type) DO UPDATE SET canonical = EXCLUDED.canonical "
        "RETURNING id",
        (name.strip(), etype),
    ).fetchone()
    eid = row[0]
    conn.execute(
        "INSERT INTO pro_aliases(alias, entity_id, source) VALUES (%s,%s,'extracted') "
        "ON CONFLICT DO NOTHING",
        (n, eid),
    )
    return name.strip(), eid


def resolve_entity(
    conn, name: str, etype: str = "Concept", threshold: float = 0.85
) -> tuple[str, int, bool]:
    """Return (canonical_name, entity_id, created), fuzzy-merging when safe."""
    from . import db

    n = norm_name(name)
    if not n:
        raise ValueError("empty entity name")
    row = _lookup(conn, n)
    if row:
        return row[0], row[1], False

    match = _best_match(conn, n, REVIEW_THRESHOLD)
    if match and mergeable(n, match[0]):
        canonical, eid, sim = match
        if sim >= threshold:
            conn.execute(
                "INSERT INTO pro_aliases(alias, entity_id, source) VALUES (%s,%s,'auto') "
                "ON CONFLICT DO NOTHING",
                (n, eid),
            )
            return canonical, eid, False
        canonical_new, eid_new = _create(conn, name, n, etype)
        conn.execute(
            "INSERT INTO pro_aliases(alias, entity_id, source) VALUES (%s,%s,'review') "
            "ON CONFLICT DO NOTHING",
            (n, eid),
        )
        db.audit(conn, "alias_candidate",
                 {"alias": n, "candidate": canonical, "similarity": round(float(sim), 3)})
        return canonical_new, eid_new, True

    canonical, eid = _create(conn, name, n, etype)
    return canonical, eid, True


def resolve_object(conn, text: str, threshold: float = 0.85) -> str:
    """Canonicalize an object only if it names a known entity; literals pass through."""
    n = norm_name(text)
    if not n:
        return text
    row = _lookup(conn, n)
    if row:
        return row[0]
    match = _best_match(conn, n, threshold)
    if match and mergeable(n, match[0]):
        return match[0]
    return text


def pending_aliases(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT a.alias, e.canonical, a.created_at FROM pro_aliases a "
        "JOIN pro_entities e ON e.id = a.entity_id WHERE a.source = 'review' "
        "ORDER BY a.created_at"
    ).fetchall()
    return [{"alias": al, "candidate": c, "created_at": t.isoformat()} for al, c, t in rows]


def approve_alias(conn, alias: str, actor: str = "cli") -> None:
    from . import db

    n = norm_name(alias)
    review = conn.execute(
        "SELECT entity_id FROM pro_aliases WHERE alias = %s AND source = 'review'", (n,)
    ).fetchone()
    if not review:
        raise SystemExit(f"No pending review alias '{alias}'")
    src = _lookup(conn, n)
    # remove the review row first: its (alias, entity) PK would otherwise
    # swallow the merge's re-pointed alias via ON CONFLICT DO NOTHING
    conn.execute("DELETE FROM pro_aliases WHERE alias = %s AND source = 'review'", (n,))
    if src:
        merge_entities_by_id(conn, src[1], review[0], actor)
    db.audit(conn, "alias_approved", {"alias": n, "entity_id": review[0]}, actor)


def reject_alias(conn, alias: str, actor: str = "cli") -> None:
    from . import db

    n = norm_name(alias)
    conn.execute("DELETE FROM pro_aliases WHERE alias = %s AND source = 'review'", (n,))
    db.audit(conn, "alias_rejected", {"alias": n}, actor)


def merge_entities_by_id(conn, sid: int, did: int, actor: str = "cli") -> int:
    from . import db

    if sid == did:
        return 0
    conn.execute(
        "INSERT INTO pro_aliases(alias, entity_id, source) "
        "SELECT alias, %s, 'merge' FROM pro_aliases WHERE entity_id = %s "
        "ON CONFLICT DO NOTHING",
        (did, sid),
    )
    conn.execute("DELETE FROM pro_aliases WHERE entity_id = %s", (sid,))
    conn.execute("DELETE FROM pro_entities WHERE id = %s", (sid,))
    db.audit(conn, "merge", {"from_id": sid, "into_id": did}, actor)
    return did


def merge_entities(conn, src: str, dst: str, actor: str = "cli") -> int:
    """Manual merge: re-point all aliases of src onto dst. Facts keep their text."""
    s = conn.execute(
        "SELECT id FROM pro_entities WHERE lower(canonical) = lower(%s) LIMIT 1", (src,)
    ).fetchone()
    d = conn.execute(
        "SELECT id FROM pro_entities WHERE lower(canonical) = lower(%s) LIMIT 1", (dst,)
    ).fetchone()
    if not s or not d:
        raise SystemExit("Both source and destination entities must exist.")
    return merge_entities_by_id(conn, s[0], d[0], actor)


def semantic_aliases(conn, embedder, settings, threshold: float = 0.90,
                     limit: int = 500) -> list[dict]:
    """Propose merges for semantically similar entities that trigram misses
    (e.g. 'myocardial infarction' vs 'heart attack'). Embeds canonical names,
    compares cosine similarity within the same entity type, and creates REVIEW
    aliases (source='review') for mergeable pairs above threshold — never an
    auto-merge. Version-digit blocking still applies. On-demand mining."""
    import numpy as np

    from . import db
    from .embeddings import embed_cached, text_sha

    rows = conn.execute(
        "SELECT id, canonical, type FROM pro_entities ORDER BY id LIMIT %s", (limit,)
    ).fetchall()
    if len(rows) < 2:
        return []
    names = [r[1] for r in rows]
    vecs = embed_cached(conn, embedder, names, settings.embed_batch)
    mat = np.array([vecs[text_sha(n)] for n in names], dtype=float)
    mat = mat / (np.linalg.norm(mat, axis=1, keepdims=True) + 1e-9)
    sim = mat @ mat.T
    proposed = []
    for i in range(len(rows)):
        for j in range(i + 1, len(rows)):
            if rows[i][2] != rows[j][2]:  # same type only
                continue
            s = float(sim[i, j])
            if s < threshold:
                continue
            ni, nj = norm_name(names[i]), norm_name(names[j])
            if not mergeable(ni, nj) or _lookup(conn, nj):
                continue
            conn.execute(
                "INSERT INTO pro_aliases(alias, entity_id, source) VALUES (%s,%s,'review') "
                "ON CONFLICT DO NOTHING",
                (nj, rows[i][0]),
            )
            db.audit(conn, "semantic_alias_candidate",
                     {"alias": nj, "candidate": names[i], "similarity": round(s, 3)}, "resolver")
            proposed.append({"alias": names[j], "candidate": names[i],
                             "similarity": round(s, 3)})
    conn.commit()
    return proposed
