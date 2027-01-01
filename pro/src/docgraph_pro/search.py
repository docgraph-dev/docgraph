# SPDX-License-Identifier: AGPL-3.0-or-later
"""Hybrid retrieval: Postgres full-text (BM25-style ts_rank_cd) + pgvector ANN,
fused with Reciprocal Rank Fusion. Temporal visibility applies to both legs."""

import json
from dataclasses import dataclass

from . import db
from .config import Settings
from .embeddings import Embedder, embed_cached, text_sha


@dataclass
class Hit:
    id: int
    doc_id: str | None
    subject: str
    predicate: str
    object: str
    evidence: str
    valid_from: str | None
    valid_to: str | None
    recorded_at: str
    confidence: float
    supersedes: int | None
    status: str
    score: float = 0.0
    text_rank: float | None = None
    vector_distance: float | None = None

    def as_dict(self) -> dict:
        return {
            "id": self.id, "document": self.doc_id, "subject": self.subject,
            "predicate": self.predicate, "object": self.object,
            "evidence": self.evidence, "valid_from": self.valid_from,
            "valid_to": self.valid_to, "recorded_at": self.recorded_at,
            "confidence": self.confidence, "supersedes": self.supersedes,
            "status": self.status, "score": round(self.score, 6),
            "text_rank": self.text_rank, "vector_distance": self.vector_distance,
        }


def rrf_fuse(rankings: list[list[int]], k: int = 60) -> dict[int, float]:
    """Reciprocal Rank Fusion. Pure function; rankings are lists of fact ids."""
    scores: dict[int, float] = {}
    for ranking in rankings:
        for rank, fid in enumerate(ranking, 1):
            scores[fid] = scores.get(fid, 0.0) + 1.0 / (k + rank)
    return scores


def _rows_to_hits(rows) -> list[Hit]:
    return [
        Hit(
            id=r[0], doc_id=r[1], subject=r[2], predicate=r[3], object=r[4],
            evidence=r[5],
            valid_from=r[6].isoformat() if r[6] else None,
            valid_to=r[7].isoformat() if r[7] else None,
            recorded_at=r[8].isoformat(), confidence=r[9], supersedes=r[10],
            status=r[11],
        )
        for r in rows
    ]


def _facet_sql(p: dict, predicate, doc_id, min_confidence) -> str:
    extra = ""
    if predicate:
        extra += " AND f.predicate = %(predicate)s"
        p["predicate"] = predicate
    if doc_id:
        extra += " AND f.doc_id = %(fdoc)s"
        p["fdoc"] = doc_id
    if min_confidence is not None:
        extra += " AND f.confidence >= %(min_conf)s"
        p["min_conf"] = min_confidence
    return extra


def text_search(conn, query: str, as_of: str | None, known_at: str | None, limit: int,
                *, predicate=None, doc_id=None, min_confidence=None,
                show_sensitive=True) -> list[Hit]:
    p = db.defaults(conn, as_of, known_at, show_sensitive=show_sensitive)
    extra = _facet_sql(p, predicate, doc_id, min_confidence)
    rows = conn.execute(
        f"""
        {db.CHAIN_CTE}
        SELECT {db.FACT_COLUMNS}, ts_rank_cd(f.tsv, q) AS rank
        FROM pro_facts f, websearch_to_tsquery('english', %(query)s) q
        {db.VISIBILITY}
          AND f.tsv @@ q {extra}
        ORDER BY rank DESC, f.id
        LIMIT %(limit)s
        """,
        {**p, "query": query, "limit": limit},
    ).fetchall()
    hits = _rows_to_hits(rows)
    for h, r in zip(hits, rows):
        h.text_rank = float(r[12])
    return hits


