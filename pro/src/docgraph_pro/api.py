"""REST API over the Pro store. Run: docgraph pro serve-api."""

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from . import analytics, db, history, search
from .config import Settings
from .embeddings import get_embedder
from .pipeline import ingest_paths


class CorrectBody(BaseModel):
    subject: str | None = None
    predicate: str | None = None
    object: str | None = None
    valid_from: str | None = None
    valid_to: str | None = None
    reason: str = ""


class ReviewBody(BaseModel):
    action: str
    reason: str = ""
    reviewer: str = "api"


class IngestBody(BaseModel):
    paths: list[str]
    force: bool = False
    recursive: bool = False


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.embedder = get_embedder(settings)
        with db.connection(settings) as conn:
            dim = db.stored_dim(conn)
            if dim is None:
                raise RuntimeError("Store not migrated. Run: docgraph pro migrate")
        yield
        db.close_pools()

    app = FastAPI(title="DocGraph Pro", version="0.1.0", lifespan=lifespan)

    def conn():
        return db.connection(app.state.settings)

    @app.get("/health")
    def health():
        with conn() as c:
            c.execute("SELECT 1")
        return {"status": "ok"}

    @app.get("/search")
    def do_search(
        q: str, as_of: str | None = None, known_at: str | None = None,
        limit: int = 10, mode: str = "hybrid",
    ):
        with conn() as c:
            hits = search.search(
                c, q, app.state.settings, app.state.embedder,
                as_of=as_of, known_at=known_at, limit=limit, mode=mode,
            )
        return [h.as_dict() for h in hits]

    @app.get("/facts/{fact_id}/history")
    def fact_hist(fact_id: int):
        with conn() as c:
            return history.fact_history(c, fact_id)

    @app.get("/history")
    def term_hist(term: str, known_at: str | None = None):
        with conn() as c:
            return history.term_history(c, term, known_at)

    @app.get("/documents")
    def documents():
        with conn() as c:
            rows = c.execute(
                "SELECT id, title, doc_type, sha256, path, meta, ingested_at "
                "FROM pro_documents ORDER BY ingested_at"
            ).fetchall()
        return [
            {"id": i, "title": t, "doc_type": dt, "sha256": s, "path": p,
             "meta": m, "ingested_at": at.isoformat()}
            for i, t, dt, s, p, m, at in rows
        ]

    @app.get("/entities")
    def entities():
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

    @app.get("/analytics/pagerank")
    def pr(as_of: str | None = None, known_at: str | None = None, top: int = 20):
        with conn() as c:
            return analytics.pagerank(c, as_of, known_at, top)

    @app.get("/analytics/communities")
    def comm(as_of: str | None = None, known_at: str | None = None):
        with conn() as c:
            return analytics.communities(c, as_of, known_at)

    @app.get("/analytics/paths")
    def pth(source: str, target: str, as_of: str | None = None, known_at: str | None = None):
        with conn() as c:
            return analytics.paths(c, source, target, as_of, known_at)

    @app.get("/analytics/neighbors")
    def nbr(entity: str, depth: int = 1, as_of: str | None = None, known_at: str | None = None):
        with conn() as c:
            return analytics.neighbors(c, entity, depth, as_of, known_at)

    @app.post("/facts/{fact_id}/correct")
    def correct(fact_id: int, body: CorrectBody):
        with conn() as c:
            try:
                new = history.correct_fact(
                    c, fact_id, subject=body.subject, predicate=body.predicate,
                    object=body.object, valid_from=body.valid_from,
                    valid_to=body.valid_to, reason=body.reason, actor="api",
                )
            except SystemExit as e:
                raise HTTPException(404, str(e))
        return {"new_fact_id": new, "supersedes": fact_id}

    @app.post("/facts/{fact_id}/review")
    def review(fact_id: int, body: ReviewBody):
        with conn() as c:
            try:
                history.review_fact(c, fact_id, body.action, body.reason, body.reviewer)
            except SystemExit as e:
                raise HTTPException(400, str(e))
        return {"fact_id": fact_id, "action": body.action}

    @app.post("/ingest")
    def ingest(body: IngestBody):
        reports = ingest_paths(
            body.paths, app.state.settings,
            force=body.force, recursive=body.recursive, embedder=app.state.embedder,
        )
        return [vars(r) for r in reports]

    @app.get("/audit")
    def audit(limit: int = 50):
        with conn() as c:
            return history.audit_log(c, limit)

    return app
