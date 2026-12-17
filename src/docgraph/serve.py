"""Serve the graph to AI agents over MCP."""
import json
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from . import store


def build_server(db: str | None = None) -> FastMCP:
    if db:
        store.DB = Path(db)
    mcp = FastMCP("docgraph")

    @mcp.tool()
    def ask(term: str, as_of: str | None = None, known_at: str | None = None) -> list[dict]:
        """Query facts matching term, valid at as_of (YYYY-MM-DD), as known at known_at.
        Every fact includes verbatim evidence and its source document."""
        rows = store.ask(store.connect(), term, as_of, known_at)
        return [
            dict(subject=s, predicate=p, object=o, evidence=e,
                 document=d, valid_from=vf, valid_to=vt)
            for s, p, o, e, d, vf, vt in rows
        ]

    @mcp.tool()
    def documents() -> list[dict]:
        """List ingested documents with their extracted metadata."""
        con = store.connect()
        return [
            dict(id=i, title=t, doc_type=dt, meta=json.loads(m or "{}"))
            for i, t, dt, m in con.execute(
                "SELECT id, title, doc_type, meta_json FROM documents"
            )
        ]

    @mcp.tool()
    def history(term: str) -> list[dict]:
        """Full fact history matching term, including superseded intervals."""
        con = store.connect()
        like = f"%{term}%"
        rows = con.execute(
            """SELECT subject, predicate, object, evidence, doc_id,
                      valid_from, valid_to, status
               FROM facts
               WHERE (subject LIKE ? OR object LIKE ?) AND status != 'rejected'
               ORDER BY valid_from""",
            (like, like),
        ).fetchall()
        return [
            dict(subject=s, predicate=p, object=o, evidence=e, document=d,
                 valid_from=vf, valid_to=vt, status=st)
            for s, p, o, e, d, vf, vt, st in rows
        ]

    return mcp