def vector_search(
    conn, query_vec: list[float], as_of: str | None, known_at: str | None, limit: int,
    *, predicate=None, doc_id=None, min_confidence=None, show_sensitive=True,
) -> list[Hit]:
    p = db.defaults(conn, as_of, known_at, show_sensitive=show_sensitive)
    extra = _facet_sql(p, predicate, doc_id, min_confidence)
    rows = conn.execute(
        f"""
        {db.CHAIN_CTE}
        SELECT {db.FACT_COLUMNS}, (v.vec <=> %(qvec)s::vector) AS dist
        FROM pro_fact_vectors v
        JOIN pro_facts f ON f.id = v.fact_id
        {db.VISIBILITY} {extra}
        ORDER BY v.vec <=> %(qvec)s::vector
        LIMIT %(limit)s
        """,
        {**p, "qvec": json.dumps(query_vec), "limit": limit},
    ).fetchall()
    hits = _rows_to_hits(rows)
    for h, r in zip(hits, rows):
        h.vector_distance = float(r[12])
    return hits


def search(
    conn,
    query: str,
    settings: Settings,
    embedder: Embedder,
    *,
    as_of: str | None = None,
    known_at: str | None = None,
    limit: int = 10,
    mode: str = "hybrid",
    predicate=None,
    doc_id=None,
    min_confidence=None,
    show_sensitive=True,
) -> list[Hit]:
    facets = dict(predicate=predicate, doc_id=doc_id, min_confidence=min_confidence,
                  show_sensitive=show_sensitive)
    if mode == "text":
        hits = text_search(conn, query, as_of, known_at, limit, **facets)
        for h in hits:
            h.score = h.text_rank or 0.0
        return hits

    qvec = embed_cached(conn, embedder, [query], settings.embed_batch)[text_sha(query)]
    if mode == "vector":
        hits = vector_search(conn, qvec, as_of, known_at, limit, **facets)
        for h in hits:
            h.score = 1.0 - (h.vector_distance or 0.0)
        return hits

    overfetch = max(limit * 4, 40)
    thits = text_search(conn, query, as_of, known_at, overfetch, **facets)
    vhits = vector_search(conn, qvec, as_of, known_at, overfetch, **facets)
    fused = rrf_fuse([[h.id for h in thits], [h.id for h in vhits]], settings.rrf_k)
    by_id = {h.id: h for h in thits + vhits}
    for h in thits:
        by_id[h.id].text_rank = h.text_rank
    for h in vhits:
        by_id[h.id].vector_distance = h.vector_distance
    ordered = sorted(fused, key=lambda i: fused[i], reverse=True)[:limit]
    out = []
    for fid in ordered:
        h = by_id[fid]
        h.score = fused[fid]
        out.append(h)
    return out


def search_graph(
    conn,
    query: str,
    settings: Settings,
    embedder: Embedder,
    *,
    as_of: str | None = None,
    known_at: str | None = None,
    limit: int = 10,
    hops: int = 1,
    show_sensitive=True,
) -> dict:
    """Graph-aware retrieval: hybrid seed facts plus the surrounding subgraph.

    Expands the seed entities by `hops` over the visible fact graph and returns the
    facts within that neighborhood as connecting evidence — retrieval that uses
    graph topology, not just text/vector similarity."""
    from . import analytics

    seeds = search(conn, query, settings, embedder, as_of=as_of, known_at=known_at,
                   limit=limit, show_sensitive=show_sensitive)
    nodes = {h.subject for h in seeds} | {h.object for h in seeds}
    g = analytics.build_graph(conn, as_of, known_at, show_sensitive=show_sensitive)
    frontier = set(nodes)
    for _ in range(max(0, hops)):
        nxt = set()
        for n in frontier:
            if n in g:
                nxt.update(g.successors(n))
                nxt.update(g.predecessors(n))
        nxt -= nodes
        nodes |= nxt
        frontier = nxt
    related = [
        h.as_dict() for h in analytics.visible_facts(conn, as_of, known_at,
                                                     show_sensitive=show_sensitive)
        if h.subject in nodes and h.object in nodes
    ]
    return {"seeds": [h.as_dict() for h in seeds], "entities": sorted(nodes),
            "related": related, "hops": hops}
