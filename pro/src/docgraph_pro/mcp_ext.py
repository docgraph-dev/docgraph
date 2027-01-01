# SPDX-License-Identifier: AGPL-3.0-or-later
"""Extended MCP server: hybrid search, governance and analytics tools for agents.

Run: docgraph pro serve-mcp   (stdio)
"""

from mcp.server.fastmcp import FastMCP

from . import analytics, db, history, search
from .config import Settings
from .embeddings import get_embedder


def build_server(settings: Settings | None = None) -> FastMCP:
    settings = settings or Settings.from_env()
    mcp = FastMCP("docgraph-pro")
    embedder = get_embedder(settings)

    def conn():
        return db.connection(settings)

    @mcp.tool()
    def search_facts(
        query: str, as_of: str | None = None, known_at: str | None = None,
        limit: int = 10, mode: str = "hybrid",
    ) -> list[dict]:
        """Hybrid (BM25 + vector) search over evidenced facts, valid at as_of
        (YYYY-MM-DD) as known at known_at. mode: hybrid | text | vector.
        Every hit carries verbatim evidence, source document and confidence."""
        with conn() as c:
            return [
                h.as_dict()
                for h in search.search(
                    c, query, settings, embedder,
                    as_of=as_of, known_at=known_at, limit=limit, mode=mode,
                )
            ]

    @mcp.tool()
    def fact_history(fact_id: int) -> list[dict]:
        """Full append-only history of a fact: every version and review, oldest first."""
        with conn() as c:
            return history.fact_history(c, fact_id)

    @mcp.tool()
    def term_history(term: str, known_at: str | None = None) -> list[dict]:
        """Every version of every fact matching term, including superseded ones."""
        with conn() as c:
            return history.term_history(c, term, known_at)

    @mcp.tool()
    def correct_fact(
        fact_id: int, object: str | None = None, valid_from: str | None = None,
        valid_to: str | None = None, reason: str = "",
    ) -> dict:
        """Append a corrected version of a fact (never mutates history).
        Returns the new fact id linked by supersedes."""
        with conn() as c:
            new = history.correct_fact(
                c, fact_id, object=object, valid_from=valid_from,
                valid_to=valid_to, reason=reason, actor="mcp",
            )
        return {"new_fact_id": new, "supersedes": fact_id}

    @mcp.tool()
    def review_fact(fact_id: int, action: str, reason: str = "") -> dict:
        """Review a fact: action='accepted' or 'rejected' (append-only).
        Rejecting a successor revives its predecessor; accepting re-hides it."""
        with conn() as c:
            history.review_fact(c, fact_id, action, reason, reviewer="mcp")
        return {"fact_id": fact_id, "action": action}

    @mcp.tool()
    def entities() -> list[dict]:
        """Resolved entities with canonical names and all known aliases."""
        with conn() as c:
            rows = c.execute(
                "SELECT e.id, e.canonical, e.type, "
                "array_agg(a.alias ORDER BY a.alias) AS aliases "
                "FROM pro_entities e LEFT JOIN pro_aliases a ON a.entity_id = e.id "
                "GROUP BY e.id ORDER BY e.canonical"
            ).fetchall()
        return [
            {"id": i, "canonical": n, "type": t, "aliases": al or []}
            for i, n, t, al in rows
        ]

    @mcp.tool()
    def pagerank(as_of: str | None = None, known_at: str | None = None, top: int = 20) -> list[dict]:
        """Most central entities in the temporally-visible graph."""
        with conn() as c:
            return analytics.pagerank(c, as_of, known_at, top)

    @mcp.tool()
    def communities(as_of: str | None = None, known_at: str | None = None) -> list[dict]:
        """Louvain communities of the visible graph."""
        with conn() as c:
            return analytics.communities(c, as_of, known_at)

    @mcp.tool()
    def shortest_path(source: str, target: str, as_of: str | None = None, known_at: str | None = None) -> dict:
        """Shortest connection between two entities, with the facts on each hop."""
        with conn() as c:
            return analytics.paths(c, source, target, as_of, known_at)

    @mcp.tool()
    def neighborhood(entity: str, depth: int = 1, as_of: str | None = None, known_at: str | None = None) -> dict:
        """All visible facts within depth hops of an entity."""
        with conn() as c:
            return analytics.neighbors(c, entity, depth, as_of, known_at)

    @mcp.tool()
    def documents() -> list[dict]:
        """Ingested documents with extracted metadata."""
        with conn() as c:
            rows = c.execute(
                "SELECT id, title, doc_type, meta FROM pro_documents ORDER BY ingested_at"
            ).fetchall()
        return [{"id": i, "title": t, "doc_type": dt, "meta": m} for i, t, dt, m in rows]

    @mcp.tool()
    def audit(limit: int = 50) -> list[dict]:
        """Recent governance actions: ingest, correct, review, merge."""
        with conn() as c:
            return history.audit_log(c, limit)

    return mcp
