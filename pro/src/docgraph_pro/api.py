"""REST API over the Pro store. Run: docgraph pro serve-api.

Includes the live team dashboard (/dashboard) backed by the pro_events log:
ingestions from any process (CLI, API, jobs) stream to every connected browser.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse
from starlette.concurrency import run_in_threadpool

from . import analytics, cost, db, events, history, improve, search
from .config import Settings
from .embeddings import get_embedder
from .events import EventEmitter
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


class PromoteBody(BaseModel):
    eval_id: int
    latency_budget: float = 1.2
    force: bool = False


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
        predicate: str | None = None, doc_id: str | None = None,
        min_confidence: float | None = None,
    ):
        with conn() as c:
            hits = search.search(
                c, q, app.state.settings, app.state.embedder,
                as_of=as_of, known_at=known_at, limit=limit, mode=mode,
                predicate=predicate, doc_id=doc_id, min_confidence=min_confidence,
            )
        return [h.as_dict() for h in hits]

    @app.get("/search/graph")
    def search_graph(
        q: str, as_of: str | None = None, known_at: str | None = None,
        limit: int = 10, hops: int = 1,
    ):
        with conn() as c:
            return search.search_graph(
                c, q, app.state.settings, app.state.embedder,
                as_of=as_of, known_at=known_at, limit=limit, hops=hops,
            )

    @app.get("/graph/view")
    def graph_view(
        entity: str | None = None, hops: int = 2, limit: int = 120,
        as_of: str | None = None, known_at: str | None = None,
    ):
        with conn() as c:
            return analytics.graph_view(
                c, entity=entity, hops=hops, limit=limit, as_of=as_of, known_at=known_at
            )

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
        emitter = EventEmitter(app.state.settings)
        reports = ingest_paths(
            body.paths, app.state.settings,
            force=body.force, recursive=body.recursive, embedder=app.state.embedder,
            events=emitter,
        )
        return {"run_id": emitter.run_id, "reports": [vars(r) for r in reports]}

    @app.get("/audit")
    def audit(limit: int = 50):
        with conn() as c:
            return history.audit_log(c, limit)

    @app.get("/dashboard", response_class=HTMLResponse)
    def dashboard():
        html = Path(__file__).parent / "static" / "dashboard.html"
        return HTMLResponse(html.read_text(encoding="utf-8"))

    @app.get("/runs")
    def runs(limit: int = 20):
        return events.recent_runs(app.state.settings, limit)

    @app.get("/queue/stats")
    def queue_stats():
        from . import queue

        return queue.stats(app.state.settings)

    @app.get("/workers")
    def workers():
        from . import queue

        return queue.stats(app.state.settings)["workers"]

    @app.post("/enqueue")
    def enqueue(body: IngestBody, label: str | None = None, priority: int = 0):
        from . import queue

        return queue.enqueue(
            body.paths, app.state.settings, recursive=body.recursive,
            force=body.force, label=label, priority=priority,
        )

    @app.post("/upload")
    async def upload(files: list[UploadFile] = File(...),
                     relpaths: str = Form("[]"), label: str = Form(""),
                     force: bool = Form(False)):
        """Browser folder upload: save files under the uploads dir (preserving
        relative paths), then enqueue them for the worker fleet."""
        from . import queue

        settings = app.state.settings
        updir = Path(settings.uploads_dir).resolve()
        updir.mkdir(parents=True, exist_ok=True)
        try:
            rels = json.loads(relpaths) if relpaths else []
        except json.JSONDecodeError:
            rels = []
        saved = []
        for i, uf in enumerate(files):
            rel = rels[i] if i < len(rels) and rels[i] else (uf.filename or f"file_{i}")
            rel = str(rel).replace("\\", "/").lstrip("/")
            dest = (updir / rel).resolve()
            if not str(dest).startswith(str(updir)):
                raise HTTPException(400, "invalid upload path")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(await uf.read())
            saved.append(str(dest))
        result = queue.enqueue(saved, settings, recursive=False, force=force,
                               label=label or "browser upload")
        return {"saved": len(saved), **result}

    @app.get("/sharepoint/sources")
    def sharepoint_sources():
        with conn() as c:
            return db.sharepoint_sources(c)

    @app.post("/sharepoint/sources")
    def sharepoint_add(body: dict):
        required = ("name", "site_url")
        if not all(body.get(k) for k in required):
            raise HTTPException(400, "name and site_url are required")
        with conn() as c:
            sid = db.add_sharepoint_source(
                c, body["name"], body.get("backend", "online"), body["site_url"],
                body.get("drive_id", ""), body.get("library", ""), body.get("folder", ""))
        return {"id": sid, "name": body["name"]}

    @app.post("/sharepoint/sync")
    def sharepoint_sync(body: dict):
        from . import sharepoint

        settings = app.state.settings
        creds = sharepoint.credentials_from_env()
        name = body.get("name", "")
        full = bool(body.get("full", False))
        results = []
        with conn() as c:
            sources = db.sharepoint_sources(c)
            targets = [s for s in sources if (body.get("all") or s["name"] == name)
                       and s["enabled"]]
            if not targets:
                raise HTTPException(404, "no matching enabled source")
            for s in targets:
                cfg = sharepoint.SourceConfig(
                    name=s["name"], backend=s["backend"], site_url=s["site_url"],
                    drive_id=s["drive_id"], library=s["library"], folder=s["folder"], **creds)
                results.append(sharepoint.sync_source(c, settings, cfg, full=full))
        return results

    @app.get("/runs/{run_id}/events")
    def run_ev(run_id: str):
        return events.run_events(app.state.settings, run_id)

    @app.get("/documents/{doc_id}/metrics")
    def doc_metrics(doc_id: str):
        with conn() as c:
            return db.doc_metrics(c, doc_id)

    @app.get("/documents/{doc_id}/usage")
    def doc_usage(doc_id: str):
        with conn() as c:
            return cost.doc_usage(c, doc_id)

    @app.get("/usage")
    def usage_top(limit: int = 50):
        with conn() as c:
            return cost.top_usage(c, limit)

    @app.get("/reprocessed")
    def reprocessed(limit: int = 100):
        with conn() as c:
            return db.reprocessed_docs(c, limit)

    @app.get("/queue/dead")
    def queue_dead(limit: int = 100):
        with conn() as c:
            return db.dead_items(c, limit)

    @app.post("/queue/{queue_id}/retry")
    def queue_retry(queue_id: int):
        with conn() as c:
            ok = db.retry_item(c, queue_id)
            c.commit()
        if not ok:
            raise HTTPException(404, f"No dead-letter item {queue_id}")
        return {"id": queue_id, "status": "queued"}

    @app.get("/aliases")
    def aliases_pending():
        from . import resolve

        with conn() as c:
            return resolve.pending_aliases(c)

    @app.post("/aliases/{alias}/approve")
    def alias_approve(alias: str):
        from . import resolve

        with conn() as c:
            try:
                resolve.approve_alias(c, alias)
                c.commit()
            except SystemExit as e:
                raise HTTPException(404, str(e))
        return {"alias": alias, "status": "approved"}

    @app.post("/aliases/{alias}/reject")
    def alias_reject(alias: str):
        from . import resolve

        with conn() as c:
            resolve.reject_alias(c, alias)
            c.commit()
        return {"alias": alias, "status": "rejected"}

    @app.get("/metrics/throughput")
    def metrics_throughput(minutes: int = 60):
        with conn() as c:
            return db.throughput_series(c, minutes)

    @app.get("/metrics/stages")
    def metrics_stages(minutes: int = 60):
        with conn() as c:
            return db.stage_percentiles(c, minutes)

    @app.get("/contradictions")
    def contradictions(open_only: bool = True, limit: int = 100):
        with conn() as c:
            return db.contradictions_list(c, open_only, limit)

    @app.get("/feedback")
    def feedback(limit: int = 100):
        with conn() as c:
            return db.feedback_list(c, limit)

    @app.get("/evaluations")
    def evaluations(limit: int = 50):
        with conn() as c:
            return improve.evaluations_list(c, limit)

    @app.get("/champion")
    def champion():
        with conn() as c:
            return improve.current_champion(c)

    @app.post("/promote")
    def promote(body: PromoteBody):
        with conn() as c:
            return improve.promote(c, body.eval_id, body.latency_budget, body.force)

    @app.get("/routing")
    def routing(doc_type: str | None = None):
        with conn() as c:
            rows = [
                {"doc_type": dt, "tier": t, "accuracy": a, "cost_s": cs, "n": n}
                for dt, t, a, cs, n in c.execute(
                    "SELECT doc_type, tier, accuracy, cost_s, n FROM pro_routing "
                    "ORDER BY doc_type, accuracy DESC"
                ).fetchall()
            ]
            ml = improve.ml_routing_list(c)
            rec = improve.routing_for(c, doc_type) if doc_type else None
            ml_skip = improve.skip_ml(c, doc_type) if doc_type else None
        return {"routing": rows, "ml_routing": ml, "doc_type": doc_type,
                "recommended": rec, "skip_ml": ml_skip}

    @app.post("/routing/learn")
    def routing_learn():
        with conn() as c:
            return {"routing": improve.learn_routing(c),
                    "ml_routing": improve.learn_ml_routing(c)}

    @app.get("/drift")
    def drift(minutes: int = 120, audit: bool = True):
        with conn() as c:
            report = improve.drift_report(c, minutes, audit=audit)
            c.commit()
        return report

    @app.get("/review-queue")
    def review_queue(limit: int = 50, impact: bool = False, strategy: str = "confidence"):
        with conn() as c:
            return improve.review_queue(c, limit, impact=impact, strategy=strategy)

    @app.get("/calibration")
    def calibration():
        from . import confidence

        with conn() as c:
            return confidence.calibration_map(c)

    @app.get("/calibration/model")
    def calibration_model():
        from . import confidence

        with conn() as c:
            return confidence.load_feature_model(c)

    @app.post("/improve/cycle")
    def improve_cycle():
        with conn() as c:
            return improve.improve_cycle(c)

    @app.post("/documents/{doc_id}/refine")
    async def doc_refine(doc_id: str, methods: str = "standard,fine,verify", min_votes: int = 2):
        from starlette.concurrency import run_in_threadpool

        from .refine import refine_document

        emitter = EventEmitter(app.state.settings)
        settings = app.state.settings
        embedder = app.state.embedder
        meths = tuple(m.strip() for m in methods.split(",") if m.strip())

        def work():
            try:
                with db.connection(settings) as c:
                    refine_document(
                        c, settings, doc_id, methods=meths, min_votes=min_votes,
                        emb=embedder,
                        emit=lambda stage, d=None, p=None, **kw: emitter.emit(stage, d, p, **kw),
                    )
            except (Exception, SystemExit) as e:
                emitter.emit("refine_failed", doc_id, reason=str(e))

        asyncio.create_task(run_in_threadpool(work))
        return {"run_id": emitter.run_id, "status": "started", "doc_id": doc_id}

    @app.get("/documents/{doc_id}/graph")
    def doc_graph(doc_id: str):
        with conn() as c:
            doc = c.execute(
                "SELECT id, title, doc_type, path, meta, ingested_at "
                "FROM pro_documents WHERE id = %s",
                (doc_id,),
            ).fetchone()
            if not doc:
                raise HTTPException(404, f"No document {doc_id}")
            facts = c.execute(
                "SELECT id, subject, predicate, object, evidence, valid_from, valid_to, "
                "confidence, status, supersedes, recorded_at, evidence_offset, section "
                "FROM pro_facts WHERE doc_id = %s ORDER BY id",
                (doc_id,),
            ).fetchall()
            names = sorted({f[1] for f in facts} | {f[3] for f in facts})
            ents = c.execute(
                "SELECT canonical, type FROM pro_entities WHERE canonical = ANY(%s) "
                "ORDER BY canonical",
                (names,),
            ).fetchall()
            counts = db.corroboration_counts(c)
        return {
            "document": {
                "id": doc[0], "title": doc[1], "doc_type": doc[2], "path": doc[3],
                "meta": doc[4], "ingested_at": doc[5].isoformat(),
            },
            "entities": [{"name": n, "type": t} for n, t in ents],
            "relations": [
                {"fact_id": i, "subject": s, "predicate": p, "object": o,
                 "evidence": ev,
                 "valid_from": vf.isoformat() if vf else None,
                 "valid_to": vt.isoformat() if vt else None,
                 "confidence": conf, "status": st, "supersedes": sup,
                 "corroboration": counts.get(i, 0),
                 "evidence_offset": off, "section": sec,
                 "recorded_at": rec.isoformat()}
                for i, s, p, o, ev, vf, vt, conf, st, sup, rec, off, sec in facts
            ],
        }

    @app.get("/corroboration")
    def corroboration(limit: int = 100):
        with conn() as c:
            return db.corroboration_list(c, limit)

    @app.get("/inferred")
    def inferred(limit: int = 100):
        from . import reasoning

        with conn() as c:
            return reasoning.inferred_list(c, limit)

    @app.post("/infer")
    def infer():
        from . import reasoning

        with conn() as c:
            return reasoning.infer_relations(c)

    @app.get("/validate")
    def validate():
        from . import reasoning

        with conn() as c:
            return reasoning.validate_triples(c)

    @app.post("/resolve/semantic")
    def resolve_semantic(threshold: float = 0.90, limit: int = 500):
        from . import resolve

        with conn() as c:
            return resolve.semantic_aliases(
                c, app.state.embedder, app.state.settings, threshold, limit
            )

    @app.get("/events")
    async def event_stream(request: Request, after_id: int = 0):
        last = int(request.headers.get("last-event-id") or after_id)

        async def gen():
            nonlocal last
            while True:
                if await request.is_disconnected():
                    break
                rows = await run_in_threadpool(
                    events.read_events, app.state.settings, last, 500
                )
                for r in rows:
                    last = r["id"]
                    yield {"id": str(r["id"]), "event": "ingest", "data": json.dumps(r)}
                if not rows:
                    yield {"comment": "hb"}
                await asyncio.sleep(0.4)

        return EventSourceResponse(gen())

    return app
