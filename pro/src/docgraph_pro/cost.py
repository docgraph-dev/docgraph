# SPDX-License-Identifier: AGPL-3.0-or-later
"""Per-document token cost attribution.

Every LLM/embedding call records its provider-reported usage against the
document and pipeline step bound on the calling thread. The pipeline binds
attribution around each phase (metadata, extract, judge_gate, verify, refine,
embed); pool tasks carry the binding explicitly via `bound` because
ThreadPoolExecutor does not propagate contextvars into worker threads.

Usage accumulates in memory per document and is flushed to pro_doc_usage
(append-only, one row per step+model) when the document's write/verify/refine
phase commits — including failed writes, so a rolled-back document never
loses its recorded cost.
"""

import threading
from contextlib import contextmanager
from contextvars import ContextVar

_target: ContextVar[tuple[str, str] | None] = ContextVar("docgraph_cost_target", default=None)

_lock = threading.Lock()
# doc_id -> {(step, model): [prompt_tokens, completion_tokens, total_tokens, calls]}
_acc: dict[str, dict[tuple[str, str], list[int]]] = {}


def record(model: str, usage) -> None:
    """Accumulate one provider usage object under the bound (doc, step).

    No-op when nothing is bound (e.g. dimension probes, benchmarks) or the
    server reported no usage."""
    target = _target.get()
    if target is None or usage is None:
        return
    prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion = int(getattr(usage, "completion_tokens", 0) or 0)
    total = int(getattr(usage, "total_tokens", 0) or 0) or prompt + completion
    if not (prompt or completion or total):
        return
    doc_id, step = target
    with _lock:
        entry = _acc.setdefault(doc_id, {}).setdefault((step, model), [0, 0, 0, 0])
        entry[0] += prompt
        entry[1] += completion
        entry[2] += total
        entry[3] += 1


@contextmanager
def attribute(doc_id: str, step: str):
    token = _target.set((doc_id, step))
    try:
        yield
    finally:
        _target.reset(token)


def bound(fn, doc_id: str, step: str):
    """Wrap fn for pool.submit: bind attribution inside the worker thread."""
    def run(*args, **kwargs):
        with attribute(doc_id, step):
            return fn(*args, **kwargs)
    return run


def flush(conn, doc_id: str, run_id: str = "") -> dict:
    """Persist one document's accumulated usage and clear it. Returns totals."""
    with _lock:
        entries = _acc.pop(doc_id, {})
    rows = [
        (doc_id, run_id, step, model, p, c, t, n)
        for (step, model), (p, c, t, n) in sorted(entries.items())
    ]
    if rows:
        conn.executemany(
            "INSERT INTO pro_doc_usage(doc_id, run_id, step, model, prompt_tokens, "
            "completion_tokens, total_tokens, calls) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            rows,
        )
    steps: dict[str, int] = {}
    for r in rows:
        steps[r[2]] = steps.get(r[2], 0) + r[6]
    if rows:
        # budget ledgers: area split + owning-source cap (doc counted once,
        # on its main ingest flush)
        from . import areas, sources

        total = sum(r[6] for r in rows)
        count_doc = run_id != "explore" and bool(set(steps) & {"extract", "embed"})
        areas.record_spend(conn, doc_id, total, count_doc=count_doc)
        sources.record_spend(conn, doc_id, total, count_doc=count_doc)
    return {
        "prompt_tokens": sum(r[4] for r in rows),
        "completion_tokens": sum(r[5] for r in rows),
        "total_tokens": sum(r[6] for r in rows),
        "calls": sum(r[7] for r in rows),
        "steps": steps,
    }


def doc_usage(conn, doc_id: str) -> dict:
    """Whole-pipeline cost for one document, broken down by step and model."""
    rows = conn.execute(
        "SELECT step, model, sum(prompt_tokens), sum(completion_tokens), "
        "sum(total_tokens), sum(calls), max(at) FROM pro_doc_usage "
        "WHERE doc_id = %s GROUP BY step, model ORDER BY sum(total_tokens) DESC",
        (doc_id,),
    ).fetchall()
    steps = [
        {"step": s, "model": m, "prompt_tokens": int(p), "completion_tokens": int(c),
         "total_tokens": int(t), "calls": int(n), "at": at.isoformat()}
        for s, m, p, c, t, n, at in rows
    ]
    return {
        "doc_id": doc_id,
        "prompt_tokens": sum(s["prompt_tokens"] for s in steps),
        "completion_tokens": sum(s["completion_tokens"] for s in steps),
        "total_tokens": sum(s["total_tokens"] for s in steps),
        "calls": sum(s["calls"] for s in steps),
        "steps": steps,
    }


def top_usage(conn, limit: int = 50, show_sensitive: bool = True) -> list[dict]:
    """Documents ranked by total tokens spent (all runs, all steps)."""
    rows = conn.execute(
        "SELECT u.doc_id, d.title, d.path, sum(u.prompt_tokens), sum(u.completion_tokens), "
        "sum(u.total_tokens), sum(u.calls), max(u.at) "
        "FROM pro_doc_usage u LEFT JOIN pro_documents d ON d.id = u.doc_id "
        "WHERE %s OR NOT coalesce(d.sensitive, FALSE) "
        "GROUP BY u.doc_id, d.title, d.path ORDER BY sum(u.total_tokens) DESC LIMIT %s",
        (show_sensitive, limit),
    ).fetchall()
    return [
        {"doc_id": doc, "title": title, "path": path,
         "prompt_tokens": int(p), "completion_tokens": int(c),
         "total_tokens": int(t), "calls": int(n), "at": at.isoformat()}
        for doc, title, path, p, c, t, n, at in rows
    ]
