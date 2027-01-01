# SPDX-License-Identifier: AGPL-3.0-or-later
"""DocGraph Pro CLI. Also mounted as `docgraph pro` via the core plugin entry point.

Heavy imports live inside commands so `docgraph --help` stays instant.
"""

import json as jsonlib
from dataclasses import replace
from typing import Optional

import typer
from rich import print
from rich.console import Console
from rich.progress import Progress

from .config import Settings

app = typer.Typer(
    help="DocGraph Pro: Postgres + pgvector, hybrid search, append-only governance, analytics.",
    no_args_is_help=True,
)


@app.callback()
def main(
    ctx: typer.Context,
    dsn: Optional[str] = typer.Option(None, "--dsn", help="Postgres DSN (or DOCGRAPH_PRO_DSN)"),
):
    settings = Settings.from_env()
    ctx.obj = replace(settings, dsn=dsn) if dsn else settings


def _settings(ctx: typer.Context) -> Settings:
    return ctx.obj or Settings.from_env()


@app.command()
def migrate(
    ctx: typer.Context,
    dim: Optional[int] = typer.Option(None, "--dim", help="Vector dimension; default: probe embedder"),
):
    """Create/upgrade the Pro schema (idempotent)."""
    from . import db
    from .embeddings import probe_dim

    settings = _settings(ctx)
    with db.connection(settings) as conn:
        chosen = dim or db.stored_dim(conn) or probe_dim(settings)
        db.migrate(conn, chosen)
    print(f"[green]Pro store ready[/] (vector dim {chosen}) at {settings.dsn}")


