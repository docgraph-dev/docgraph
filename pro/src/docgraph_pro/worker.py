# SPDX-License-Identifier: AGPL-3.0-or-later
"""Queue worker: claims batches via SKIP LOCKED and runs the shared parallel
pipeline. Scale horizontally by running more workers (processes or containers);
every worker emits dashboard events under the job id, so one enqueue batch is
one live run for the whole team.
"""

import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import confidence, db, queue
from .config import Settings
from .embeddings import get_embedder
from .events import EventEmitter
from .ontology import Ontology
from .pipeline import _make_llm, _process_batch, pro_parse


def run_worker(
    settings: Settings,
    *,
    worker_id: str | None = None,
    batch: int = 16,
    once: bool = False,
    poll: float = 1.0,
    idle_exit: int = 0,
    log=print,
) -> dict:
    worker_id = worker_id or f"w-{uuid.uuid4().hex[:8]}"
    emb = get_embedder(settings)
    predicates = confidence.load_predicates()
    model = os.getenv("DOCGRAPH_MODEL", "qwen3:14b")
    processed = failed = 0
    idle = 0

    with db.connection(settings) as conn:
        stored = db.stored_dim(conn)
    if stored is not None:
        dim = getattr(emb, "dim", 0) or len(emb.embed(["dimension probe"])[0])
        if dim != stored:
            raise SystemExit(
                f"embedder produces {dim}-d vectors but the store uses {stored}-d. "
                "Match DOCGRAPH_PRO_EMBED_PROVIDER to the store, or run "
                f"'docgraph pro reindex --dim {dim}'."
            )

    while True:
        with db.connection(settings) as conn:
            # live admin-console configuration: applied per batch, no restart
            from . import runtime_config

            cfg = runtime_config.get_config(conn)
            eff = runtime_config.effective_settings(settings, cfg)
            eff_batch = cfg.get("pipeline.batch") or batch
            model = runtime_config.resolve_llm(conn, eff, "extraction")[2]
            queue.heartbeat(conn, worker_id, eff.concurrency, model, processed, failed)
            last_beat = [time.perf_counter()]

            def note(stage, done, total):
                # keep the fleet panel alive during long batches
                if time.perf_counter() - last_beat[0] > 30:
                    queue.heartbeat(conn, worker_id, eff.concurrency,
                                    model, processed, failed)
                    last_beat[0] = time.perf_counter()

            # budgets: 'stop' sources are held at claim time when a tagged area
            # OR the source's own cap is over budget (cheap ledger reads)
            from . import areas, sources

            items = queue.claim_batch(conn, worker_id, eff_batch,
                                      held_areas=areas.exceeded_areas(conn),
                                      held_sources=sources.exceeded_source_ids(conn))
            if not items:
                idle += 1
                if once or (idle_exit and idle >= idle_exit):
                    break
            else:
                idle = 0
                touched, n_done, n_fail = _run_batch(
                    conn, items, eff, predicates, worker_id, log, note
                )
                processed += n_done
                failed += n_fail
                for job_id, emitter in touched.items():
                    queue.maybe_finish_job(conn, job_id, emitter)
                conn.commit()
        if not items:
            time.sleep(poll)
    return {"worker_id": worker_id, "processed": processed, "failed": failed}


