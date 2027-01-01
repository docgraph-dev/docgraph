# SPDX-License-Identifier: AGPL-3.0-or-later
"""REST API over the Pro store. Run: docgraph pro serve-api.

Includes the live team dashboard (/dashboard) backed by the pro_events log:
ingestions from any process (CLI, API, jobs) stream to every connected browser.
"""

import asyncio
import hashlib
import json
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse
from starlette.concurrency import run_in_threadpool

from . import analytics, cost, db, events, history, improve, search
from .config import Settings
from .embeddings import get_embedder
from .events import EventEmitter
from .pipeline import ingest_paths

SESSION_COOKIE = "dg_session"
# /sharepoint/notifications is exempt from the login gate (Graph cannot log
# in) — it is gated by the per-source clientState secret instead.
_SESSION_OPEN = ("/login", "/health", "/session", "/sharepoint/notifications")

# Centralized write-permission rules (method, path pattern, permission).
# All authenticated roles read; writes are gated by role:
#   admin -> everything; ontologist -> knowledge; data_engineer -> pipeline;
#   management -> read-only. Open dev mode (no users) bypasses enforcement.
_WRITE_PERMS = [
    ("POST", re.compile(r"^/facts/[^/]+/(correct|review)$"), "knowledge"),
    ("POST", re.compile(r"^/aliases/[^/]+/(approve|reject)$"), "knowledge"),
    ("POST", re.compile(r"^/vocabularies"), "knowledge"),
    ("POST", re.compile(r"^/reference/graphs$"), "knowledge"),
    ("POST", re.compile(r"^/resolve/semantic$"), "knowledge"),
    ("POST", re.compile(r"^/infer$"), "knowledge"),
    ("POST", re.compile(r"^/(ingest|enqueue|upload)$"), "pipeline"),
    ("POST", re.compile(r"^/sources"), "pipeline"),
    ("DELETE", re.compile(r"^/sources"), "pipeline"),
    ("POST", re.compile(r"^/sharepoint/(sources|sync)$"), "pipeline"),
    ("POST", re.compile(r"^/queue/[^/]+/retry$"), "pipeline"),
    ("POST", re.compile(r"^/documents/[^/]+/refine$"), "pipeline"),
    ("POST", re.compile(r"^/routing/learn$"), "pipeline"),
    ("POST", re.compile(r"^/promote$"), "admin"),
    ("POST", re.compile(r"^/improve/cycle$"), "admin"),
    ("GET", re.compile(r"^/admin/"), "admin"),
    ("POST", re.compile(r"^/admin/"), "admin"),
    ("DELETE", re.compile(r"^/admin/"), "admin"),
]


def _required_perm(method: str, path: str) -> str | None:
    for m, pat, perm in _WRITE_PERMS:
        if m == method and pat.search(path):
            return perm
    return None