@app.command()
def ingest(
    ctx: typer.Context,
    paths: list[str] = typer.Argument(..., help="Files or directories"),
    recursive: bool = typer.Option(False, "--recursive", "-r"),
    force: bool = typer.Option(False, "--force", help="Re-ingest even if sha256 unchanged"),
    concurrency: Optional[int] = typer.Option(None, "--concurrency", "-c"),
    llm_only: bool = typer.Option(False, "--llm-only", help="Skip the regex tier; LLM for every doc"),
    vocab: Optional[str] = typer.Option(None, "--vocab", help="Bind a controlled vocabulary by name"),
    vocab_mode: Optional[str] = typer.Option(None, "--vocab-mode", help="open | closed"),
    model: Optional[str] = typer.Option(None, "--model", help="Model override for this run (registry id or model id)"),
    area: Optional[list[str]] = typer.Option(None, "--area", help="Business-area tag (repeatable)"),
    over_budget: Optional[str] = typer.Option(None, "--over-budget", help="stop | warn when over budget"),
    source: Optional[str] = typer.Option(None, "--source", help="Registered data source name"),
    tag: Optional[list[str]] = typer.Option(None, "--tag", help="Free-form label (repeatable)"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Parallel, incremental ingestion with cached embeddings (regex tier first)."""
    from . import db, sources
    from .events import EventEmitter
    from .pipeline import ingest_paths

    settings = _settings(ctx)
    sid = None
    if source:
        with db.connection(settings) as conn:
            s = sources.get_source(conn, name=source)
        if not s:
            raise SystemExit(f"no source '{source}'")
        sid = s["id"]
    if concurrency:
        settings = replace(settings, concurrency=concurrency)
    if llm_only:
        settings = replace(settings, tiered=False)
    events = EventEmitter(settings)
    console = Console()
    with Progress(console=console, disable=as_json) as prog:
        task = prog.add_task("ingest", total=None)

        def cb(stage, done, total):
            prog.update(task, description=stage, completed=done, total=total or None)

        reports = ingest_paths(paths, settings, force=force, recursive=recursive,
                               progress=cb, events=events,
                               vocab_name=vocab, vocab_mode=vocab_mode, model_override=model,
                               areas=area, over_budget_policy=over_budget,
                               source_id=sid, tags=tag)
    if as_json:
        print(jsonlib.dumps({"run_id": events.run_id,
                             "reports": [vars(r) for r in reports]}, indent=2, default=str))
        return
    print(f"[dim]run {events.run_id} — watch live: docgraph pro serve-api → /dashboard[/]")
    for r in reports:
        if r.status == "ingested":
            print(f"[bold]{r.doc_id}[/] {r.path}: {r.facts} facts ({r.seconds}s"
                  + (f", {r.tokens:,} tokens" if r.tokens else "") + ")")
        elif r.status == "skipped":
            print(f"[dim]{r.path}: skipped — {r.reason}[/]")
        else:
            print(f"[red]{r.path}: failed — {r.reason}[/]")
        for e in r.errors:
            print(f"[yellow]  chunk error: {e}[/]")
    total = sum(r.facts for r in reports)
    print(f"{len(reports)} file(s), {total} fact(s)")


@app.command()
def search(
    ctx: typer.Context,
    query: str,
    as_of: Optional[str] = typer.Option(None, "--as-of"),
    known_at: Optional[str] = typer.Option(None, "--known-at"),
    limit: int = typer.Option(10, "--limit", "-n"),
    mode: str = typer.Option("hybrid", "--mode", help="hybrid | text | vector"),
    min_confidence: float = typer.Option(0.0, "--min-confidence"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Hybrid BM25 + vector search with temporal filters."""
    from . import db, search as s
    from .embeddings import get_embedder

    settings = _settings(ctx)
    with db.connection(settings) as conn:
        hits = s.search(conn, query, settings, get_embedder(settings),
                        as_of=as_of, known_at=known_at, limit=limit, mode=mode)
    hits = [h for h in hits if h.confidence >= min_confidence]
    if as_json:
        print(jsonlib.dumps([h.as_dict() for h in hits], indent=2))
        return
    for h in hits:
        print(f"[bold]{h.subject}[/] —{h.predicate}→ {h.object}  "
              f"[dim](score {h.score:.4f}, conf {h.confidence:.2f}, {h.doc_id}, "
              f"valid {h.valid_from or '…'}→{h.valid_to or '…'})[/]")
        print(f"    evidence: {h.evidence[:120]}")
    print(f"{len(hits)} hit(s)")


@app.command()
def correct(
    ctx: typer.Context,
    fact_id: int,
    subject: Optional[str] = typer.Option(None, "--subject"),
    predicate: Optional[str] = typer.Option(None, "--predicate"),
    object: Optional[str] = typer.Option(None, "--object"),
    valid_from: Optional[str] = typer.Option(None, "--valid-from"),
    valid_to: Optional[str] = typer.Option(None, "--valid-to"),
    reason: str = typer.Option("", "--reason"),
):
    """Append a corrected fact version; history is never mutated."""
    from . import db, history

    with db.connection(_settings(ctx)) as conn:
        new = history.correct_fact(
            conn, fact_id, subject=subject, predicate=predicate, object=object,
            valid_from=valid_from, valid_to=valid_to, reason=reason,
        )
    print(f"Fact {fact_id} superseded by [bold]{new}[/] (append-only)")


@app.command()
def review(
    ctx: typer.Context,
    fact_id: int,
    accept: bool = typer.Option(False, "--accept"),
    reject: bool = typer.Option(False, "--reject"),
    reason: str = typer.Option("", "--reason"),
):
    """Accept or reject a fact (append-only review)."""
    from . import db, history

    if accept == reject:
        raise SystemExit("Choose exactly one of --accept / --reject")
    action = "accepted" if accept else "rejected"
    with db.connection(_settings(ctx)) as conn:
        history.review_fact(conn, fact_id, action, reason)
    print(f"Fact {fact_id}: {action} recorded")


@app.command()
def history(
    ctx: typer.Context,
    term: Optional[str] = typer.Argument(None),
    fact_id: Optional[int] = typer.Option(None, "--fact-id"),
    known_at: Optional[str] = typer.Option(None, "--known-at"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Full version history by term or fact id, including superseded rows."""
    from . import db, history as h

    if fact_id is None and not term:
        raise SystemExit("Provide a term or --fact-id")
    with db.connection(_settings(ctx)) as conn:
        rows = h.fact_history(conn, fact_id) if fact_id is not None else h.term_history(conn, term, known_at)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for r in rows:
        print(f"[bold]#{r['id']}[/] {r['subject']} —{r['predicate']}→ {r['object']}  "
              f"[dim]({r['status']}, recorded {r['recorded_at']}, "
              f"valid {r['valid_from'] or '…'}→{r['valid_to'] or '…'})[/]")
        if r.get("supersedes"):
            print(f"    supersedes #{r['supersedes']}")
        for rv in r.get("reviews", []):
            print(f"    review: {rv['action']} by {rv['reviewer']} at {rv['at']}")
    print(f"{len(rows)} version(s)")


@app.command()
def entities(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")):
    """List resolved entities and aliases."""
    from . import db

    with db.connection(_settings(ctx)) as conn:
        rows = conn.execute(
            "SELECT e.id, e.canonical, e.type, array_agg(a.alias ORDER BY a.alias) "
            "FROM pro_entities e LEFT JOIN pro_aliases a ON a.entity_id = e.id "
            "GROUP BY e.id ORDER BY e.canonical"
        ).fetchall()
    data = [{"id": i, "canonical": n, "type": t, "aliases": al or []} for i, n, t, al in rows]
    if as_json:
        print(jsonlib.dumps(data, indent=2))
        return
    for d in data:
        print(f"[bold]{d['canonical']}[/] ({d['type']}) aliases: {', '.join(d['aliases'])}")
    print(f"{len(data)} entity(s)")


@app.command()
def merge(ctx: typer.Context, src: str, dst: str):
    """Merge entity src into dst (aliases re-pointed; facts untouched)."""
    from . import db, resolve

    with db.connection(_settings(ctx)) as conn:
        resolve.merge_entities(conn, src, dst)
        conn.commit()
    print(f"Merged '{src}' into '{dst}'")


@app.command()
def aliases(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")):
    """Pending alias reviews (borderline entity matches awaiting approval)."""
    from . import db, resolve

    with db.connection(_settings(ctx)) as conn:
        rows = resolve.pending_aliases(conn)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for r in rows:
        print(f"{r['alias']}  →  candidate: {r['candidate']}  ({r['created_at']})")
    print(f"{len(rows)} pending review(s)")


@app.command(name="alias-approve")
def alias_approve(ctx: typer.Context, alias: str):
    """Approve a pending alias: merge its entity into the candidate."""
    from . import db, resolve

    with db.connection(_settings(ctx)) as conn:
        resolve.approve_alias(conn, alias)
        conn.commit()
    print(f"Approved alias '{alias}'")


@app.command(name="alias-reject")
def alias_reject(ctx: typer.Context, alias: str):
    """Reject a pending alias (entities stay separate)."""
    from . import db, resolve

    with db.connection(_settings(ctx)) as conn:
        resolve.reject_alias(conn, alias)
        conn.commit()
    print(f"Rejected alias '{alias}'")


@app.command()
def analytics(
    ctx: typer.Context,
    algo: str = typer.Argument(..., help="pagerank | communities | paths | neighbors"),
    source: Optional[str] = typer.Option(None, "--source"),
    target: Optional[str] = typer.Option(None, "--target"),
    entity: Optional[str] = typer.Option(None, "--entity"),
    depth: int = typer.Option(1, "--depth"),
    top: int = typer.Option(20, "--top"),
    as_of: Optional[str] = typer.Option(None, "--as-of"),
    known_at: Optional[str] = typer.Option(None, "--known-at"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Graph analytics over the temporally-visible graph."""
    from . import analytics as a, db

    with db.connection(_settings(ctx)) as conn:
        if algo == "pagerank":
            data = a.pagerank(conn, as_of, known_at, top)
        elif algo == "communities":
            data = a.communities(conn, as_of, known_at)
        elif algo == "paths":
            if not source or not target:
                raise SystemExit("paths needs --source and --target")
            data = a.paths(conn, source, target, as_of, known_at)
        elif algo == "neighbors":
            if not entity:
                raise SystemExit("neighbors needs --entity")
            data = a.neighbors(conn, entity, depth, as_of, known_at)
        else:
            raise SystemExit(f"Unknown algo: {algo}")
    if as_json:
        print(jsonlib.dumps(data, indent=2))
        return
    if algo == "pagerank":
        for d in data:
            print(f"{d['pagerank']:.6f}  {d['entity']} (degree {d['degree']})")
    elif algo == "communities":
        for d in data:
            print(f"community {d['community']} ({d['size']}): {', '.join(d['members'][:12])}")
    else:
        print(jsonlib.dumps(data, indent=2))


@app.command()
def export(
    ctx: typer.Context,
    out: str = typer.Argument("graph.json"),
    fmt: str = typer.Option("json", "--format", help="json | graphml"),
    as_of: Optional[str] = typer.Option(None, "--as-of"),
    known_at: Optional[str] = typer.Option(None, "--known-at"),
):
    """Export the visible graph to JSON or GraphML."""
    from . import analytics as a, db

    with db.connection(_settings(ctx)) as conn:
        n = (a.export_json if fmt == "json" else a.export_graphml)(conn, out, as_of, known_at)
    print(f"Wrote {out} ({n} edges)")


@app.command(name="serve-api")
def serve_api(
    ctx: typer.Context,
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8000, "--port"),
):
    """Serve the REST API (FastAPI/uvicorn)."""
    import uvicorn

    from .api import create_app

    uvicorn.run(create_app(_settings(ctx)), host=host, port=port)


@app.command(name="serve-mcp")
def serve_mcp(ctx: typer.Context):
    """Serve extended Pro tools to AI agents over MCP (stdio)."""
    from .mcp_ext import build_server

    build_server(_settings(ctx)).run()


@app.command()
def audit(ctx: typer.Context, limit: int = typer.Option(50, "--limit"),
          as_json: bool = typer.Option(False, "--json")):
    """Recent governance actions."""
    from . import db, history

    with db.connection(_settings(ctx)) as conn:
        rows = history.audit_log(conn, limit)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for r in rows:
        print(f"{r['at']}  {r['actor']}  {r['action']}  {jsonlib.dumps(r['detail'])}")


@app.command()
def reindex(
    ctx: typer.Context,
    dim: Optional[int] = typer.Option(None, "--dim", help="New vector dimension; default: probe embedder"),
):
    """Rebuild the ANN vector index with the active embedder (e.g. after a model switch)."""
    from . import db
    from .embeddings import embed_cached, get_embedder, probe_dim, text_sha

    settings = _settings(ctx)
    emb = get_embedder(settings)
    with db.connection(settings) as conn:
        chosen = dim or probe_dim(settings, emb)
        db.reindex(conn, chosen)
        rows = conn.execute(
            "SELECT id, subject, predicate, object FROM pro_facts WHERE status <> 'rejected'"
        ).fetchall()
        texts = [f"{s} {p} {o}" for _, s, p, o in rows]
        vecs = embed_cached(conn, emb, texts, settings.embed_batch)
        conn.executemany(
            "INSERT INTO pro_fact_vectors(fact_id, vec) VALUES (%s,%s)",
            [(fid, db.vec_literal(vecs[text_sha(t)])) for (fid, _, _, _), t in zip(rows, texts)],
        )
        conn.commit()
    print(f"Reindexed {len(rows)} fact(s) at dim {chosen}")


@app.command()
def enqueue(
    ctx: typer.Context,
    paths: list[str] = typer.Argument(..., help="Files or directories to queue"),
    recursive: bool = typer.Option(False, "--recursive", "-r"),
    force: bool = typer.Option(False, "--force", help="Queue even if sha256 already ingested"),
    label: Optional[str] = typer.Option(None, "--label"),
    priority: int = typer.Option(0, "--priority"),
    vocab: Optional[str] = typer.Option(None, "--vocab", help="Bind a controlled vocabulary by name"),
    vocab_mode: Optional[str] = typer.Option(None, "--vocab-mode", help="open | closed"),
    model: Optional[str] = typer.Option(None, "--model", help="Model override for this job"),
    area: Optional[list[str]] = typer.Option(None, "--area", help="Business-area tag (repeatable)"),
    over_budget: Optional[str] = typer.Option(None, "--over-budget", help="stop | warn when over budget"),
    source: Optional[str] = typer.Option(None, "--source", help="Registered data source name"),
    tag: Optional[list[str]] = typer.Option(None, "--tag", help="Free-form label (repeatable)"),
):
    """Fast scan into the durable work queue (no LLM); workers do the extraction."""
    from . import db, sources
    from .queue import enqueue as enq

    settings = _settings(ctx)
    sid = None
    if source:
        with db.connection(settings) as conn:
            s = sources.get_source(conn, name=source)
        if not s:
            raise SystemExit(f"no source '{source}'")
        sid = s["id"]
    r = enq(paths, settings, recursive=recursive, force=force,
            label=label, priority=priority, vocab_name=vocab, vocab_mode=vocab_mode,
            model_override=model, areas=area, over_budget_policy=over_budget,
            source_id=sid, tags=tag)
    print(f"[bold]job {r['job_id']}[/]: {r['enqueued']} queued "
          f"({r['duplicates']} duplicate, {r['already_ingested']} already ingested, "
          f"{r['scanned']} scanned)")
    print("[dim]watch live: /dashboard · start workers: docgraph pro worker[/]")


@app.command()
def worker(
    ctx: typer.Context,
    batch: int = typer.Option(16, "--batch", help="Items claimed per cycle"),
    concurrency: Optional[int] = typer.Option(None, "--concurrency", "-c"),
    worker_id: Optional[str] = typer.Option(None, "--id"),
    once: bool = typer.Option(False, "--once", help="Process one batch and exit"),
    poll: float = typer.Option(1.0, "--poll"),
    idle_exit: int = typer.Option(0, "--idle-exit", help="Exit after N empty polls (0=forever)"),
):
    """Run a queue worker. Scale out by running more workers (processes/containers)."""
    from .worker import run_worker

    settings = _settings(ctx)
    if concurrency:
        settings = replace(settings, concurrency=concurrency)
    print(f"[dim]worker starting · concurrency {settings.concurrency} · batch {batch}[/]")
    try:
        r = run_worker(settings, worker_id=worker_id, batch=batch, once=once,
                       poll=poll, idle_exit=idle_exit)
    except KeyboardInterrupt:
        print("worker stopped")
        return
    print(f"worker {r['worker_id']}: {r['processed']} done, {r['failed']} failed")


@app.command()
def queue(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")):
    """Queue depth, throughput, active workers and recent jobs."""
    from .queue import stats

    s = stats(_settings(ctx))
    if as_json:
        print(jsonlib.dumps(s, indent=2))
        return
    q = s["queue"]
    print(f"queue: {q.get('queued', 0)} queued · {q.get('claimed', 0)} claimed · "
          f"{q.get('done', 0)} done · {q.get('dead', 0)} dead · "
          f"{s['done_per_min']} done/min")
    for w in s["workers"]:
        print(f"  worker {w['id']} ({w['model']}, c={w['concurrency']}): "
              f"{w['processed']} done, {w['failed']} failed, beat {w['last_beat'][11:19]}")
    for j in s["jobs"]:
        state = "finished" if j["finished_at"] else "running"
        print(f"  job {j['job_id']} [{state}] {j['done']}/{j['total']} done, "
              f"{j['dead']} dead — {j['label']}")


@app.command()
def corpus(
    count: int = typer.Option(300, "--count"),
    out: str = typer.Option("benchmarks/corpus/medical", "--out"),
):
    """Fetch real open-access medical papers (Europe PMC) as a benchmark corpus."""
    import sys

    from .corpus import main as corpus_main

    sys.argv = ["corpus", "--count", str(count), "--out", out]
    corpus_main()


@app.command()
def refine(
    ctx: typer.Context,
    doc_id: str = typer.Argument(..., help="Document id, e.g. doc:abc123"),
    methods: str = typer.Option("standard,fine,verify", "--methods"),
    min_votes: int = typer.Option(2, "--min-votes"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Re-process a document with multiple methods to raise accuracy (append-only)."""
    from . import db
    from .events import EventEmitter
    from .refine import refine_document

    settings = _settings(ctx)
    em = EventEmitter(settings)
    with db.connection(settings) as conn:
        report = refine_document(
            conn, settings, doc_id,
            methods=tuple(m.strip() for m in methods.split(",") if m.strip()),
            min_votes=min_votes,
            emit=lambda stage, d=None, p=None, **kw: em.emit(stage, d, p, **kw),
        )
    if as_json:
        print(jsonlib.dumps(report, indent=2, default=str))
        return
    m = report["metrics"]
    print(f"[bold]{doc_id}[/] refined ({', '.join(report['methods'])})")
    print(f"  confirmed {report['confirmed']} · rejected {report['rejected']} · "
          f"added {report['added']} → {report['facts_final']} facts")
    print(f"  gate rate {m['gate_rate']:.2f} · mean conf {m['mean_conf']:.2f} · "
          f"anchor {m['anchor_strength']:.2f}"
          + (f" · verified {m['verified_rate']:.2f}" if m['verified_rate'] is not None else ""))


@app.command()
def metrics(
    ctx: typer.Context,
    doc_id: str = typer.Argument(...),
    as_json: bool = typer.Option(False, "--json"),
):
    """Per-document accuracy metrics history (ingest + refinements)."""
    from . import db

    with db.connection(_settings(ctx)) as conn:
        rows = db.doc_metrics(conn, doc_id)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    if not rows:
        print("No metrics recorded for this document yet.")
        return
    for r in rows:
        print(f"[{r['kind']:7s}] {r['at']}  proposed {r['proposed']} kept {r['kept']} "
              f"gate {r['gate_rate']:.2f} conf {r['mean_conf']:.2f} "
              f"anchor {r['anchor_strength']:.2f}"
              + (f" verified {r['verified_rate']:.2f}" if r['verified_rate'] is not None else "")
              + f" facts {r['facts_final']} ({', '.join(r['methods'])})")


@app.command()
def usage(
    ctx: typer.Context,
    doc_id: Optional[str] = typer.Argument(None, help="Document id; omit for the top-cost ranking"),
    limit: int = typer.Option(20, "--limit", help="Rows in the top-cost ranking"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Per-document token cost: whole pipeline and per-step breakdown."""
    from . import cost, db

    with db.connection(_settings(ctx)) as conn:
        data = cost.doc_usage(conn, doc_id) if doc_id else cost.top_usage(conn, limit)
    if as_json:
        print(jsonlib.dumps(data, indent=2))
        return
    if doc_id:
        if not data["steps"]:
            print("No token usage recorded for this document yet.")
            return
        print(f"[bold]{doc_id}[/] — {data['total_tokens']:,} tokens "
              f"({data['prompt_tokens']:,} prompt + {data['completion_tokens']:,} completion) "
              f"· {data['calls']} calls")
        for s in data["steps"]:
            print(f"  {s['step']:16s} {s['total_tokens']:>10,} tokens · "
                  f"{s['calls']:>4} calls · {s['model'] or 'unknown model'}")
    else:
        if not data:
            print("No token usage recorded yet.")
            return
        for r in data:
            print(f"[bold]{r['doc_id']}[/] {r['title'] or r['path'] or ''}")
            print(f"  {r['total_tokens']:,} tokens ({r['prompt_tokens']:,} prompt + "
                  f"{r['completion_tokens']:,} completion) · {r['calls']} calls")


@app.command()
def versions(ctx: typer.Context, doc_id: str,
             as_json: bool = typer.Option(False, "--json")):
    """Version lineage of a document's source — every ingested version, oldest
    first. Updates at the same source supersede prior versions' facts; past
    states stay queryable via --as-of / --known-at."""
    from . import db

    with db.connection(_settings(ctx)) as conn:
        row = conn.execute(
            "SELECT source_uri FROM pro_documents WHERE id = %s", (doc_id,)
        ).fetchone()
        if not row:
            raise typer.BadParameter(f"no document '{doc_id}'")
        uri = row[0]
        where = "WHERE source_uri = %s" if uri else "WHERE id = %s"
        rows = conn.execute(
            "SELECT id, version, title, ingested_at, superseded_by, "
            "(SELECT count(*) FROM pro_facts f WHERE f.doc_id = d.id "
            " AND f.status <> 'rejected') AS facts "
            f"FROM pro_documents d {where} ORDER BY version, ingested_at",
            (uri or doc_id,),
        ).fetchall()
    if as_json:
        print(jsonlib.dumps([
            {"id": i, "version": v, "title": t, "ingested_at": at.isoformat(),
             "superseded_by": sb, "facts": fc}
            for i, v, t, at, sb, fc in rows
        ], indent=2))
        return
    print(f"source: {uri or '(none — content-addressed only)'}")
    for i, v, t, at, sb, fc in rows:
        mark = f" [superseded by {sb}]" if sb else ""
        print(f"  v{v} {i} {t or ''} — {fc} facts, ingested {at:%Y-%m-%d %H:%M}{mark}")


@app.command()
def prune(
    ctx: typer.Context,
    queue_days: int = typer.Option(180, "--queue-days", help="Archive done queue rows older than this"),
    dry_run: bool = typer.Option(False, "--dry-run"),
):
    """Retention: drop expired monthly partitions, archive finished queue rows."""
    from . import db, lifecycle

    with db.connection(_settings(ctx)) as conn:
        for table, days in lifecycle.RETENTION_DAYS.items():
            if lifecycle.is_partitioned(conn, table):
                if not dry_run:
                    lifecycle.ensure_partitions(conn, table)  # stay ahead of inserts
                dropped = lifecycle.prune_partitions(conn, table, days, dry_run)
                print(f"{table}: {'would drop' if dry_run else 'dropped'} "
                      f"{len(dropped)} partition(s) older than {days}d")
            else:
                print(f"[dim]{table}: not partitioned — run "
                      f"pro/scripts/partition_large_tables.py at provisioning[/]")
        n = lifecycle.archive_queue(conn, queue_days, dry_run)
        print(f"queue: {'would archive' if dry_run else 'archived'} {n} done row(s) "
              f"older than {queue_days}d")


@app.command()
def reprocessed(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")):
    """Documents re-processed for accuracy (tier-1 escalations and refinements)."""
    from . import db

    with db.connection(_settings(ctx)) as conn:
        rows = db.reprocessed_docs(conn)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    if not rows:
        print("No documents re-processed yet.")
        return
    for r in rows:
        b, a = r["before"], r["after"]
        delta = ""
        if b:
            delta = (f" | before gate {b['gate_rate']:.2f}/conf {b['mean_conf']:.2f}"
                     f" → after gate {a['gate_rate']:.2f}/conf {a['mean_conf']:.2f}")
        why = r["reason"] or ("refinement" if r["kind"] == "refine" else "escalated to LLM")
        print(f"[bold]{r['doc_id']}[/] {r['title'] or r['path']}")
        print(f"  {r['kind']} · tier {r['extraction_tier']}"
              + (f" · tier1 score {r['tier1_score']:.2f}" if r['tier1_score'] is not None else "")
              + f" · {why}{delta}")


@app.command()
def contradictions(ctx: typer.Context, all: bool = typer.Option(False, "--all"),
                   as_json: bool = typer.Option(False, "--json")):
    """Detected fact contradictions (same subject+predicate, conflicting objects)."""
    from . import db

    with db.connection(_settings(ctx)) as conn:
        rows = db.contradictions_list(conn, open_only=not all)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for r in rows:
        state = "resolved" if r["resolved_at"] else "open"
        print(f"[bold]#{r['id']}[/] [{state}] {r['subject']} —{r['predicate']}→ "
              f"{r['object_a']}  vs  {r['object_b']}  (facts {r['fact_a']}/{r['fact_b']})")
    print(f"{len(rows)} contradiction(s)")


@app.command()
def corroboration(ctx: typer.Context, limit: int = typer.Option(50, "--limit"),
                  learn: bool = typer.Option(False, "--learn",
                      help="Run cross-document corroboration detection first"),
                  as_json: bool = typer.Option(False, "--json")):
    """Facts corroborated by multiple documents (agreeing triples, linked sources)."""
    from . import db

    with db.connection(_settings(ctx)) as conn:
        if learn:
            new = db.detect_corroboration(conn)
            conn.commit()
            if not as_json:
                print(f"linked {len(new)} new corroborating source(s)")
        rows = db.corroboration_list(conn, limit)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for r in rows:
        print(f"#{r['fact_id']} {r['subject']} —{r['predicate']}→ {r['object']}  "
              f"({r['sources']} supporting source(s))")
    print(f"{len(rows)} corroborated fact(s)")


@app.command()
def infer(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")):
    """Derive new edges by transitive/symmetric/inverse rules (stored separately)."""
    from . import db, reasoning

    with db.connection(_settings(ctx)) as conn:
        new = reasoning.infer_relations(conn)
    if as_json:
        print(jsonlib.dumps(new, indent=2))
        return
    for r in new:
        print(f"[{r['rule']}] {r['subject']} —{r['predicate']}→ {r['object']}")
    print(f"{len(new)} new inferred edge(s)")


@app.command()
def inferred(ctx: typer.Context, limit: int = typer.Option(50, "--limit"),
             as_json: bool = typer.Option(False, "--json")):
    """List derived (inferred) edges and their supporting facts."""
    from . import db, reasoning

    with db.connection(_settings(ctx)) as conn:
        rows = reasoning.inferred_list(conn, limit)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for r in rows:
        print(f"#{r['id']} [{r['rule']}] {r['subject']} —{r['predicate']}→ {r['object']}  "
              f"(support {r['support_facts']})")
    print(f"{len(rows)} inferred edge(s)")


@app.command()
def validate(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")):
    """Flag ill-typed triples against the ontology's predicate domains/ranges."""
    from . import db, reasoning

    with db.connection(_settings(ctx)) as conn:
        rows = reasoning.validate_triples(conn)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for r in rows:
        print(f"#{r['fact_id']} {r['subject']} —{r['predicate']}→ {r['object']}: "
              f"{'; '.join(r['issues'])}")
    print(f"{len(rows)} suspect triple(s)")


@app.command(name="resolve-semantic")
def resolve_semantic(ctx: typer.Context, threshold: float = typer.Option(0.90, "--threshold"),
                     limit: int = typer.Option(500, "--limit"),
                     as_json: bool = typer.Option(False, "--json")):
    """Propose review aliases for semantically similar entities (embedding-based)."""
    from . import db, resolve
    from .embeddings import get_embedder

    settings = _settings(ctx)
    with db.connection(settings) as conn:
        rows = resolve.semantic_aliases(conn, get_embedder(settings), settings, threshold, limit)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for r in rows:
        print(f"{r['alias']} → {r['candidate']} (cosine {r['similarity']})")
    print(f"{len(rows)} semantic alias candidate(s) — approve with `pro alias-approve`")


@app.command()
def feedback(ctx: typer.Context, limit: int = typer.Option(50, "--limit"),
             as_json: bool = typer.Option(False, "--json")):
    """Correction feedback log (human + judge verdicts) — the self-learning fuel."""
    from . import db

    with db.connection(_settings(ctx)) as conn:
        rows = db.feedback_list(conn, limit)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for r in rows:
        corr = ""
        if r["corrected_predicate"]:
            corr = f" → {r['corrected_predicate']}"
        print(f"{r['source']:11s} {r['verdict']:8s} {r['subject']} —{r['predicate']}→ "
              f"{r['object']}{corr}  ({r['reason'] or ''})")
    print(f"{len(rows)} feedback record(s)")


@app.command()
def learn(ctx: typer.Context, min_count: int = typer.Option(3, "--min-count"),
          min_conf: float = typer.Option(0.8, "--min-conf"),
          as_json: bool = typer.Option(False, "--json")):
    """Mine the feedback store: promote learned predicate aliases + few-shot examples."""
    from . import db, learning

    with db.connection(_settings(ctx)) as conn:
        summary = learning.learn(conn, min_count, min_conf)
    if as_json:
        print(jsonlib.dumps(summary, indent=2))
        return
    print(f"promoted {len(summary['aliases_promoted'])} learned alias(es), "
          f"mined {summary['examples_mined']} few-shot example(s)")
    for a in summary["aliases_promoted"]:
        print(f"  {a['raw']} → {a['canonical']} (×{a['count']})")
    labeled = sum(b["n"] for b in summary.get("calibration_bins", []))
    print(f"confidence calibration: {labeled} labeled fact(s) across "
          f"{len(summary.get('calibration_bins', []))} bin(s)")


@app.command(name="export-training")
def export_training(ctx: typer.Context, out: str = typer.Argument("training.jsonl"),
                    min_conf: float = typer.Option(0.8, "--min-conf")):
    """Export verified facts as instruction-tuning JSONL for LoRA fine-tuning."""
    from . import db, learning

    with db.connection(_settings(ctx)) as conn:
        n = learning.export_training(conn, out, min_conf)
    print(f"Wrote {n} training sample(s) to {out}")


@app.command()
def evaluate(
    ctx: typer.Context,
    live: bool = typer.Option(False, "--live", help="Real LLM extraction (uses DOCGRAPH_* config)"),
    formats: str = typer.Option("md,docx,pptx,xlsx,pdf", "--formats"),
    as_json: bool = typer.Option(False, "--json"),
    out: Optional[str] = typer.Option(None, "--out", help="Write JSON report to file"),
    auto_promote: bool = typer.Option(False, "--auto-promote",
        help="Automatically promote this evaluation if it beats the champion"),
):
    """Accuracy metrics (precision/recall/F1) against the annotated gold corpus.

    Default: deterministic gate evaluation (no LLM). --live: end-to-end extraction
    with the configured model, measuring the whole pipeline's accuracy.
    """
    import os
    import tempfile
    import time
    from pathlib import Path

    from . import chunking, db, goldcorpus, improve, metrics
    from .ontology import Ontology
    from .pipeline import _extract_chunk, _make_llm, pro_parse

    ont = Ontology.load()
    fmts = [f.strip() for f in formats.split(",") if f.strip()]
    llm = _make_llm(_settings(ctx)) if live else None
    per_format: dict[str, metrics.AccuracyReport] = {}
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory() as td:
        files = goldcorpus.build(Path(td))
        for fmt in fmts:
            if fmt not in files:
                raise SystemExit(f"Unknown format: {fmt}")
            md, _ = pro_parse(str(files[fmt]))
            if live:
                rels = []
                for ch in chunking.chunks(md):
                    rels.extend(_extract_chunk(llm, ch, "policy", ont)[0].relations)
            else:
                rels = goldcorpus.gate_filter(goldcorpus.noisy_proposals(), md, ont)
            per_format[fmt] = metrics.evaluate(rels, goldcorpus.GOLD, ont)
    overall = metrics.combine(list(per_format.values()))
    latency = round(time.perf_counter() - t0, 3)
    model = os.getenv("DOCGRAPH_MODEL", "gate") if live else "gate"
    promotion = None
    with db.connection(_settings(ctx)) as conn:
        eval_id = improve.record_evaluation(
            conn, model, overall.as_dict(), latency, len(fmts),
            config={"mode": "live" if live else "gate", "formats": fmts},
        )
        conn.commit()
        if auto_promote:
            promotion = improve.promote(conn, eval_id)
    payload = {
        "mode": "live" if live else "gate",
        "eval_id": eval_id,
        "latency_s": latency,
        "per_format": {f: r.as_dict() for f, r in per_format.items()},
        "overall": overall.as_dict(),
    }
    if promotion is not None:
        payload["promotion"] = promotion
    if out:
        Path(out).write_text(jsonlib.dumps(payload, indent=2), encoding="utf-8")
    if as_json:
        print(jsonlib.dumps(payload, indent=2))
        return
    print(f"accuracy evaluation ({payload['mode']} mode) — strict | relaxed (wording-tolerant)")
    print(f"{'format':8s} {'P':>6s} {'R':>6s} {'F1':>6s} | {'rP':>6s} {'rR':>6s} {'rF1':>6s}   TP/FP/FN")
    for f, r in per_format.items():
        print(f"{f:8s} {r.precision:6.3f} {r.recall:6.3f} {r.f1:6.3f} | "
              f"{r.relaxed_precision:6.3f} {r.relaxed_recall:6.3f} {r.relaxed_f1:6.3f}"
              f"   {r.tp}/{r.fp}/{r.fn}")
    print(f"{'overall':8s} {overall.precision:6.3f} {overall.recall:6.3f} {overall.f1:6.3f} | "
          f"{overall.relaxed_precision:6.3f} {overall.relaxed_recall:6.3f} {overall.relaxed_f1:6.3f}"
          f"   {overall.tp}/{overall.fp}/{overall.fn}")
    if overall.missed:
        print("[yellow]missed gold:[/]")
        for m in overall.missed[:10]:
            print(f"  {m}")
    if overall.false_positives:
        print("[red]false positives:[/]")
        for m in overall.false_positives[:10]:
            print(f"  {m}")


@app.command()
def evaluations(ctx: typer.Context, limit: int = typer.Option(50, "--limit"),
                as_json: bool = typer.Option(False, "--json")):
    """Evaluation history: recorded accuracy/latency runs over time."""
    from . import db, improve

    with db.connection(_settings(ctx)) as conn:
        rows = improve.evaluations_list(conn, limit)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for r in rows:
        print(f"#{r['id']} {r['at'][:19]} {r['model']:20s} "
              f"strict F1 {r['strict_f1'] or 0:.3f}  relaxed F1 {r['relaxed_f1'] or 0:.3f}  "
              f"{r['latency_s'] or 0:7.1f}s  n={r['n_docs']}")
    print(f"{len(rows)} evaluation(s)")


@app.command()
def promote(ctx: typer.Context, eval_id: int = typer.Argument(...),
            latency_budget: float = typer.Option(1.2, "--latency-budget"),
            force: bool = typer.Option(False, "--force"),
            as_json: bool = typer.Option(False, "--json")):
    """Promote an evaluation to champion iff it beats the champion on relaxed
    F1 AND stays within latency-budget x champion latency (--force overrides)."""
    from . import db, improve

    with db.connection(_settings(ctx)) as conn:
        result = improve.promote(conn, eval_id, latency_budget, force)
    if as_json:
        print(jsonlib.dumps(result, indent=2))
        return
    if result["promoted"]:
        print(f"[green]promoted[/] eval #{eval_id} as champion #{result['champion_id']} "
              f"({result['model']}, relaxed F1 {result['relaxed_f1']})")
    else:
        print(f"[yellow]not promoted:[/] {result['reason']}")


@app.command()
def champion(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")):
    """Show the current champion configuration (best promoted evaluation)."""
    from . import db, improve

    with db.connection(_settings(ctx)) as conn:
        champ = improve.current_champion(conn)
    if as_json:
        print(jsonlib.dumps(champ, indent=2))
        return
    if not champ:
        print("no champion yet — run `pro evaluate` then `pro promote <eval_id>`")
        return
    print(f"champion #{champ['id']} (eval #{champ['eval_id']}) {champ['model']} — "
          f"relaxed F1 {champ['relaxed_f1'] or 0:.3f}, {champ['latency_s'] or 0:.1f}s, "
          f"since {champ['at'][:19]}")


@app.command()
def routing(ctx: typer.Context, learn: bool = typer.Option(False, "--learn"),
            doc_type: Optional[str] = typer.Option(None, "--doc-type"),
            as_json: bool = typer.Option(False, "--json")):
    """Cost-aware tier routing learned from recorded per-document metrics."""
    from . import db, improve

    with db.connection(_settings(ctx)) as conn:
        if learn:
            rows = improve.learn_routing(conn)
            ml_rows = improve.learn_ml_routing(conn)
        else:
            rows = [dict(r) for r in conn.execute(
                "SELECT doc_type, tier, accuracy, cost_s, n FROM pro_routing "
                "ORDER BY doc_type, accuracy DESC"
            ).fetchall()]
            ml_rows = improve.ml_routing_list(conn)
        recommended = improve.routing_for(conn, doc_type) if doc_type else None
        ml_skip = improve.skip_ml(conn, doc_type) if doc_type else None
    if as_json:
        print(jsonlib.dumps({"routing": rows, "ml_routing": ml_rows,
                             "doc_type": doc_type, "recommended": recommended,
                             "skip_ml": ml_skip}, indent=2))
        return
    for r in rows:
        print(f"{r['doc_type']:12s} {r['tier']:10s} acc {r['accuracy'] or 0:.3f}  "
              f"cost {r['cost_s'] or 0:7.2f}s  n={r['n']}")
    if ml_rows:
        print("ML (GLiNER) tier — skipped when the win-rate upper bound is confidently low:")
        for m in ml_rows:
            wr = f"{m['win_rate']:.2f}" if m["win_rate"] is not None else "—"
            ub = f"{m['upper_bound']:.2f}" if m.get("upper_bound") is not None else "—"
            print(f"  {m['doc_type']:20s} win {wr}  upper {ub}  tried {m['tried']}  "
                  f"{'SKIP' if m['skip'] else 'run'}")
    if doc_type:
        print(f"recommended tier for {doc_type}: {recommended or 'no data'}"
              + (f" · skip ML: {ml_skip}" if ml_skip is not None else ""))
    if not rows and not ml_rows:
        print("no routing data — ingest documents then run `pro routing --learn`")


@app.command()
def drift(ctx: typer.Context, minutes: int = typer.Option(120, "--minutes"),
          as_json: bool = typer.Option(False, "--json")):
    """Drift monitor: recent verified-rate/confidence vs historical baseline."""
    from . import db, improve

    with db.connection(_settings(ctx)) as conn:
        report = improve.drift_report(conn, minutes)
        conn.commit()
    if as_json:
        print(jsonlib.dumps(report, indent=2))
        return
    def fmt(v):
        return f"{v:.3f}" if v is not None else "—"

    print(f"recent ({minutes} min, n={report['recent_n']}): verified {fmt(report['recent_verified'])}, "
          f"conf {fmt(report['recent_conf'])}")
    print(f"baseline (n={report['baseline_n']}): verified {fmt(report['baseline_verified'])}, "
          f"conf {fmt(report['baseline_conf'])}")
    if report["degraded"]:
        print(f"[red]DEGRADED:[/] verified-rate dropped {report['verified_drop']:.3f} — investigate")
    else:
        print("[green]no significant drift[/]")


@app.command(name="review-queue")
def review_queue(ctx: typer.Context, limit: int = typer.Option(50, "--limit"),
                 impact: bool = typer.Option(False, "--impact",
                     help="Prioritize by calibrated confidence x graph centrality"),
                 strategy: str = typer.Option("confidence", "--strategy",
                     help="confidence | uncertainty | committee | impact"),
                 as_json: bool = typer.Option(False, "--json")):
    """Active learning: facts most worth human review. Strategies: confidence
    (lowest), uncertainty (near the decision boundary), committee (verdicts
    disagree), impact (low-confidence x central entities)."""
    from . import db, improve

    with db.connection(_settings(ctx)) as conn:
        rows = improve.review_queue(conn, limit, impact=impact, strategy=strategy)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for r in rows:
        extra = (f" urgency {r['urgency']:.2f} (impact {r['impact']:.2f})"
                 if r.get("strategy") == "impact" else "")
        print(f"#{r['id']} conf {r['confidence']:.2f}{extra} {r['subject']} —{r['predicate']}→ "
              f"{r['object']}  ({r['document']})")
    print(f"{len(rows)} fact(s) queued for review ({strategy})")


@app.command(name="improve-cycle")
def improve_cycle(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")):
    """Run one autonomous improvement cycle: re-mine feedback (aliases, +/- examples,
    calibration), re-learn routing, check drift, and adapt run profiles."""
    from . import db, improve

    settings = _settings(ctx)
    with db.connection(settings) as conn:
        summary = improve.improve_cycle(conn, settings=settings)
    if as_json:
        print(jsonlib.dumps(summary, indent=2, default=str))
        return
    ln = summary["learn"]
    print(f"aliases {len(ln['aliases_promoted'])}, examples {ln['examples_mined']}, "
          f"negatives {ln['negatives_mined']}, routing {len(summary['routing'])}, "
          f"ml-routing {len(summary['ml_routing'])}")
    fc = ln.get("feature_calibration")
    if fc:
        print(f"feature calibration: n={fc['n']} accuracy={fc['accuracy']}")
    print(f"drift degraded: {summary['drift'].get('degraded')}")
    print(f"profiles: {len(summary['profile_changes'])} change(s), "
          f"{len(summary['profile_rollbacks'])} rollback(s), "
          f"{len(summary['profile_trials'])} trial(s)")


@app.command(name="auto-improve")
def auto_improve(ctx: typer.Context,
                 interval: int = typer.Option(3600, "--interval", help="seconds between cycles"),
                 cycles: int = typer.Option(0, "--cycles", help="stop after N cycles (0 = forever)")):
    """Run improvement cycles on a schedule (autonomous self-improvement loop)."""
    import time as _time

    from . import db, improve

    settings = _settings(ctx)
    n = 0
    while True:
        with db.connection(settings) as conn:
            summary = improve.improve_cycle(conn, settings=settings)
        n += 1
        ln = summary["learn"]
        print(f"[cycle {n}] aliases {len(ln['aliases_promoted'])}, "
              f"examples {ln['examples_mined']}, negatives {ln['negatives_mined']}, "
              f"drift_degraded={summary['drift'].get('degraded')}", flush=True)
        if cycles and n >= cycles:
            break
        _time.sleep(interval)


@app.command(name="profiles")
def profiles_list(ctx: typer.Context,
                  history: bool = typer.Option(False, "--history", help="include superseded"),
                  as_json: bool = typer.Option(False, "--json")):
    """List adaptive run profiles (learned defaults per doc_type x format)."""
    from . import db, profiles

    with db.connection(_settings(ctx)) as conn:
        rows = profiles.list_profiles(conn, include_history=history)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for p in rows:
        m = p["metrics"] or {}
        s = p["settings"] or {}
        levers = ", ".join(f"{k}={s[k]}" for k in profiles.LEVERS if s.get(k) is not None)
        pin = " [PINNED]" if p["pinned"] else ""
        print(f"#{p['id']} {p['doc_type']} x {p['format']} ({p['status']}){pin}: "
              f"acc {m.get('verified_rate', 0):.2f}, {m.get('tokens_per_doc', 0)} tok/doc, "
              f"{m.get('seconds_per_doc', 0):.1f} s/doc, n={m.get('n', 0)} | {levers}")
    print(f"{len(rows)} profile(s)")


@app.command(name="profile-pin")
def profile_pin(ctx: typer.Context, profile_id: int = typer.Argument(...),
                unpin: bool = typer.Option(False, "--unpin")):
    """Pin (freeze) or unpin a run profile so learning never replaces it."""
    from . import db, profiles

    with db.connection(_settings(ctx)) as conn:
        r = profiles.set_pinned(conn, profile_id, not unpin, actor="cli")
    print(f"profile #{r['id']} {'pinned' if r['pinned'] else 'unpinned'}")


@app.command(name="profiles-learn")
def profiles_learn(ctx: typer.Context,
                   min_sample: int = typer.Option(8, "--min-sample"),
                   no_apply: bool = typer.Option(False, "--no-apply", help="dry run"),
                   as_json: bool = typer.Option(False, "--json")):
    """Learn run-profile defaults from measured accuracy/cost; applies confident
    improvements unless --no-apply."""
    from . import db, profiles

    with db.connection(_settings(ctx)) as conn:
        changes = profiles.learn_profiles(conn, min_sample=min_sample,
                                          auto_apply=not no_apply, actor="cli")
    if as_json:
        print(jsonlib.dumps(changes, indent=2))
        return
    for ch in changes:
        print(f"{ch['doc_type']} x {ch['format']}: profile #{ch['profile_id']} "
              f"({ch['reason']}) acc {ch['metrics']['verified_rate']:.2f}, "
              f"{ch['metrics']['tokens_per_doc']} tok/doc")
    print(f"{len(changes)} profile change(s){' (dry run)' if no_apply else ''}")


@app.command(name="profiles-explore")
def profiles_explore(ctx: typer.Context,
                     budget: int = typer.Option(200000, "--budget", help="tokens/day cap"),
                     sample: int = typer.Option(6, "--sample", help="docs per trial"),
                     no_apply: bool = typer.Option(False, "--no-apply", help="dry run"),
                     as_json: bool = typer.Option(False, "--json")):
    """Run budget-capped champion/challenger trials (dry re-extraction, no facts
    written); promotes confident improvements unless --no-apply."""
    from . import db, profiles

    settings = _settings(ctx)
    with db.connection(settings) as conn:
        results = profiles.explore(conn, settings, budget_tokens=budget, sample=sample,
                                   auto_apply=not no_apply, actor="cli")
    if as_json:
        print(jsonlib.dumps(results, indent=2))
        return
    for r in results:
        print(f"{r['doc_type']} x {r['format']}: {r['verdict']} "
              f"(challenger {r['challenger_acc']:.2f} vs incumbent {r['incumbent_acc']:.2f}, "
              f"{r['tokens_spent']} tokens)")
    print(f"{len(results)} trial(s)")


@app.command(name="profile-trials")
def profile_trials(ctx: typer.Context,
                   limit: int = typer.Option(50, "--limit"),
                   as_json: bool = typer.Option(False, "--json")):
    """List recent exploration trials with verdicts and token spend."""
    from . import db, profiles

    with db.connection(_settings(ctx)) as conn:
        rows = profiles.list_trials(conn, limit=limit)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for t in rows:
        print(f"#{t['id']} {t['doc_type']} x {t['format']}: {t['verdict']} "
              f"challenger {t['challenger_acc']:.2f} vs incumbent {t['incumbent_acc']:.2f} "
              f"({t['sample_docs']} docs, {t['tokens_spent']} tokens) {t['created_at']}")
    print(f"{len(rows)} trial(s)")


@app.command(name="area-add")
def area_add(ctx: typer.Context, name: str = typer.Argument(...),
             budget: Optional[int] = typer.Option(None, "--budget", help="Token budget per period (omit = no cap)"),
             period: str = typer.Option("monthly", "--period", help="monthly | weekly | daily"),
             warn_pct: int = typer.Option(80, "--warn-pct", help="Warning threshold (% of budget)"),
             description: str = typer.Option("", "--description")):
    """Create or update a business area (cost attribution + token budget)."""
    from . import areas, db

    with db.connection(_settings(ctx)) as conn:
        r = areas.create_area(conn, name, budget_tokens=budget, period=period,
                              warn_pct=warn_pct, description=description, actor="cli")
    cap = f"{r['budget_tokens']:,} tokens/{r['budget_period']}" if r["budget_tokens"] else "no cap"
    print(f"area '{r['name']}' (#{r['id']}): {cap}, warn at {r['warn_pct']}%")


@app.command(name="area-list")
def area_list(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")):
    """Business areas with current-period spend vs budget."""
    from . import areas, db

    with db.connection(_settings(ctx)) as conn:
        rows = areas.list_areas(conn)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for a in rows:
        cap = f"{a['budget_tokens']:,}" if a["budget_tokens"] else "no cap"
        pct = f" ({a['pct']}%)" if a["pct"] is not None else ""
        print(f"#{a['id']} {a['name']}: {a['tokens']:,} / {cap} tokens{pct} "
              f"[{a['state']}] {a['budget_period']} from {a['period_start']}, {a['docs']} docs")
    print(f"{len(rows)} area(s)")


@app.command(name="area-usage")
def area_usage(ctx: typer.Context,
               periods: int = typer.Option(6, "--periods", help="Period boundaries of history"),
               as_json: bool = typer.Option(False, "--json")):
    """Per-area token spend history + unattributed (untagged) cost."""
    from . import areas, db

    with db.connection(_settings(ctx)) as conn:
        data = areas.area_usage(conn, periods=periods)
    if as_json:
        print(jsonlib.dumps(data, indent=2))
        return
    for a in data["areas"]:
        hist = " · ".join(f"{h['period_start']}: {h['tokens']:,}" for h in a["history"])
        print(f"{a['name']} [{a['state']}]: {hist}")
    print(f"unattributed (last 30 days): {data['unattributed_tokens_30d']:,} tokens")


@app.command(name="source-add")
def source_add(ctx: typer.Context, name: str = typer.Argument(...),
               kind: str = typer.Option("folder", "--kind", help="folder | upload | sharepoint"),
               path: str = typer.Option("", "--path", help="Server/shared folder path"),
               tag: Optional[list[str]] = typer.Option(None, "--tag", help="Free-form label (repeatable)"),
               area: Optional[list[str]] = typer.Option(None, "--area", help="Business-area tag (repeatable)"),
               budget: Optional[int] = typer.Option(None, "--budget", help="Token cap per period (omit = no cap)"),
               period: str = typer.Option("monthly", "--period", help="monthly | weekly | daily"),
               warn_pct: int = typer.Option(80, "--warn-pct"),
               over_budget: str = typer.Option("stop", "--over-budget", help="stop | warn"),
               vocab: Optional[str] = typer.Option(None, "--vocab"),
               vocab_mode: Optional[str] = typer.Option(None, "--vocab-mode"),
               model: Optional[str] = typer.Option(None, "--model"),
               mode: Optional[str] = typer.Option(None, "--mode", help="batch | realtime"),
               sensitive: Optional[bool] = typer.Option(None, "--sensitive/--public",
                   help="Restrict content to admin/ontologist"),
               freq: Optional[str] = typer.Option(None, "--freq",
                   help="manual | interval | hourly | daily | weekly"),
               minutes: Optional[int] = typer.Option(None, "--minutes", help="interval minutes"),
               at: Optional[str] = typer.Option(None, "--at", help="daily/weekly time HH:MM (24h)"),
               weekday: Optional[int] = typer.Option(None, "--weekday", help="0=Monday .. 6=Sunday"),
               retention: Optional[int] = typer.Option(None, "--retention",
                   help="Prune the source's documents/facts after N days"),
               owner: Optional[str] = typer.Option(None, "--owner"),
               formats: Optional[list[str]] = typer.Option(None, "--format",
                   help="Allowed file type (repeatable, e.g. pdf docx)")):
    """Register or update a data source: mode, sensitivity, tags, areas, schedule,
    budget, retention, owner and allowed formats — all used for processing."""
    from . import db, sources

    with db.connection(_settings(ctx)) as conn:
        r = sources.register(conn, name, kind=kind, path=path, tags=tag, area_tags=area,
                             budget_tokens=budget, period=period, warn_pct=warn_pct,
                             policy=over_budget, vocab_name=vocab, vocab_mode=vocab_mode,
                             model_override=model, mode=mode, sensitive=sensitive,
                             freq=freq, minutes=minutes, at_time=at, weekday=weekday,
                             retention_days=retention, owner=owner,
                             allowed_formats=formats, actor="cli")
    print(f"source '{r['name']}' (#{r['id']}, {r['kind']}) saved")


@app.command(name="source-list")
def source_list(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")):
    """Registered data sources with tags, areas, budgets and current spend."""
    from . import db, sources

    with db.connection(_settings(ctx)) as conn:
        rows = sources.list_sources(conn)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for s in rows:
        cap = f"{s['budget_tokens']:,}" if s["budget_tokens"] else "no cap"
        pct = f" ({s['pct']}%)" if s["pct"] is not None else ""
        tags = ", ".join(s["tags"]) or "—"
        ars = ", ".join(s["business_areas"]) or "—"
        flags = s["mode"] + (" SENSITIVE" if s["sensitive"] else "")
        sched = s["schedule_freq"]
        if s["schedule_freq"] == "interval":
            sched += f" {s['schedule_minutes']}m"
        elif s["schedule_freq"] in ("daily", "weekly"):
            sched += f" {s['schedule_time']}"
            if s["schedule_freq"] == "weekly":
                sched += f" wd{s['schedule_weekday']}"
        ret = f" retention {s['retention_days']}d" if s["retention_days"] else ""
        own = f" owner {s['owner']}" if s["owner"] else ""
        print(f"#{s['id']} {s['name']} [{s['kind']} {flags}] tags: {tags} | areas: {ars} | "
              f"{s['tokens']:,}/{cap} tokens{pct} [{s['state']}] {s['over_budget_policy']} | "
              f"schedule: {sched}{ret}{own} | last: {s['last_status'] or 'never'}")
    print(f"{len(rows)} source(s)")


@app.command(name="source-sync")
def source_sync(ctx: typer.Context, name: str = typer.Argument(...),
                full: bool = typer.Option(False, "--full")):
    """Re-run a source: SharePoint sync, or re-enqueue its folder path."""
    from . import db, queue, sharepoint, sources

    settings = _settings(ctx)
    with db.connection(settings) as conn:
        s = sources.get_source(conn, name=name)
        if not s:
            raise SystemExit(f"no source '{name}'")
        if s["kind"] == "sharepoint":
            row = next((x for x in db.sharepoint_sources(conn)
                        if x["id"] == s["sharepoint_source_id"]), None)
            if not row:
                raise SystemExit("SharePoint connection missing")
            r = sharepoint.sync_source(conn, settings,
                                       sharepoint.cfg_from_row(row, sharepoint.credentials_from_env()),
                                       full=full)
            print(f"synced {s['name']}: {r['downloaded']} downloaded, {r['enqueued']} enqueued")
        else:
            if not s["path"]:
                raise SystemExit("source has no path to enqueue")
            r = queue.enqueue([s["path"]], settings, recursive=True,
                              label=f"source:{s['name']}", source_id=s["id"],
                              priority=sources.REALTIME_PRIORITY if s["mode"] == "realtime" else 0)
            print(f"enqueued {r['enqueued']} from {s['name']} (job {r['job_id']})")


@app.command(name="source-usage")
def source_usage(ctx: typer.Context,
                 periods: int = typer.Option(6, "--periods"),
                 as_json: bool = typer.Option(False, "--json")):
    """Per-source token spend history."""
    from . import db, sources

    with db.connection(_settings(ctx)) as conn:
        data = sources.source_usage(conn, periods=periods)
    if as_json:
        print(jsonlib.dumps(data, indent=2))
        return
    for s in data["sources"]:
        hist = " · ".join(f"{h['period_start']}: {h['tokens']:,}" for h in s["history"])
        print(f"{s['name']} [{s['state']}]: {hist}")
    print(f"{len(data['sources'])} source(s)")


@app.command(name="source-rm")
def source_rm(ctx: typer.Context, name: str = typer.Argument(...)):
    """Delete a registered source (SharePoint connections are removed too)."""
    from . import db, sources

    with db.connection(_settings(ctx)) as conn:
        s = sources.get_source(conn, name=name)
        if not s:
            raise SystemExit(f"no source '{name}'")
        sources.delete_source(conn, s["id"], actor="cli")
    print(f"source '{name}' deleted")


@app.command(name="sharepoint-add")
def sharepoint_add(ctx: typer.Context, name: str = typer.Option(..., "--name"),
                   site_url: str = typer.Option(..., "--site-url"),
                   backend: str = typer.Option("online", "--backend", help="online | onprem"),
                   drive_id: str = typer.Option("", "--drive-id"),
                   library: str = typer.Option("", "--library"),
                   folder: str = typer.Option("", "--folder"),
                   vocab: str = typer.Option("", "--vocab", help="Bind a controlled vocabulary"),
                   vocab_mode: str = typer.Option("", "--vocab-mode", help="open | closed"),
                   area: Optional[list[str]] = typer.Option(None, "--area", help="Business-area tag (repeatable)"),
                   over_budget: str = typer.Option("stop", "--over-budget", help="stop | warn when an area is over budget")):
    """Register a SharePoint source (site/library/folder). Credentials come from
    DOCGRAPH_SP_TENANT_ID / CLIENT_ID / CLIENT_SECRET (or DOCGRAPH_SP_TOKEN)."""
    from . import db

    with db.connection(_settings(ctx)) as conn:
        sid = db.add_sharepoint_source(conn, name, backend, site_url, drive_id, library,
                                       folder, vocab, vocab_mode, areas=area,
                                       over_budget_policy=over_budget)
    print(f"registered SharePoint source '{name}' (#{sid}, {backend})")


@app.command(name="sharepoint-sources")
def sharepoint_sources(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")):
    """List configured SharePoint sources and their last sync."""
    from . import db

    with db.connection(_settings(ctx)) as conn:
        rows = db.sharepoint_sources(conn)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for r in rows:
        loc = r["drive_id"] or r["library"]
        print(f"{r['name']:16s} {r['backend']:7s} {r['site_url']}  {loc}/{r['folder']}  "
              f"last: {r['last_status'] or 'never'}")
    print(f"{len(rows)} source(s)")


@app.command(name="sharepoint-sync")
def sharepoint_sync(ctx: typer.Context, name: str = typer.Option("", "--name"),
                    all_sources: bool = typer.Option(False, "--all"),
                    full: bool = typer.Option(False, "--full"),
                    as_json: bool = typer.Option(False, "--json")):
    """Sync documents from SharePoint source(s) into the ingestion queue."""
    from . import db, sharepoint

    settings = _settings(ctx)
    creds = sharepoint.credentials_from_env()
    results = []
    with db.connection(settings) as conn:
        sources = db.sharepoint_sources(conn)
        targets = [s for s in sources if (all_sources or s["name"] == name) and s["enabled"]]
        if not targets:
            raise typer.BadParameter("no matching enabled source (use --name or --all)")
        for s in targets:
            cfg = sharepoint.SourceConfig(
                name=s["name"], backend=s["backend"], site_url=s["site_url"],
                drive_id=s["drive_id"], library=s["library"], folder=s["folder"], **creds)
            results.append(sharepoint.sync_source(conn, settings, cfg, full=full))
    if as_json:
        print(jsonlib.dumps(results, indent=2))
        return
    for r in results:
        print(f"{r['source']}: downloaded {r['downloaded']}, enqueued {r['enqueued']} "
              f"({r['duplicates']} dup, {r['already_ingested']} known)")


@app.command(name="sharepoint-subscribe")
def sharepoint_subscribe(ctx: typer.Context, name: str,
                         url: str = typer.Option(..., "--url",
                             help="public HTTPS endpoint: https://<host>/sharepoint/notifications")):
    """Register/renew a Graph change-notification subscription (near-real-time
    sync). Online only — On-Prem has no webhooks and uses delta polling."""
    from . import db, sharepoint

    settings = _settings(ctx)
    creds = sharepoint.credentials_from_env()
    with db.connection(settings) as conn:
        s = next((x for x in db.sharepoint_sources(conn) if x["name"] == name), None)
        if not s:
            raise typer.BadParameter(f"no source '{name}'")
        if s["backend"] != "online":
            raise typer.BadParameter("webhooks are Online-only; on-prem uses polling")
        sub_id = sharepoint.ensure_subscription(
            conn, sharepoint.cfg_from_row(s, creds), url)
    print(f"subscription {sub_id} for '{name}' -> {url}")


@app.command(name="sharepoint-watch")
def sharepoint_watch(ctx: typer.Context,
                     interval: int = typer.Option(60, "--interval",
                         help="seconds between delta syncs (polling safety net; "
                              "webhooks push instantly when configured)"),
                     cycles: int = typer.Option(0, "--cycles", help="stop after N cycles (0 = forever)")):
    """Source scheduler + near-real-time SharePoint sync: renews Graph webhook
    subscriptions (DOCGRAPH_SP_WEBHOOK_URL), delta-polls every cycle so dropped
    notifications never stall ingestion, runs registered sources whose schedule
    is due (realtime folders every cycle), and applies retention hourly."""
    import os as _os
    import time as _time

    from . import db, sharepoint, sources

    settings = _settings(ctx)
    creds = sharepoint.credentials_from_env()
    webhook_url = _os.getenv("DOCGRAPH_SP_WEBHOOK_URL", "")
    n = 0
    last_retention = 0.0
    while True:
        with db.connection(settings) as conn:
            for s in db.sharepoint_sources(conn):
                if not s["enabled"]:
                    continue
                cfg = sharepoint.cfg_from_row(s, creds)
                if webhook_url and s["backend"] == "online":
                    try:
                        sharepoint.ensure_subscription(conn, cfg, webhook_url)
                    except Exception as e:  # noqa: BLE001 - polling still covers us
                        print(f"[{s['name']}] subscription error: {e}", flush=True)
                try:
                    r = sharepoint.sync_source(conn, settings, cfg)
                    print(f"[{s['name']}] downloaded {r['downloaded']}, enqueued {r['enqueued']}",
                          flush=True)
                except Exception as e:  # noqa: BLE001 - keep the watch loop alive
                    print(f"[{s['name']}] sync error: {e}", flush=True)
            try:
                for r in sources.run_due(conn, settings):
                    print(f"[schedule:{r['name']}] {r['status']}", flush=True)
            except Exception as e:  # noqa: BLE001 - keep the watch loop alive
                print(f"scheduler error: {e}", flush=True)
            if _time.time() - last_retention >= 3600:
                try:
                    for p in sources.apply_retention(conn):
                        print(f"[retention:{p['source']}] pruned {p['documents']} docs, "
                              f"{p['facts']} facts", flush=True)
                except Exception as e:  # noqa: BLE001
                    print(f"retention error: {e}", flush=True)
                last_retention = _time.time()
        n += 1
        if cycles and n >= cycles:
            break
        _time.sleep(interval)


@app.command(name="vocab-load")
def vocab_load(ctx: typer.Context, path: str,
               name: Optional[str] = typer.Option(None, "--name"),
               mode: str = typer.Option("open", "--mode", help="open | closed"),
               predicates: Optional[str] = typer.Option(None, "--predicates",
                   help="Optional predicate sheet (name,aliases,subject_type,object_type,...)"),
               stage: bool = typer.Option(False, "--stage", help="Force staging for approval"),
               activate: bool = typer.Option(False, "--activate", help="Force activation (human approval)")):
    """Load a controlled vocabulary (CSV/TSV/XLSX/SKOS-Turtle/RDF) as a new
    version. Validation gates activation: errors reject, structural changes
    stage for ontologist approval, additive changes auto-activate."""
    from . import db, vocab

    settings = _settings(ctx)
    override = True if activate else False if stage else None
    with db.connection(settings) as conn:
        r = vocab.load_vocabulary(conn, path, name=name, mode=mode, predicates_path=predicates,
                                  activate=override, auto_additive=settings.vocab_auto_additive)
    val = r["validation"]
    print(f"[bold]{r['name']} v{r['version']}[/]: {r['terms']} terms, "
          f"{r['predicates']} predicates ({r['format']}, mode={mode}) -> [bold]{r['status']}[/] "
          f"({val['change_class']})")
    for e in val["errors"]:
        print(f"[red]  error: {e}[/]")
    for w in val["warnings"]:
        print(f"[yellow]  warning: {w}[/]")
    if r["status"] == "staged":
        print(f"[dim]review impact: docgraph pro vocab-impact {r['id']} · "
              f"approve: docgraph pro vocab-approve {r['id']}[/]")


@app.command(name="vocab-approve")
def vocab_approve(ctx: typer.Context, vocab_id: int):
    """Approve a staged vocabulary version (ontologist decision) — activates it
    and supersedes the previous active version."""
    from . import db, vocab

    with db.connection(_settings(ctx)) as conn:
        r = vocab.approve_version(conn, vocab_id)
    print(f"version {r['vocab_id']} active")


@app.command(name="vocab-reject")
def vocab_reject(ctx: typer.Context, vocab_id: int):
    """Reject a staged vocabulary version."""
    from . import db, vocab

    with db.connection(_settings(ctx)) as conn:
        r = vocab.reject_version(conn, vocab_id)
    print(f"version {r['vocab_id']} rejected")


@app.command(name="vocab-rollback")
def vocab_rollback(ctx: typer.Context, name: str):
    """Reactivate the most recent superseded version (append-only governance)."""
    from . import db, vocab

    with db.connection(_settings(ctx)) as conn:
        r = vocab.rollback(conn, name)
    print(f"'{r['name']}' rolled back to v{r['active_version']}")


@app.command(name="vocab-diff")
def vocab_diff(ctx: typer.Context, vocab_id: int,
               as_json: bool = typer.Option(False, "--json")):
    """Diff a vocabulary version against the current active one."""
    from . import db, vocab

    with db.connection(_settings(ctx)) as conn:
        d = vocab.version_diff(conn, vocab_id)
    if as_json:
        print(jsonlib.dumps(d, indent=2))
        return
    for k, vals in d.items():
        print(f"{k}: {', '.join(vals) if vals else '—'}")


@app.command(name="vocab-impact")
def vocab_impact(ctx: typer.Context, vocab_id: int,
                 budget: Optional[int] = typer.Option(None, "--budget", help="Token budget gate"),
                 as_json: bool = typer.Option(False, "--json")):
    """Impact analysis: affected documents, estimated re-ingestion tokens (from
    measured cost attribution), and a dry-run relink sample."""
    from . import db, vocab

    with db.connection(_settings(ctx)) as conn:
        r = vocab.impact_analysis(conn, vocab_id, budget_tokens=budget)
    if as_json:
        print(jsonlib.dumps(r, indent=2))
        return
    print(f"[bold]{r['name']} v{r['version']}[/] ({r['status']}) — "
          f"affected docs: {r['affected_docs']}")
    print(f"estimated re-ingest: {r['estimated_tokens']:,} tokens "
          f"(avg {r['avg_tokens_per_doc']:,}/doc)"
          + (f" · budget {budget:,}: {'OK' if r['budget_ok'] else 'EXCEEDED'}" if budget else ""))
    print(f"sample relink: {r['sample_relinks']}/{r['sample_size']} facts would change canonical form")


@app.command(name="vocab-list")
def vocab_list(ctx: typer.Context, as_json: bool = typer.Option(False, "--json"),
               all_versions: bool = typer.Option(False, "--all", help="Include staged/rejected/superseded")):
    """List controlled vocabularies (active by default, --all for every version)."""
    from . import db, vocab

    with db.connection(_settings(ctx)) as conn:
        rows = vocab.list_versions(conn) if all_versions else vocab.active_vocabularies(conn)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for v in rows:
        status = v.get("status", "active")
        print(f"{v['name']:20s} v{v['version']}  {v['terms']} terms, "
              f"{v['predicates']} predicates  mode={v['mode']}  {status}  ({v['format']})")
    print(f"{len(rows)} vocabulary version(s)")


@app.command(name="vocab-proposals")
def vocab_proposals(ctx: typer.Context, name: Optional[str] = typer.Option(None, "--name"),
                    mine: bool = typer.Option(False, "--mine", help="Mine OOV/mislink signals first"),
                    all_status: bool = typer.Option(False, "--all", help="Include decided proposals"),
                    as_json: bool = typer.Option(False, "--json")):
    """Self-correction proposals: out-of-vocabulary surfaces, fuzzy-link aliases,
    and terms with concentrated rejects — for ontologist review."""
    from . import db, vocab

    with db.connection(_settings(ctx)) as conn:
        if mine:
            n = vocab.mine_proposals(conn, vocab_name=name)
            print(f"[dim]mined {n} new proposal(s)[/]")
        rows = vocab.list_proposals(conn, vocab_name=name, status="" if all_status else "pending")
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for p in rows:
        target = f" -> {p['target_term']}" if p["target_term"] else ""
        print(f"#{p['id']} [{p['kind']}] {p['surface']}{target}  ({p['hits']} hits, {p['status']})")
        print(f"[dim]   {p['reason']}[/]")
    print(f"{len(rows)} proposal(s)")


@app.command(name="vocab-proposal-approve")
def vocab_proposal_approve(ctx: typer.Context, proposal_id: int):
    """Approve a vocabulary proposal (applied via vocab-apply)."""
    from . import db, vocab

    with db.connection(_settings(ctx)) as conn:
        r = vocab.decide_proposal(conn, proposal_id, True)
    print(f"proposal {r['proposal_id']} approved")


@app.command(name="vocab-proposal-reject")
def vocab_proposal_reject(ctx: typer.Context, proposal_id: int):
    """Reject a vocabulary proposal."""
    from . import db, vocab

    with db.connection(_settings(ctx)) as conn:
        r = vocab.decide_proposal(conn, proposal_id, False)
    print(f"proposal {r['proposal_id']} rejected")


@app.command(name="vocab-apply")
def vocab_apply(ctx: typer.Context, name: str):
    """Build a new vocabulary version from approved proposals (additive ->
    auto-activates under the hybrid policy)."""
    from . import db, vocab

    settings = _settings(ctx)
    with db.connection(settings) as conn:
        r = vocab.apply_proposals(conn, name, auto_additive=settings.vocab_auto_additive)
    print(f"{r['name']}: {r.get('applied', 0)} proposal(s) applied -> "
          f"{r.get('status', 'n/a')} v{r.get('version', '?')}")


@app.command(name="vocab-relink")
def vocab_relink(ctx: typer.Context, vocab_id: int,
                 limit: int = typer.Option(5000, "--limit")):
    """Cheap append-only correction pass: re-link existing facts to a version's
    preferred terms (no LLM cost; old rows stay for time travel)."""
    from . import db, vocab

    with db.connection(_settings(ctx)) as conn:
        n = vocab.relink_facts(conn, vocab_id, limit=limit)
    print(f"{n} fact(s) corrected (append-only)")


@app.command(name="vocab-reingest")
def vocab_reingest(ctx: typer.Context, vocab_id: int,
                   budget: Optional[int] = typer.Option(None, "--budget", help="Token budget gate"),
                   force: bool = typer.Option(False, "--force-reextract", help="Re-extract even for linking-only changes")):
    """Orchestrated application of a vocabulary change: relink for linking-only
    changes, budgeted re-ingestion for schema changes. Over budget -> staged."""
    from . import db, vocab

    with db.connection(_settings(ctx)) as conn:
        r = vocab.orchestrate_reingest(conn, _settings(ctx), vocab_id,
                                       budget_tokens=budget, force_reextract=force)
    print(f"mode={r['mode']} affected={r['affected_docs']} "
          f"estimated={r['estimated_tokens']:,} tokens "
          f"relinked={r['relinked']} queued={r['queued']}")
    if r["mode"] == "staged":
        print(f"[yellow]{r['reason']}[/]")


@app.command(name="vocab-terms")
def vocab_terms(ctx: typer.Context, name: str, q: str = typer.Argument(""),
                limit: int = typer.Option(50, "--limit"),
                as_json: bool = typer.Option(False, "--json")):
    """Browse/search a vocabulary's terms (preferred label, aliases, type, broader)."""
    from . import db, vocab

    with db.connection(_settings(ctx)) as conn:
        rows = vocab.search_terms(conn, name, q, limit)
    if rows is None:
        raise typer.BadParameter(f"no active vocabulary '{name}'")
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for t in rows:
        al = ", ".join(t["aliases"])
        print(f"{t['term']:30s} [{t['type']}] broader={t['broader'] or '—'}"
              + (f"  aliases: {al}" if al else ""))


@app.command(name="graph-load")
def graph_load(ctx: typer.Context, path: str,
               name: Optional[str] = typer.Option(None, "--name")):
    """Import a reference graph (CSV/TSV/Turtle/RDF/GraphML/JSON) into the
    separate reference layer — never mixed into extracted-fact search."""
    from . import db, reference

    with db.connection(_settings(ctx)) as conn:
        r = reference.load_reference_graph(conn, path, name=name)
    print(f"[bold]{r['name']} v{r['version']}[/]: {r['triples']} reference triples")


@app.command(name="graph-list")
def graph_list(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")):
    """List reference graphs (all versions)."""
    from . import db, reference

    with db.connection(_settings(ctx)) as conn:
        rows = reference.list_graphs(conn)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for g in rows:
        print(f"{g['name']:20s} v{g['version']}  {g['triples']} triples  "
              f"{g['status']}  ({g['format']})")


@app.command(name="graph-triples")
def graph_triples(ctx: typer.Context, name: str, q: str = typer.Argument(""),
                  limit: int = typer.Option(50, "--limit"),
                  as_json: bool = typer.Option(False, "--json")):
    """Browse/search a reference graph's triples."""
    from . import db, reference

    with db.connection(_settings(ctx)) as conn:
        rows = reference.search_triples(conn, name, q, limit)
    if rows is None:
        raise typer.BadParameter(f"no active reference graph '{name}'")
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for t in rows:
        print(f"{t['subject']} —{t['predicate']}→ {t['object']}")


@app.command(name="models")
def models_cmd(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")):
    """List registered models (admin console registry; keys masked)."""
    from . import db, runtime_config

    with db.connection(_settings(ctx)) as conn:
        rows = runtime_config.list_models(conn, include_disabled=True)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for m in rows:
        state = "enabled" if m["enabled"] else "disabled"
        src = "discovered" if m["discovered"] else "manual"
        print(f"#{m['id']} {m['label']:24s} {m['model_id']:28s} {m['base_url']}  {state} ({src})")


@app.command(name="models-discover")
def models_discover(ctx: typer.Context, base_url: str,
                    api_key: str = typer.Option("", "--api-key")):
    """Discover models served by an OpenAI-compatible endpoint (/v1/models)
    and register them."""
    from . import db, runtime_config

    with db.connection(_settings(ctx)) as conn:
        rows = runtime_config.discover_models(conn, base_url, api_key)
    print(f"registered {len(rows)} model(s): " + ", ".join(m["model_id"] for m in rows))


@app.command(name="config")
def config_cmd(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")):
    """Show the live admin-console configuration (None = env fallback)."""
    from . import db, runtime_config

    with db.connection(_settings(ctx)) as conn:
        cfg = runtime_config.get_config(conn, force=True)
    if as_json:
        print(jsonlib.dumps(cfg, indent=2))
        return
    for k, v in cfg.items():
        print(f"{k:28s} {v if v is not None else '(env default)'}")


@app.command(name="config-set")
def config_set(ctx: typer.Context, key: str, value: str):
    """Set a configuration value (applies live, no restart). Use 'null' to
    revert to the env default. Keys: model.extraction|judge|big|embedding,
    pipeline.concurrency|batch|cascade_threshold|big_threshold,
    verify.enabled|sample|guard|consensus, flags.cascade|ml,
    profiles.auto_apply|min_sample|explore_enabled|explore_budget."""
    from . import db, runtime_config

    val = None if value.lower() in ("null", "none", "") else value
    with db.connection(_settings(ctx)) as conn:
        cfg = runtime_config.set_config(conn, {key: val}, actor="cli")
    print(f"{key} = {cfg.get(key)}")


@app.command(name="user-add")
def user_add(ctx: typer.Context, username: str, password: str,
             role: str = typer.Option("management", "--role",
                                      help="admin | ontologist | data_engineer | management")):
    """Create a dashboard user (host CLI = operational access)."""
    from . import auth, db

    with db.connection(_settings(ctx)) as conn:
        r = auth.create_user(conn, username, password, role, actor="cli")
    print(f"user {r['username']} created with role {r['role']}")


@app.command(name="user-list")
def user_list(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")):
    """List dashboard users and roles."""
    from . import auth, db

    with db.connection(_settings(ctx)) as conn:
        rows = auth.list_users(conn)
    if as_json:
        print(jsonlib.dumps(rows, indent=2))
        return
    for u in rows:
        state = "disabled" if u["disabled"] else "active"
        print(f"{u['username']:20s} {u['role']:15s} {state}  last login: {u['last_login'] or 'never'}")


@app.command(name="user-role")
def user_role(ctx: typer.Context, username: str, role: str):
    """Change a user's role (revokes their sessions so it takes effect now)."""
    from . import auth, db

    with db.connection(_settings(ctx)) as conn:
        r = auth.set_role(conn, username, role, actor="cli")
    print(f"{r['username']} -> {r['role']}")


@app.command(name="user-disable")
def user_disable(ctx: typer.Context, username: str,
                 enable: bool = typer.Option(False, "--enable")):
    """Disable (or re-enable) a user; sessions are revoked immediately."""
    from . import auth, db

    with db.connection(_settings(ctx)) as conn:
        r = auth.set_disabled(conn, username, not enable, actor="cli")
    print(f"{r['username']} {'enabled' if enable else 'disabled'}")


@app.command(name="user-password")
def user_password(ctx: typer.Context, username: str, password: str):
    """Reset a user's password (revokes their sessions)."""
    from . import auth, db

    with db.connection(_settings(ctx)) as conn:
        auth.reset_password(conn, username, password, actor="cli")
    print(f"password reset for {username}")


@app.command()
def bench(
    ctx: typer.Context,
    facts: int = typer.Option(2000, "--facts"),
    queries: int = typer.Option(50, "--queries"),
):
    """Synthetic speed benchmark: write throughput + hybrid search latency (no LLM)."""
    import hashlib
    import random
    import statistics
    import time

    from . import db, search as s

    settings = _settings(ctx)
    rng = random.Random(42)
    words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel"]
    preds = ["requires", "applies_to", "issued_by", "references", "entitled_to"]

    with db.connection(settings) as conn:
        dim = db.stored_dim(conn)
        if dim is None:
            raise SystemExit("Run 'docgraph pro migrate' first")

        class HashEmbedder:
            model = "bench-hash"

            def __init__(self, dim):
                self.dim = dim

            def embed(self, texts):
                out = []
                for t in texts:
                    vals: list[float] = []
                    block = hashlib.sha256(t.encode()).digest()
                    while len(vals) < self.dim:
                        vals.extend(b / 255.0 for b in block)
                        block = hashlib.sha256(block).digest()
                    out.append(vals[: self.dim])
                return out

        emb = HashEmbedder(dim)
        doc_id = f"doc:bench-{int(time.time())}"
        conn.execute(
            "INSERT INTO pro_documents(id, sha256, path, title, doc_type) "
            "VALUES (%s,%s,'bench','synthetic benchmark','bench')",
            (doc_id, hashlib.sha256(doc_id.encode()).hexdigest()),
        )
        rows = []
        for i in range(facts):
            subj = f"{rng.choice(words)} {rng.choice(words)} {i % 97}"
            obj = f"{rng.choice(words)} {rng.randint(0, 999)}"
            rows.append((subj, rng.choice(preds), obj, f"Benchmark evidence line {i}."))
        t0 = time.perf_counter()
        ids = [r[0] for r in conn.execute(
            "INSERT INTO pro_facts (doc_id, subject, predicate, object, evidence, status) "
            "SELECT %s, s, p, o, e, 'candidate' "
            "FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[]) AS t(s,p,o,e) "
            "RETURNING id",
            (doc_id, [r[0] for r in rows], [r[1] for r in rows],
             [r[2] for r in rows], [r[3] for r in rows]),
        ).fetchall()]
        texts = [f"{s} {p} {o}" for s, p, o, _ in rows]
        vecs = s.embed_cached(conn, emb, texts, settings.embed_batch)
        conn.executemany(
            "INSERT INTO pro_fact_vectors(fact_id, vec) VALUES (%s,%s)",
            [(fid, db.vec_literal(vecs[s.text_sha(t)])) for fid, t in zip(ids, texts)],
        )
        conn.execute("ANALYZE pro_facts, pro_fact_vectors")
        conn.commit()
        write_s = time.perf_counter() - t0

        lat = []
        for _ in range(queries):
            q = f"{rng.choice(words)} {rng.choice(words)}"
            t0 = time.perf_counter()
            s.search(conn, q, settings, emb, limit=10)
            lat.append((time.perf_counter() - t0) * 1000)

        conn.executemany(
            "INSERT INTO pro_reviews(fact_id, action, reason, reviewer) "
            "VALUES (%s,'rejected','bench cleanup','bench')",
            [(fid,) for fid in ids],
        )
        conn.commit()

    lat.sort()
    p50 = statistics.median(lat)
    p95 = lat[min(int(len(lat) * 0.95), len(lat) - 1)]
    print(f"write: {facts} facts + vectors in {write_s:.2f}s ({facts / write_s:.0f} facts/s)")
    print(f"hybrid search: p50 {p50:.1f} ms, p95 {p95:.1f} ms over {queries} queries")
    print("[dim]bench facts rejected (append-only cleanup); synthetic vectors, latency only[/]")
