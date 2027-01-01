# SPDX-License-Identifier: AGPL-3.0-or-later
"""Durable Postgres work queue for horizontal-scale ingestion.

- enqueue: fast scan (sha256 only, no parsing/LLM) -> idempotent queue rows + job
- claim: SELECT ... FOR UPDATE SKIP LOCKED — safe for any number of workers
- retries with exponential backoff; dead-letter after max_attempts
- one job == one dashboard run: all workers emit events under the job id
"""

import hashlib
import uuid

from . import db
from .config import Settings
from .events import EventEmitter
from .pipeline import collect_paths


def complexity_of(nbytes: int) -> str:
    if nbytes < 20_000:
        return "simple"
    if nbytes < 200_000:
        return "standard"
    return "dense"


def map_path(path: str, settings: Settings) -> str:
    """Apply DOCGRAPH_PRO_PATH_MAP (host_prefix=container_prefix;...) so workers
    in containers can resolve paths enqueued from another filesystem view."""
    for rule in settings.path_map.split(";"):
        if "=" in rule:
            src, dst = rule.split("=", 1)
            p = path.replace("\\", "/")
            if p.startswith(src.replace("\\", "/")):
                return dst + p[len(src):]
    return path


def enqueue(
    paths: list[str],
    settings: Settings,
    *,
    recursive: bool = False,
    force: bool = False,
    label: str | None = None,
    priority: int = 0,
    source_uris: dict[str, str] | None = None,
    source_modified: dict[str, str] | None = None,
    vocab_name: str | None = None,
    vocab_mode: str | None = None,
    vocab_version: int | None = None,
    model_override: str | None = None,
    areas: list[str] | None = None,
    over_budget_policy: str = "stop",
) -> dict:
    """Queue files for ingestion. Every file gets a stable source identity
    (source_uris override, else the normalized path) so a later content change
    at the same source ingests as a linked VERSION, not an unrelated document.
    source_modified maps path -> remote modification time (ISO), used as the
    default valid_from when the document has no explicit effective date.
    areas tags the batch with business areas for cost attribution (required
    once any area exists); over_budget_policy ('stop'|'warn') decides whether
    an over-budget area holds this source's documents at claim time."""
    from . import areas as areas_mod

    if over_budget_policy not in areas_mod.POLICIES:
        raise SystemExit(f"over_budget_policy must be one of {areas_mod.POLICIES}")
    files = collect_paths(paths, recursive)
    job_id = uuid.uuid4().hex[:12]
    events = EventEmitter(settings, job_id)
    inserted, dupes, known = 0, 0, 0
    queued_paths: list[str] = []
    with db.connection(settings) as conn:
        tags = areas_mod.validate_tags(conn, areas)
        conn.execute(
            "INSERT INTO pro_jobs(id, label, business_areas, total) VALUES (%s,%s,%s,0)",
            (job_id, label or ", ".join(paths)[:200], tags or None),
        )
        # chunked bulk inserts: one round-trip per 500 files instead of per file
        # (18M-document backfill); force re-enqueue revives done/dead rows, a row
        # actively claimed by a worker is left alone (reported as duplicate)
        for i in range(0, len(files), 500):
            metas = []
            for p in files[i : i + 500]:
                sha = hashlib.sha256(p.read_bytes()).hexdigest()
                sp = str(p)
                uri = (source_uris or {}).get(sp) or sp.replace("\\", "/")
                mod = (source_modified or {}).get(sp) or None
                metas.append((sp, sha, f"doc:{sha[:12]}", complexity_of(p.stat().st_size),
                              uri, mod))
            if not force:
                known_shas = {r[0] for r in conn.execute(
                    "SELECT sha256 FROM pro_documents WHERE sha256 = ANY(%s)",
                    ([m[1] for m in metas],),
                ).fetchall()}
                kept = [m for m in metas if m[1] not in known_shas]
                known += len(metas) - len(kept)
                metas = kept
            seen: set[str] = set()
            uniq = []
            for m in metas:
                if m[1] in seen:
                    dupes += 1  # same content twice in one batch
                    continue
                seen.add(m[1])
                uniq.append(m)
            if not uniq:
                continue
            rows = conn.execute(
                "INSERT INTO pro_queue(job_id, path, sha256, doc_id, complexity, priority, "
                "force, source_uri, source_modified, vocab_name, vocab_mode, vocab_version, "
                "model_override, business_areas, over_budget_policy) "
                "SELECT %s, p, s, d, c, %s, %s, u, m, %s, %s, %s, %s, %s::text[], %s "
                "FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[], "
                "%s::text[], %s::timestamptz[]) AS t(p, s, d, c, u, m) "
                "ON CONFLICT (sha256) DO UPDATE SET "
                "job_id=EXCLUDED.job_id, path=EXCLUDED.path, force=EXCLUDED.force, "
                "source_uri=EXCLUDED.source_uri, source_modified=EXCLUDED.source_modified, "
                "vocab_name=EXCLUDED.vocab_name, vocab_mode=EXCLUDED.vocab_mode, "
                "vocab_version=EXCLUDED.vocab_version, model_override=EXCLUDED.model_override, "
                "business_areas=EXCLUDED.business_areas, "
                "over_budget_policy=EXCLUDED.over_budget_policy, "
                "status='queued', attempts=0, retry_after=NULL, last_error=NULL, "
                "claimed_by=NULL, claimed_at=NULL, finished_at=NULL "
                "WHERE pro_queue.status <> 'claimed' AND EXCLUDED.force "
                "RETURNING sha256",
                (job_id, priority, force, vocab_name, vocab_mode, vocab_version, model_override,
                 tags or None, over_budget_policy,
                 [m[0] for m in uniq], [m[1] for m in uniq],
                 [m[2] for m in uniq], [m[3] for m in uniq],
                 [m[4] for m in uniq], [m[5] for m in uniq]),
            ).fetchall()
            got = {r[0] for r in rows}
            inserted += len(got)
            dupes += len(uniq) - len(got)
            queued_paths.extend(m[0] for m in uniq if m[1] in got)
        conn.execute("UPDATE pro_jobs SET total = %s WHERE id = %s", (inserted, job_id))
        conn.commit()
    events.emit(
        "run_start", files=inserted, paths=queued_paths, job=True,
        label=label or "", duplicates=dupes, already_ingested=known,
    )
    return {"job_id": job_id, "enqueued": inserted, "duplicates": dupes,
            "already_ingested": known, "scanned": len(files)}


