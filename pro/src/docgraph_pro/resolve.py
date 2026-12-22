"""Entity resolution: canonical names + alias table + trigram fuzzy matching.

Resolution is write-time and auditable: facts store the canonical name, and
every auto-merge is recorded as an alias row (source='auto') plus audit entry.
"""

import re
import unicodedata


def norm_name(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).casefold()
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def resolve_entity(
    conn, name: str, etype: str = "Concept", threshold: float = 0.85
) -> tuple[str, int, bool]:
    """Return (canonical_name, entity_id, created), fuzzy-merging when similar."""
    n = norm_name(name)
    if not n:
        raise ValueError("empty entity name")
    row = conn.execute(
        "SELECT e.canonical, e.id FROM pro_aliases a "
        "JOIN pro_entities e ON e.id = a.entity_id WHERE a.alias = %s LIMIT 1",
        (n,),
    ).fetchone()
    if row:
        return row[0], row[1], False

    match = conn.execute(
        "SELECT e.canonical, e.id, similarity(a.alias, %s) AS sim "
        "FROM pro_aliases a JOIN pro_entities e ON e.id = a.entity_id "
        "WHERE similarity(a.alias, %s) >= %s "
        "ORDER BY sim DESC, e.id LIMIT 1",
        (n, n, threshold),
    ).fetchone()
    if match:
        canonical, eid = match[0], match[1]
        conn.execute(
            "INSERT INTO pro_aliases(alias, entity_id, source) VALUES (%s,%s,'auto') "
            "ON CONFLICT DO NOTHING",
            (n, eid),
        )
        return canonical, eid, False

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
    return name.strip(), eid, True


def resolve_object(conn, text: str, threshold: float = 0.85) -> str:
    """Canonicalize an object only if it names a known entity; literals pass through."""
    n = norm_name(text)
    if not n:
        return text
    row = conn.execute(
        "SELECT e.canonical FROM pro_aliases a "
        "JOIN pro_entities e ON e.id = a.entity_id WHERE a.alias = %s LIMIT 1",
        (n,),
    ).fetchone()
    if row:
        return row[0]
    match = conn.execute(
        "SELECT e.canonical FROM pro_aliases a "
        "JOIN pro_entities e ON e.id = a.entity_id "
        "WHERE similarity(a.alias, %s) >= %s "
        "ORDER BY similarity(a.alias, %s) DESC, e.id LIMIT 1",
        (n, threshold, n),
    ).fetchone()
    return match[0] if match else text


def merge_entities(conn, src: str, dst: str, actor: str = "cli") -> int:
    """Manual merge: re-point all aliases of src onto dst. Facts keep their text."""
    from . import db

    src_n, dst_n = norm_name(src), norm_name(dst)
    s = conn.execute(
        "SELECT id FROM pro_entities WHERE lower(canonical) = lower(%s) LIMIT 1", (src,)
    ).fetchone()
    d = conn.execute(
        "SELECT id FROM pro_entities WHERE lower(canonical) = lower(%s) LIMIT 1", (dst,)
    ).fetchone()
    if not s or not d:
        raise SystemExit("Both source and destination entities must exist.")
    sid, did = s[0], d[0]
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
    db.audit(conn, "merge", {"from": src_n, "into": dst_n, "entity_id": did}, actor)
    return did