def _run_batch(conn, items, settings, predicates, worker_id, log, note=None):
    """Process one claimed batch; returns ({job_id: EventEmitter}, done, failed).
    Model + embedder resolve from live config; a per-run model override on the
    batch's items takes precedence (first override wins within a batch)."""
    from . import runtime_config

    override = next((it[14] for it in items if len(it) > 14 and it[14]), None)
    llm = _make_llm(settings, llm_config=runtime_config.resolve_llm(
        conn, settings, "extraction", override=override))
    emb = get_embedder(settings, conn)
    emitters: dict[str, EventEmitter] = {}
    doc_job: dict[str, str] = {}
    path_job: dict[str, str] = {}
    for (qid, job_id, path, sha, doc_id, complexity, attempts, max_attempts,
         force, source_uri, source_mod, vocab_name, vocab_mode, vocab_ver,
         model_override, business_areas, over_budget_policy, tags, source_id) in items:
        emitters.setdefault(job_id, EventEmitter(settings, job_id))
        if doc_id:
            doc_job[doc_id] = job_id
        path_job[path] = job_id

    def emit(stage, doc_id=None, path=None, **detail):
        job = doc_job.get(doc_id) or path_job.get(path)
        if job:
            emitters[job].emit(stage, doc_id, path, **detail)

    if note is None:
        def note(stage, done, total):
            pass

    pending = []
    started: dict[str, float] = {}
    item_by_doc: dict[str, tuple] = {}
    done_q: list[int] = []
    fail_q: list[tuple[int, str]] = []

    with ThreadPoolExecutor(max_workers=settings.concurrency) as pool:
        futs = {}
        for item in items:
            qid, job_id, path, sha, doc_id, *_ = item
            mapped = queue.map_path(path, settings)
            futs[qid] = pool.submit(pro_parse, mapped)
        for item in items:
            (qid, job_id, path, sha, doc_id, complexity, attempts, max_attempts,
             force, source_uri, source_mod, vocab_name, vocab_mode, vocab_ver,
             model_override, business_areas, over_budget_policy, tags, source_id) = item
            t0 = time.perf_counter()
            try:
                md, got_sha = futs[qid].result()
            except Exception as e:
                emit("failed", doc_id, path, reason=f"parse: {e}", stage_failed="parse")
                fail_q.append((qid, f"parse: {e}"))
                continue
            if got_sha != sha:
                emit("failed", doc_id, path, reason="file changed since enqueue",
                     stage_failed="parse")
                fail_q.append((qid, "file changed since enqueue"))
                continue
            emit("parse", doc_id, path, sha=sha, chars=len(md), complexity=complexity)
            if not force and conn.execute(
                "SELECT 1 FROM pro_documents WHERE sha256 = %s", (sha,)
            ).fetchone():
                emit("skipped", doc_id, path, reason="unchanged (sha256)")
                done_q.append(qid)
                continue
            pending.append((Path(queue.map_path(path, settings)), md, sha, doc_id))
            started[doc_id] = t0
            item_by_doc[doc_id] = item

    reports = []
    if pending:
        from . import vocab

        source_info = {
            it[4]: (it[9], it[10], it[11], it[12], it[13], it[15], it[17], it[18])
            for it in items if it[4]
        }
        reports = _process_batch(
            conn, pending, settings, emb, llm, predicates,
            vocab.merge_ontology(conn, Ontology.load()),
            emit, started, note, source_info=source_info
        )
    for r in reports:
        item = item_by_doc.get(r.doc_id)
        if not item:
            continue
        if r.status == "ingested":
            done_q.append(item[0])
        else:
            fail_q.append((item[0], r.reason or "unknown"))

    for qid in done_q:
        queue.finish_item(conn, qid, ok=True)
    for qid, err in fail_q:
        queue.finish_item(conn, qid, ok=False, error=err)
    from . import sources

    for sid in {it[18] for it in items if it[18]}:
        sources.touch_run(conn, sid, f"batch: {len(done_q)} done, {len(fail_q)} failed/retry")
    if any(r.status == "ingested" and r.facts for r in reports):
        conn.execute("ANALYZE pro_facts, pro_fact_vectors")
    conn.commit()
    try:
        from . import daily

        ingested = [r for r in reports if r.status == "ingested"]
        daily.add_batch(
            conn,
            done=len(ingested),
            failed=sum(1 for r in reports if r.status == "failed"),
            facts=sum(r.facts for r in ingested),
            tokens=sum(r.tokens for r in ingested),
        )
        daily.refresh_day(conn)  # throttled: quality/tier/latency reconcile
    except Exception:
        conn.rollback()  # rollup must never break the worker loop
    log(
        f"[{worker_id}] batch {len(items)}: {len(done_q)} done, {len(fail_q)} failed/retry "
        f"({len(pending)} extracted)"
    )
    return emitters, len(done_q), len(fail_q)