def claim_batch(conn, worker_id: str, batch: int,
                held_areas: list[str] | None = None) -> list[tuple]:
    """Claim a batch. Documents from 'stop' sources tagged with an over-budget
    area are held (left queued) until the budget recovers or the period rolls."""
    held = held_areas or []
    # coalesce: NULL areas (untagged legacy rows) must never be held — NOT(NULL)
    # is NULL and would silently filter them out of every claim
    hold_filter = (
        "AND NOT (coalesce(business_areas, '{}') && %s::text[] "
        "AND over_budget_policy = 'stop')"
        if held else ""
    )
    params = (worker_id, held, batch) if held else (worker_id, batch)
    rows = conn.execute(
        f"""
        UPDATE pro_queue SET status = 'claimed', claimed_by = %s,
               claimed_at = now(), attempts = attempts + 1
        WHERE id IN (
            SELECT id FROM pro_queue
            WHERE attempts < max_attempts
              AND (
                (status = 'queued' AND (retry_after IS NULL OR retry_after <= now()))
                OR (status = 'claimed' AND claimed_at < now() - interval '15 minutes')
              )
              {hold_filter}
            ORDER BY priority DESC,
                     CASE complexity WHEN 'simple' THEN 0 WHEN 'standard' THEN 1 ELSE 2 END,
                     id
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        )
        RETURNING id, job_id, path, sha256, doc_id, complexity, attempts, max_attempts,
                  force, source_uri, source_modified, vocab_name, vocab_mode, vocab_version,
                  model_override, business_areas, over_budget_policy
        """,
        params,
    ).fetchall()
    conn.commit()
    return rows