def _login_html(error: str = "") -> str:
    err = f'<p class="err">{error}</p>' if error else ""
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DocGraph Pro · Sign in</title>
<style>
  body { font: 14px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
         background: #f1f5f9; display: grid; place-items: center; min-height: 100vh; margin: 0; }
  .card { background: #fff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 28px;
          width: min(360px, 90vw); box-shadow: 0 4px 16px rgba(15,23,42,.08); }
  .mark { width: 34px; height: 34px; border-radius: 8px; color: #fff; font-weight: 700;
          background: linear-gradient(135deg, #3b82f6, #1e40af); display: grid;
          place-items: center; margin-bottom: 14px; }
  h1 { font-size: 16px; margin: 0 0 4px; } p { color: #475569; font-size: 12px; margin: 0 0 18px; }
  input { width: 100%; padding: 9px 11px; border: 1px solid #e2e8f0; border-radius: 7px;
          font: inherit; box-sizing: border-box; }
  button { margin-top: 12px; width: 100%; background: #1d4ed8; color: #fff; border: none;
           border-radius: 7px; padding: 9px; font: inherit; font-weight: 600; cursor: pointer; }
  button:hover { background: #1e40af; } .err { color: #be123c; margin: 10px 0 0; }
</style></head>
<body><form class="card" method="post" action="/login">
  <div class="mark">D</div><h1>DocGraph Pro</h1>
  <p>Sign in with your account.</p>
  <input type="text" name="username" placeholder="Username" autofocus required
         style="margin-bottom:10px">
  <input type="password" name="password" placeholder="Password" required>
  <button>Sign in</button>__ERROR__
</form></body></html>""".replace("__ERROR__", err)


class AuthMiddleware:
    """RBAC gate: server-side session lookup attaches the user to the request;
    write routes are checked against the role permission table. Pure ASGI (no
    response wrapping) so the SSE stream stays unbuffered. Open dev mode (no
    users, no env password) passes through unchanged."""

    def __init__(self, app, settings: Settings):
        self.app = app
        self.settings = settings

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        from . import auth

        app = scope["app"]
        path = scope["path"]
        enabled = getattr(app.state, "auth_enabled", False)
        if not enabled or path in _SESSION_OPEN:
            scope.setdefault("state", {})["user"] = None
            await self.app(scope, receive, send)
            return
        req = Request(scope)
        token = req.cookies.get(SESSION_COOKIE)
        user = None
        if token:
            with db.connection(app.state.settings) as c:
                user = auth.session_user(c, token)
        if user is None:
            if path == "/dashboard" or "text/html" in req.headers.get("accept", ""):
                resp = RedirectResponse("/login")
            else:
                resp = JSONResponse({"detail": "authentication required"}, status_code=401)
            await resp(scope, receive, send)
            return
        perm = _required_perm(req.method, path)
        if perm and not auth.can(user["role"], perm):
            resp = JSONResponse(
                {"detail": f"role '{user['role']}' lacks '{perm}' permission"}, status_code=403)
            await resp(scope, receive, send)
            return
        scope.setdefault("state", {})["user"] = user
        await self.app(scope, receive, send)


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
    model: str | None = None
    areas: list[str] | None = None
    over_budget_policy: str | None = None
    source: str | None = None
    tags: list[str] | None = None


class PromoteBody(BaseModel):
    eval_id: int
    latency_budget: float = 1.2
    force: bool = False


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from . import auth

        app.state.settings = settings
        app.state.embedder = get_embedder(settings)
        with db.connection(settings) as conn:
            dim = db.stored_dim(conn)
            if dim is None:
                raise RuntimeError("Store not migrated. Run: docgraph pro migrate")
            # single-password setups migrate to RBAC: the env password becomes
            # the bootstrap admin account on first start
            auth.bootstrap_admin(conn, settings.dashboard_password)
            app.state.auth_enabled = auth.has_users(conn) or bool(settings.dashboard_password)
        yield
        db.close_pools()

    app = FastAPI(title="DocGraph Pro", version="0.1.0", lifespan=lifespan)
    app.add_middleware(AuthMiddleware, settings=settings)

    def conn():
        return db.connection(app.state.settings)

    def _sensitive_ok(request: Request) -> bool:
        # sensitive-source content is privileged; open dev mode sees everything
        user = getattr(request.state, "user", None)
        return user is None or user["role"] in ("admin", "ontologist")

    def _guard_doc(c, doc_id: str, request: Request) -> None:
        if _sensitive_ok(request):
            return
        row = c.execute(
            "SELECT sensitive FROM pro_documents WHERE id = %s", (doc_id,)
        ).fetchone()
        if row and row[0]:
            user = getattr(request.state, "user", None) or {}
            db.audit(c, "sensitive_access_denied",
                     {"doc_id": doc_id, "user": user.get("username")}, "api")
            c.commit()
            raise HTTPException(404, f"No document {doc_id}")

    @app.get("/health")
    def health():
        with conn() as c:
            c.execute("SELECT 1")
        return {"status": "ok"}

    @app.get("/login", response_class=HTMLResponse)
    def login_page():
        if not getattr(app.state, "auth_enabled", False):
            return RedirectResponse("/dashboard")
        return _login_html()

    @app.post("/login")
    async def login(request: Request):
        from . import auth

        is_json = request.headers.get("content-type", "").startswith("application/json")
        if is_json:
            body = await request.json()
            username, password = body.get("username", ""), body.get("password", "")
        else:
            form = await request.form()
            username, password = form.get("username", ""), form.get("password", "")
        with conn() as c:
            user = auth.authenticate(c, username, password)
            token = auth.create_session(c, username) if user else None
        if not user:
            if is_json:
                return JSONResponse({"detail": "wrong username or password"}, status_code=401)
            return HTMLResponse(_login_html("Wrong username or password — try again."),
                                status_code=401)
        if is_json:
            resp = JSONResponse({"status": "ok", **user})
        else:
            resp = RedirectResponse("/dashboard", status_code=303)
        resp.set_cookie(
            SESSION_COOKIE, token,
            httponly=True, samesite="lax", max_age=auth.SESSION_DAYS * 24 * 3600, path="/",
        )
        return resp

    @app.post("/logout")
    def logout(request: Request):
        from . import auth

        token = request.cookies.get(SESSION_COOKIE)
        if token:
            with conn() as c:
                auth.revoke_session(c, token)
        resp = JSONResponse({"status": "ok"})
        resp.delete_cookie(SESSION_COOKIE, path="/")
        return resp

    @app.get("/session")
    def session_status(request: Request):
        from . import auth

        if not getattr(app.state, "auth_enabled", False):
            return {"auth_enabled": False, "authenticated": True,
                    "username": None, "role": None}
        with conn() as c:
            user = auth.session_user(c, request.cookies.get(SESSION_COOKIE))
        return {"auth_enabled": True, "authenticated": user is not None,
                "username": user["username"] if user else None,
                "role": user["role"] if user else None}

    @app.get("/admin/users")
    def admin_users():
        from . import auth

        with conn() as c:
            return auth.list_users(c)

    @app.post("/admin/users")
    def admin_create_user(body: dict):
        from . import auth

        with conn() as c:
            r = auth.create_user(c, body.get("username", ""), body.get("password", ""),
                                 body.get("role", "management"), actor="api")
        app.state.auth_enabled = True
        return r

    @app.post("/admin/users/{username}/role")
    def admin_set_role(username: str, body: dict):
        from . import auth

        with conn() as c:
            return auth.set_role(c, username, body.get("role", ""), actor="api")

    @app.post("/admin/users/{username}/disable")
    def admin_disable(username: str, body: dict):
        from . import auth

        with conn() as c:
            return auth.set_disabled(c, username, bool(body.get("disabled", True)), actor="api")

    @app.post("/admin/users/{username}/password")
    def admin_reset_password(username: str, body: dict):
        from . import auth

        with conn() as c:
            return auth.reset_password(c, username, body.get("password", ""), actor="api")

    @app.get("/models")
    def models_available():
        """Enabled models for selection dropdowns (all roles; keys masked)."""
        from . import runtime_config

        with conn() as c:
            return runtime_config.list_models(c)

    @app.get("/admin/models")
    def admin_models():
        from . import runtime_config

        with conn() as c:
            return runtime_config.list_models(c, include_disabled=True)

    @app.post("/admin/models")
    def admin_register_model(body: dict):
        from . import runtime_config

        with conn() as c:
            return runtime_config.register_model(
                c, body.get("label", ""), body.get("base_url", ""),
                body.get("model_id", ""), body.get("api_key", ""))

    @app.post("/admin/models/discover")
    def admin_discover_models(body: dict):
        from . import runtime_config

        with conn() as c:
            return runtime_config.discover_models(
                c, body.get("base_url", ""), body.get("api_key", ""))

    @app.post("/admin/models/{model_id}/enabled")
    def admin_model_enabled(model_id: int, body: dict):
        from . import runtime_config

        with conn() as c:
            return runtime_config.set_model_enabled(
                c, model_id, bool(body.get("enabled", True)), actor="api")

    @app.delete("/admin/models/{model_id}")
    def admin_model_delete(model_id: int):
        from . import runtime_config

        with conn() as c:
            return runtime_config.delete_model(c, model_id, actor="api")

    @app.get("/admin/config")
    def admin_config():
        from . import runtime_config

        with conn() as c:
            return runtime_config.get_config(c, force=True)

    @app.post("/admin/config")
    def admin_set_config(body: dict):
        from . import runtime_config

        with conn() as c:
            return runtime_config.set_config(c, body, actor="api")

    @app.get("/search")
    def do_search(
        request: Request,
        q: str, as_of: str | None = None, known_at: str | None = None,
        limit: int = 10, mode: str = "hybrid",
        predicate: str | None = None, doc_id: str | None = None,
        min_confidence: float | None = None,
    ):
        with conn() as c:
            hits = search.search(
                c, q, app.state.settings, get_embedder(app.state.settings, c),
                as_of=as_of, known_at=known_at, limit=limit, mode=mode,
                predicate=predicate, doc_id=doc_id, min_confidence=min_confidence,
                show_sensitive=_sensitive_ok(request),
            )
        return [h.as_dict() for h in hits]

    @app.get("/search/graph")
    def search_graph(
        request: Request,
        q: str, as_of: str | None = None, known_at: str | None = None,
        limit: int = 10, hops: int = 1,
    ):
        with conn() as c:
            return search.search_graph(
                c, q, app.state.settings, get_embedder(app.state.settings, c),
                as_of=as_of, known_at=known_at, limit=limit, hops=hops,
                show_sensitive=_sensitive_ok(request),
            )

    @app.get("/graph/view")
    def graph_view(
        request: Request,
        entity: str | None = None, hops: int = 2, limit: int = 120,
        as_of: str | None = None, known_at: str | None = None,
    ):
        with conn() as c:
            return analytics.graph_view(
                c, entity=entity, hops=hops, limit=limit, as_of=as_of, known_at=known_at,
                show_sensitive=_sensitive_ok(request),
            )

    @app.get("/facts/{fact_id}/history")
    def fact_hist(fact_id: int, request: Request):
        with conn() as c:
            if not _sensitive_ok(request):
                row = c.execute(
                    "SELECT d.sensitive FROM pro_facts f "
                    "JOIN pro_documents d ON d.id = f.doc_id WHERE f.id = %s",
                    (fact_id,)).fetchone()
                if row and row[0]:
                    raise HTTPException(404, f"No fact {fact_id}")
            return history.fact_history(c, fact_id)

    @app.get("/history")
    def term_hist(request: Request, term: str, known_at: str | None = None):
        with conn() as c:
            return history.term_history(c, term, known_at,
                                        show_sensitive=_sensitive_ok(request))

    @app.get("/documents")
    def documents(request: Request, limit: int = 200, offset: int = 0):
        limit, offset = max(1, min(limit, 1000)), max(0, offset)
        ok = _sensitive_ok(request)
        with conn() as c:
            rows = c.execute(
                "SELECT id, title, doc_type, sha256, path, meta, ingested_at "
                "FROM pro_documents WHERE %s OR NOT sensitive "
                "ORDER BY ingested_at LIMIT %s OFFSET %s",
                (ok, limit, offset),
            ).fetchall()
        return [
            {"id": i, "title": t, "doc_type": dt, "sha256": s, "path": p,
             "meta": m, "ingested_at": at.isoformat()}
            for i, t, dt, s, p, m, at in rows
        ]

    @app.get("/entities")
    def entities(request: Request, limit: int = 200, offset: int = 0):
        limit, offset = max(1, min(limit, 1000)), max(0, offset)
        ok = _sensitive_ok(request)
        with conn() as c:
            # page the entities first (unique canonical index), then fetch only
            # this page's aliases — never a GROUP BY over the whole corpus.
            # Unprivileged roles skip entities that only occur in sensitive docs.
            vis = "" if ok else (
                "WHERE EXISTS (SELECT 1 FROM pro_facts f "
                "JOIN pro_documents d ON d.id = f.doc_id "
                "WHERE (f.subject = e.canonical OR f.object = e.canonical) "
                "AND NOT d.sensitive)")
            rows = c.execute(
                f"SELECT id, canonical, type FROM pro_entities e {vis} "
                "ORDER BY canonical LIMIT %s OFFSET %s", (limit, offset),
            ).fetchall()
            aliases: dict[int, list] = {}
            ids = [r[0] for r in rows]
            if ids:
                for eid, al in c.execute(
                    "SELECT entity_id, alias FROM pro_aliases "
                    "WHERE entity_id = ANY(%s) ORDER BY alias", (ids,),
                ).fetchall():
                    aliases.setdefault(eid, []).append(al)
        return [
            {"id": i, "canonical": n, "type": t, "aliases": aliases.get(i, [])}
            for i, n, t in rows
        ]

    @app.get("/analytics/pagerank")
    def pr(request: Request, as_of: str | None = None, known_at: str | None = None,
           top: int = 20):
        with conn() as c:
            return analytics.pagerank(c, as_of, known_at, top,
                                      show_sensitive=_sensitive_ok(request))

    @app.get("/analytics/communities")
    def comm(request: Request, as_of: str | None = None, known_at: str | None = None):
        with conn() as c:
            return analytics.communities(c, as_of, known_at,
                                         show_sensitive=_sensitive_ok(request))

    @app.get("/analytics/paths")
    def pth(request: Request, source: str, target: str,
            as_of: str | None = None, known_at: str | None = None):
        with conn() as c:
            return analytics.paths(c, source, target, as_of, known_at,
                                   show_sensitive=_sensitive_ok(request))

    @app.get("/analytics/neighbors")
    def nbr(request: Request, entity: str, depth: int = 1,
            as_of: str | None = None, known_at: str | None = None):
        with conn() as c:
            return analytics.neighbors(c, entity, depth, as_of, known_at,
                                       show_sensitive=_sensitive_ok(request))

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
        from . import areas as areas_mod
        from . import sources as sources_mod

        with conn() as c:
            src = sources_mod.get_source(c, name=body.source) if body.source else None
            if body.source and not src:
                raise HTTPException(400, f"unknown data source '{body.source}'")
            sid = src["id"] if src else None
            atags = body.areas if body.areas is not None else (
                src["business_areas"] if src else None)
            policy = body.over_budget_policy or (src["over_budget_policy"] if src else "stop")
            try:
                tags = areas_mod.validate_tags(c, atags)
                areas_mod.check_gate(c, tags, policy)
                sources_mod.check_gate(c, sid, policy)
            except SystemExit as e:
                raise HTTPException(
                    409 if "budget" in str(e) else 400, str(e))
        emitter = EventEmitter(app.state.settings)
        reports = ingest_paths(
            body.paths, app.state.settings,
            force=body.force, recursive=body.recursive, embedder=app.state.embedder,
            events=emitter, model_override=body.model,
            areas=tags, over_budget_policy=policy, source_id=sid, tags=body.tags,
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

        from . import sources as sources_mod

        try:
            sid = None
            if body.source:
                with conn() as c:
                    s = sources_mod.get_source(c, name=body.source)
                if not s:
                    raise HTTPException(400, f"unknown data source '{body.source}'")
                sid = s["id"]
            return queue.enqueue(
                body.paths, app.state.settings, recursive=body.recursive,
                force=body.force, label=label, priority=priority,
                model_override=body.model,
                areas=body.areas, over_budget_policy=body.over_budget_policy,
                source_id=sid, tags=body.tags,
            )
        except SystemExit as e:
            raise HTTPException(409 if "budget" in str(e) else 400, str(e))

    @app.post("/upload")
    async def upload(files: list[UploadFile] = File(...),
                     relpaths: str = Form("[]"), label: str = Form(""),
                     force: bool = Form(False), vocab: str = Form(""),
                     vocab_mode: str = Form(""), model: str = Form(""),
                     areas: str = Form("[]"), over_budget_policy: str = Form(""),
                     source: str = Form(""), tags: str = Form("[]")):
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
            data = await uf.read()
            if settings.storage == "cas":
                # content-addressed, sha-prefix sharded: directories stay small
                # at millions of files and identical uploads dedupe naturally
                sha = hashlib.sha256(data).hexdigest()
                dest = (updir / sha[:2] / sha[2:4] /
                        f"{sha}{Path(rel).suffix.lower()}").resolve()
            else:
                dest = (updir / rel).resolve()
                if not str(dest).startswith(str(updir)):
                    raise HTTPException(400, "invalid upload path")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            saved.append(str(dest))
        from . import sources as sources_mod

        try:
            area_tags = json.loads(areas) if areas else []
            doc_tags = json.loads(tags) if tags else []
        except json.JSONDecodeError:
            area_tags, doc_tags = [], []
        try:
            sid = None
            if source:
                with conn() as c:
                    s = sources_mod.get_source(c, name=source)
                if not s:
                    raise HTTPException(400, f"unknown data source '{source}'")
                sid = s["id"]
            result = queue.enqueue(saved, settings, recursive=False, force=force,
                                   label=label or "browser upload",
                                   vocab_name=vocab or None, vocab_mode=vocab_mode or None,
                                   model_override=model or None,
                                   areas=area_tags or None,
                                   over_budget_policy=over_budget_policy or None,
                                   source_id=sid, tags=doc_tags or None)
        except SystemExit as e:
            raise HTTPException(409 if "budget" in str(e) else 400, str(e))
        return {"saved": len(saved), **result}

    async def _sync_sharepoint_source(name: str):
        """Fire-and-forget delta sync triggered by a change notification.
        Catches BaseException so a domain SystemExit can never leak a pooled
        connection with an open transaction (the pro-ci hang lesson)."""
        from . import sharepoint

        def work():
            settings = app.state.settings
            creds = sharepoint.credentials_from_env()
            with db.connection(settings) as c:
                s = next((x for x in db.sharepoint_sources(c) if x["name"] == name), None)
                if not s or not s["enabled"]:
                    return
                sharepoint.sync_source(c, settings, sharepoint.cfg_from_row(s, creds))

        try:
            await run_in_threadpool(work)
        except BaseException as e:  # noqa: BLE001 - background task must not crash the loop
            print(f"sharepoint notification sync failed for {name}: {e}", flush=True)

    @app.post("/sharepoint/notifications")
    async def sharepoint_notifications(request: Request):
        """Graph change notifications: validation handshake, then an immediate
        delta sync for every source whose clientState secret matches."""
        vt = request.query_params.get("validationToken")
        if vt is not None:
            return PlainTextResponse(vt, media_type="text/plain")
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "invalid notification body")
        triggered = []
        for notif in body.get("value", []):
            state = notif.get("clientState") or ""
            if not state:
                continue
            with conn() as c:
                row = c.execute(
                    "SELECT name FROM pro_sharepoint_sources WHERE client_state = %s",
                    (state,),
                ).fetchone()
            if row:
                triggered.append(row[0])
        for name in dict.fromkeys(triggered):
            asyncio.create_task(_sync_sharepoint_source(name))
        return Response(status_code=202)

    @app.post("/vocabularies")
    async def vocab_upload(file: UploadFile = File(...), name: str = Form(""),
                           mode: str = Form("open"), activate: str = Form("")):
        """Load a controlled vocabulary (CSV/TSV/XLSX/SKOS-Turtle/RDF) as a new
        version. Validation gates activation: errors reject, structural changes
        stage for approval, additive changes auto-activate (hybrid policy).
        activate=true/false overrides; the previous active version is superseded,
        never deleted."""
        import tempfile

        from . import vocab

        suffix = Path(file.filename or "vocab.csv").suffix or ".csv"
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(await file.read())
            tmp_path = tmp.name
        override = True if activate == "true" else False if activate == "false" else None
        try:
            with conn() as c:
                return vocab.load_vocabulary(
                    c, tmp_path, name=name or None, mode=mode, activate=override,
                    auto_additive=app.state.settings.vocab_auto_additive)
        finally:
            Path(tmp_path).unlink(missing_ok=True)

    @app.get("/vocabularies")
    def vocab_list(all: bool = False):
        from . import vocab

        with conn() as c:
            return vocab.list_versions(c) if all else vocab.active_vocabularies(c)

    @app.get("/vocabularies/{vocab_id}/validation")
    def vocab_validation(vocab_id: int):
        with conn() as c:
            row = c.execute(
                "SELECT passed, change_class, errors, warnings, created_at "
                "FROM pro_vocab_validations WHERE vocab_id = %s ORDER BY id DESC LIMIT 1",
                (vocab_id,),
            ).fetchone()
        if not row:
            raise HTTPException(404, "no validation report")
        return {"passed": row[0], "change_class": row[1], "errors": row[2],
                "warnings": row[3], "created_at": row[4].isoformat()}

    @app.get("/vocabularies/{vocab_id}/diff")
    def vocab_diff(vocab_id: int):
        from . import vocab

        with conn() as c:
            return vocab.version_diff(c, vocab_id)

    @app.get("/vocabularies/{vocab_id}/impact")
    def vocab_impact(vocab_id: int, budget: int | None = None):
        from . import vocab

        with conn() as c:
            return vocab.impact_analysis(c, vocab_id, budget_tokens=budget)

    @app.post("/vocabularies/{vocab_id}/approve")
    def vocab_approve(vocab_id: int):
        from . import vocab

        with conn() as c:
            return vocab.approve_version(c, vocab_id, actor="dashboard")

    @app.post("/vocabularies/{vocab_id}/reject")
    def vocab_reject(vocab_id: int):
        from . import vocab

        with conn() as c:
            return vocab.reject_version(c, vocab_id, actor="dashboard")

    @app.post("/vocabularies/rollback")
    def vocab_rollback(body: dict):
        from . import vocab

        name = body.get("name")
        if not name:
            raise HTTPException(400, "name required")
        with conn() as c:
            return vocab.rollback(c, name, actor="dashboard")

    @app.get("/vocabularies/{vocab_id}/canary")
    def vocab_canary(vocab_id: int):
        from . import vocab

        with conn() as c:
            return vocab.canary_report(c, vocab_id)

    @app.post("/vocabularies/mine")
    def vocab_mine(body: dict | None = None):
        from . import vocab

        body = body or {}
        with conn() as c:
            n = vocab.mine_proposals(c, vocab_name=body.get("name"),
                                     min_count=int(body.get("min_count", 3)))
        return {"proposals_created": n}

    @app.get("/vocabularies/proposals")
    def vocab_proposals(name: str = "", status: str = "pending"):
        from . import vocab

        with conn() as c:
            return vocab.list_proposals(c, vocab_name=name or None, status=status)

    @app.post("/vocabularies/proposals/{proposal_id}/approve")
    def vocab_proposal_approve(proposal_id: int):
        from . import vocab

        with conn() as c:
            return vocab.decide_proposal(c, proposal_id, True, actor="dashboard")

    @app.post("/vocabularies/proposals/{proposal_id}/reject")
    def vocab_proposal_reject(proposal_id: int):
        from . import vocab

        with conn() as c:
            return vocab.decide_proposal(c, proposal_id, False, actor="dashboard")

    @app.post("/vocabularies/{name}/apply-proposals")
    def vocab_apply(name: str):
        from . import vocab

        with conn() as c:
            return vocab.apply_proposals(c, name, actor="dashboard",
                                         auto_additive=app.state.settings.vocab_auto_additive)

    @app.post("/vocabularies/{vocab_id}/reingest")
    def vocab_reingest(vocab_id: int, body: dict | None = None):
        from . import vocab

        body = body or {}
        with conn() as c:
            return vocab.orchestrate_reingest(
                c, app.state.settings, vocab_id,
                budget_tokens=body.get("budget"), actor="dashboard",
                force_reextract=bool(body.get("force_reextract", False)))

    @app.get("/vocabularies/{name}/terms")
    def vocab_terms(name: str, q: str = "", limit: int = 50, offset: int = 0):
        from . import vocab

        with conn() as c:
            rows = vocab.search_terms(c, name, q, max(1, min(limit, 500)), max(0, offset))
        if rows is None:
            raise HTTPException(404, f"No active vocabulary '{name}'")
        return rows

    @app.post("/reference/graphs")
    async def reference_upload(file: UploadFile = File(...), name: str = Form("")):
        """Import a reference graph (CSV/TSV/Turtle/RDF/GraphML/JSON) into the
        separate reference layer — never mixed into extracted-fact search."""
        import tempfile

        from . import reference

        suffix = Path(file.filename or "graph.csv").suffix or ".csv"
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(await file.read())
            tmp_path = tmp.name
        try:
            with conn() as c:
                return reference.load_reference_graph(c, tmp_path, name=name or None)
        finally:
            Path(tmp_path).unlink(missing_ok=True)

    @app.get("/reference/graphs")
    def reference_list():
        from . import reference

        with conn() as c:
            return reference.list_graphs(c)

    @app.get("/reference/graphs/{name}/triples")
    def reference_triples(name: str, q: str = "", limit: int = 50, offset: int = 0):
        from . import reference

        with conn() as c:
            rows = reference.search_triples(c, name, q, max(1, min(limit, 500)), max(0, offset))
        if rows is None:
            raise HTTPException(404, f"No active reference graph '{name}'")
        return rows

    @app.get("/reference/graphs/{name}/entity/{term}")
    def reference_entity(name: str, term: str):
        from . import reference

        with conn() as c:
            rows = reference.entity_neighborhood(c, name, term)
        if rows is None:
            raise HTTPException(404, f"No active reference graph '{name}'")
        return rows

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
            try:
                sid = db.add_sharepoint_source(
                    c, body["name"], body.get("backend", "online"), body["site_url"],
                    body.get("drive_id", ""), body.get("library", ""), body.get("folder", ""),
                    vocab_name=body.get("vocab", ""), vocab_mode=body.get("vocab_mode", ""),
                    areas=body.get("areas"),
                    over_budget_policy=body.get("over_budget_policy", "stop"))
            except SystemExit as e:
                raise HTTPException(400, str(e))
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
                cfg = sharepoint.cfg_from_row(s, creds)
                results.append(sharepoint.sync_source(c, settings, cfg, full=full))
        return results

    @app.get("/runs/{run_id}/events")
    def run_ev(run_id: str):
        return events.run_events(app.state.settings, run_id)

    @app.get("/documents/{doc_id}/metrics")
    def doc_metrics(doc_id: str, request: Request):
        with conn() as c:
            _guard_doc(c, doc_id, request)
            return db.doc_metrics(c, doc_id)

    @app.get("/documents/{doc_id}/usage")
    def doc_usage(doc_id: str, request: Request):
        with conn() as c:
            _guard_doc(c, doc_id, request)
            return cost.doc_usage(c, doc_id)

    @app.get("/documents/{doc_id}/versions")
    def doc_versions(doc_id: str, request: Request):
        """Version lineage of the document's source: every ingested version,
        oldest first, with fact counts and supersession pointers."""
        with conn() as c:
            _guard_doc(c, doc_id, request)
            row = c.execute(
                "SELECT source_uri FROM pro_documents WHERE id = %s", (doc_id,)
            ).fetchone()
            if not row:
                raise HTTPException(404, "No document")
            uri = row[0]
            where = "WHERE source_uri = %s" if uri else "WHERE id = %s"
            rows = c.execute(
                "SELECT id, version, sha256, title, ingested_at, superseded_by, "
                "source_modified, "
                "(SELECT count(*) FROM pro_facts f WHERE f.doc_id = d.id "
                " AND f.status <> 'rejected') AS facts "
                f"FROM pro_documents d {where} ORDER BY version, ingested_at",
                (uri or doc_id,),
            ).fetchall()
        return {
            "source_uri": uri,
            "versions": [
                {"id": i, "version": v, "sha256": s, "title": t,
                 "ingested_at": at.isoformat(), "superseded_by": sb,
                 "source_modified": sm.isoformat() if sm else None, "facts": fc}
                for i, v, s, t, at, sb, sm, fc in rows
            ],
        }

    @app.get("/usage")
    def usage_top(request: Request, limit: int = 50):
        with conn() as c:
            return cost.top_usage(c, limit, show_sensitive=_sensitive_ok(request))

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

    @app.get("/metrics/daily")
    def metrics_daily(days: int = 30):
        from . import daily

        with conn() as c:
            rows = daily.daily_series(c, days)
            stamp = c.execute("SELECT now()").fetchone()[0]
        return {"days": rows, "generated_at": stamp.isoformat()}

    @app.get("/metrics/daily/export")
    def metrics_daily_export(days: int = 30, format: str = "csv"):
        from . import daily

        with conn() as c:
            rows = daily.daily_series(c, days)
        if format == "json":
            return Response(
                json.dumps(rows, indent=2), media_type="application/json",
                headers={"Content-Disposition": "attachment; filename=docgraph-daily.json"},
            )
        return Response(
            daily.export_csv(rows), media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=docgraph-daily.csv"},
        )

    @app.get("/reports/weekly")
    def reports_weekly(weeks: int = 12):
        from . import daily

        with conn() as c:
            return daily.weekly_series(c, weeks)

    @app.get("/reports/weekly/export")
    def reports_weekly_export(weeks: int = 12, format: str = "csv"):
        from . import daily

        with conn() as c:
            data = daily.weekly_series(c, weeks)
        if format == "json":
            return Response(
                json.dumps(data, indent=2), media_type="application/json",
                headers={"Content-Disposition": "attachment; filename=docgraph-weekly.json"},
            )
        return Response(
            daily.export_weekly_csv(data["weeks"]), media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=docgraph-weekly.csv"},
        )

    @app.get("/metrics/coverage")
    def metrics_coverage():
        """Learning & graph totals not tied to a single day — completes the
        metrics surface so nothing is CLI-only."""
        with conn() as c:
            fb = dict(c.execute(
                "SELECT verdict, count(*) FROM pro_feedback GROUP BY verdict"
            ).fetchall())
            corr = c.execute("SELECT count(*) FROM pro_corroboration").fetchone()[0]
            inf = c.execute("SELECT count(*) FROM pro_inferred").fetchone()[0]
            n, acc = c.execute(
                "SELECT coalesce(sum(n), 0), coalesce(sum(n * accept_rate), 0) "
                "FROM pro_conf_calibration"
            ).fetchone()
            top = analytics.pagerank(c, top=3)
        return {
            "feedback": fb, "corroboration_links": corr, "inferred_edges": inf,
            "calibration": {"n": int(n), "accept_rate": round(acc / n, 4) if n else None},
            "pagerank_top": top,
        }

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
    def review_queue(request: Request, limit: int = 50, impact: bool = False,
                     strategy: str = "confidence"):
        with conn() as c:
            return improve.review_queue(c, limit, impact=impact, strategy=strategy,
                                        show_sensitive=_sensitive_ok(request))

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
            return improve.improve_cycle(c, settings=app.state.settings)

    @app.get("/profiles")
    def profiles_list(history: bool = False):
        from . import profiles

        with conn() as c:
            return profiles.list_profiles(c, include_history=history)

    @app.get("/profiles/trials")
    def profiles_trials(limit: int = 50):
        from . import profiles

        with conn() as c:
            return profiles.list_trials(c, limit=limit)

    @app.post("/admin/profiles/{profile_id}/pin")
    def profile_pin(profile_id: int, body: dict | None = None):
        from . import profiles

        body = body or {}
        with conn() as c:
            return profiles.set_pinned(c, profile_id, bool(body.get("pinned", True)),
                                       actor="api")

    @app.post("/admin/profiles/learn")
    def profiles_learn(body: dict | None = None):
        from . import profiles, runtime_config

        body = body or {}
        with conn() as c:
            cfg = runtime_config.get_config(c)
            min_sample = int(body.get("min_sample") or cfg.get("profiles.min_sample") or 8)
            auto_apply = body.get("auto_apply")
            if auto_apply is None:
                auto_apply = cfg.get("profiles.auto_apply")
                auto_apply = True if auto_apply is None else auto_apply
            return profiles.learn_profiles(c, min_sample=min_sample,
                                           auto_apply=auto_apply, actor="api")

    @app.post("/admin/profiles/explore")
    def profiles_explore(body: dict | None = None):
        from . import profiles, runtime_config

        body = body or {}
        with conn() as c:
            cfg = runtime_config.get_config(c)
            budget = int(body.get("budget_tokens") or cfg.get("profiles.explore_budget")
                         or 200000)
            auto_apply = body.get("auto_apply")
            if auto_apply is None:
                auto_apply = cfg.get("profiles.auto_apply")
                auto_apply = True if auto_apply is None else auto_apply
            return profiles.explore(c, app.state.settings, budget_tokens=budget,
                                    auto_apply=auto_apply, actor="api")

    @app.get("/areas")
    def areas_list():
        from . import areas

        with conn() as c:
            return areas.list_areas(c)

    @app.get("/areas/usage")
    def areas_usage(periods: int = 6, format: str = "json"):
        import csv
        import io

        from . import areas

        with conn() as c:
            data = areas.area_usage(c, periods=periods)
        if format == "csv":
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["area", "period_start", "tokens", "docs", "budget_tokens", "state"])
            for a in data["areas"]:
                for h in a["history"]:
                    w.writerow([a["name"], h["period_start"], h["tokens"], h["docs"],
                                a["budget_tokens"] or "", a["state"]])
            w.writerow(["unattributed", "last 30 days", data["unattributed_tokens_30d"], "", "", ""])
            return Response(buf.getvalue(), media_type="text/csv",
                            headers={"Content-Disposition": "attachment; filename=area-usage.csv"})
        return data

    @app.post("/admin/areas")
    def areas_set(body: dict):
        from . import areas

        with conn() as c:
            try:
                return areas.create_area(
                    c, body.get("name", ""),
                    budget_tokens=body.get("budget_tokens"),
                    period=body.get("budget_period", "monthly"),
                    warn_pct=int(body.get("warn_pct", 80)),
                    description=body.get("description", ""), actor="api")
            except SystemExit as e:
                raise HTTPException(400, str(e))

    @app.get("/sources")
    def sources_list():
        from . import sources

        with conn() as c:
            return sources.list_sources(c)

    @app.get("/sources/usage")
    def sources_usage(periods: int = 6):
        from . import sources

        with conn() as c:
            return sources.source_usage(c, periods=periods)

    @app.post("/sources")
    def sources_set(body: dict):
        from . import sources

        with conn() as c:
            try:
                return sources.register(
                    c, body.get("name", ""), kind=body.get("kind", "folder"),
                    path=body.get("path", ""), tags=body.get("tags"),
                    area_tags=body.get("areas"), budget_tokens=body.get("budget_tokens"),
                    period=body.get("budget_period", "monthly"),
                    warn_pct=int(body.get("warn_pct", 80)),
                    policy=body.get("over_budget_policy", "stop"),
                    vocab_name=body.get("vocab") or None,
                    vocab_mode=body.get("vocab_mode") or None,
                    model_override=body.get("model") or None,
                    mode=body.get("mode"), sensitive=body.get("sensitive"),
                    freq=body.get("schedule_freq"), minutes=body.get("schedule_minutes"),
                    at_time=body.get("schedule_time"), weekday=body.get("schedule_weekday"),
                    retention_days=body.get("retention_days"), owner=body.get("owner"),
                    allowed_formats=body.get("allowed_formats"), actor="api")
            except SystemExit as e:
                raise HTTPException(400, str(e))

    @app.delete("/sources/{source_id}")
    def sources_delete(source_id: int):
        from . import sources

        with conn() as c:
            try:
                return sources.delete_source(c, source_id, actor="api")
            except SystemExit as e:
                raise HTTPException(404, str(e))

    @app.post("/sources/{source_id}/sync")
    def sources_sync(source_id: int, full: bool = False):
        from . import queue, sharepoint, sources

        settings = app.state.settings
        with conn() as c:
            src = sources.get_source(c, source_id=source_id)
            if not src:
                raise HTTPException(404, "no such source")
            try:
                if src["kind"] == "sharepoint":
                    row = next((s for s in db.sharepoint_sources(c)
                                if s["id"] == src["sharepoint_source_id"]), None)
                    if not row:
                        raise HTTPException(404, "SharePoint connection missing")
                    creds = sharepoint.credentials_from_env()
                    return sharepoint.sync_source(
                        c, settings, sharepoint.cfg_from_row(row, creds), full=full)
                if not src["path"]:
                    raise HTTPException(400, "source has no path to enqueue")
                return queue.enqueue([src["path"]], settings, recursive=True,
                                     label=f"source:{src['name']}", source_id=source_id,
                                     priority=(sources.REALTIME_PRIORITY
                                               if src["mode"] == "realtime" else 0))
            except SystemExit as e:
                raise HTTPException(409 if "budget" in str(e) else 400, str(e))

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
    def doc_graph(doc_id: str, request: Request):
        with conn() as c:
            _guard_doc(c, doc_id, request)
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