def finish_item(conn, queue_id: int, ok: bool, error: str | None = None) -> str:
    """done on success; requeue with backoff on retryable failure; dead at cap."""
    row = conn.execute(
        "SELECT attempts, max_attempts FROM pro_queue WHERE id = %s", (queue_id,)
    ).fetchone()
    attempts, max_attempts = row
    if ok:
        conn.execute(
            "UPDATE pro_queue SET status='done', finished_at=now(), last_error=NULL, "
            "claimed_by=NULL WHERE id=%s",
            (queue_id,),
        )
        return "done"
    if attempts >= max_attempts:
        conn.execute(
            "UPDATE pro_queue SET status='dead', finished_at=now(), last_error=%s, "
            "claimed_by=NULL WHERE id=%s",
            (error, queue_id),
        )
        return "dead"
    backoff = 30 * (2 ** (attempts - 1))
    conn.execute(
        "UPDATE pro_queue SET status='queued', last_error=%s, claimed_by=NULL, "
        "retry_after=now() + (%s || ' seconds')::interval WHERE id=%s",
        (error, backoff, queue_id),
    )
    return "retry"


def maybe_finish_job(conn, job_id: str, events: EventEmitter) -> bool:
    row = conn.execute(
        """
        UPDATE pro_jobs SET finished_at = now()
        WHERE id = %s AND finished_at IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM pro_queue
              WHERE job_id = %s AND status IN ('queued', 'claimed')
          )
        RETURNING id
        """,
        (job_id, job_id),
    ).fetchone()
    if not row:
        return False
    counts = conn.execute(
        "SELECT status, count(*) FROM pro_queue WHERE job_id = %s GROUP BY status",
        (job_id,),
    ).fetchall()
    c = dict(counts)
    facts = conn.execute(
        "SELECT coalesce(sum((detail->>'facts')::int), 0) FROM pro_events "
        "WHERE run_id = %s AND stage = 'done'",
        (job_id,),
    ).fetchone()[0]
    events.emit(
        "run_end", ingested=c.get("done", 0), failed=c.get("dead", 0),
        skipped=0, facts=facts, job=True,
    )
    return True


def heartbeat(conn, worker_id: str, concurrency: int, model: str,
              processed: int, failed: int) -> None:
    conn.execute(
        """
        INSERT INTO pro_workers(id, concurrency, model, processed, failed)
        VALUES (%s,%s,%s,%s,%s)
        ON CONFLICT (id) DO UPDATE SET last_beat = now(), concurrency = EXCLUDED.concurrency,
            model = EXCLUDED.model, processed = EXCLUDED.processed, failed = EXCLUDED.failed
        """,
        (worker_id, concurrency, model, processed, failed),
    )
    conn.commit()


def stats(settings: Settings) -> dict:
    from . import areas

    with db.connection(settings) as conn:
        counts = dict(conn.execute(
            "SELECT status, count(*) FROM pro_queue GROUP BY status"
        ).fetchall())
        held = areas.held_count(conn)
        throughput = conn.execute(
            "SELECT count(*) FROM pro_queue WHERE status='done' "
            "AND finished_at > now() - interval '60 seconds'"
        ).fetchone()[0]
        workers = conn.execute(
            "SELECT id, last_beat, concurrency, model, processed, failed "
            "FROM pro_workers WHERE last_beat > now() - interval '2 minutes' "
            "ORDER BY id"
        ).fetchall()
        jobs = conn.execute(
            """
            SELECT j.id, j.label, j.total, j.enqueued_at, j.finished_at,
                   count(q.*) FILTER (WHERE q.status = 'done'),
                   count(q.*) FILTER (WHERE q.status = 'dead')
            FROM pro_jobs j LEFT JOIN pro_queue q ON q.job_id = j.id
            GROUP BY j.id ORDER BY j.enqueued_at DESC LIMIT 10
            """
        ).fetchall()
    return {
        "queue": counts,
        "held_over_budget": held,
        "done_per_min": throughput,
        "workers": [
            {"id": w, "last_beat": b.isoformat(), "concurrency": c, "model": m,
             "processed": p, "failed": f}
            for w, b, c, m, p, f in workers
        ],
        "jobs": [
            {"job_id": i, "label": lb, "total": t, "enqueued_at": e.isoformat(),
             "finished_at": f.isoformat() if f else None, "done": d, "dead": dd}
            for i, lb, t, e, f, d, dd in jobs
        ],
    }
