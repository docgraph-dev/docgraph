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
) -> dict:
    files = collect_paths(paths, recursive)
    job_id = uuid.uuid4().hex[:12]
    events = EventEmitter(settings, job_id)
    inserted, dupes, known = 0, 0, 0
    queued_paths: list[str] = []
    with db.connection(settings) as conn:
        conn.execute(
            "INSERT INTO pro_jobs(id, label, total) VALUES (%s,%s,0)",
            (job_id, label or ", ".join(paths)[:200]),
        )
        for p in files:
            data = p.read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            if not force and conn.execute(
                "SELECT 1 FROM pro_documents WHERE sha256 = %s", (sha,)
            ).fetchone():
                known += 1
                continue
            # force re-enqueue revives a done/dead row for re-processing; a row
            # actively claimed by a worker is left alone (reported as duplicate)
            row = conn.execute(
                "INSERT INTO pro_queue(job_id, path, sha256, doc_id, complexity, priority, force) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (sha256) DO UPDATE SET "
                "job_id=EXCLUDED.job_id, path=EXCLUDED.path, force=EXCLUDED.force, "
                "status='queued', attempts=0, retry_after=NULL, last_error=NULL, "
                "claimed_by=NULL, claimed_at=NULL, finished_at=NULL "
                "WHERE pro_queue.status <> 'claimed' AND EXCLUDED.force "
                "RETURNING id",
                (job_id, str(p), sha, f"doc:{sha[:12]}", complexity_of(len(data)), priority, force),
            ).fetchone()
            if row:
                inserted += 1
                queued_paths.append(str(p))
            else:
                dupes += 1
        conn.execute("UPDATE pro_jobs SET total = %s WHERE id = %s", (inserted, job_id))
        conn.commit()
    events.emit(
        "run_start", files=inserted, paths=queued_paths, job=True,
        label=label or "", duplicates=dupes, already_ingested=known,
    )
    return {"job_id": job_id, "enqueued": inserted, "duplicates": dupes,
            "already_ingested": known, "scanned": len(files)}


def claim_batch(conn, worker_id: str, batch: int) -> list[tuple]:
    rows = conn.execute(
        """
        UPDATE pro_queue SET status = 'claimed', claimed_by = %s,
               claimed_at = now(), attempts = attempts + 1
        WHERE id IN (
            SELECT id FROM pro_queue
            WHERE attempts < max_attempts
              AND (
                (status = 'queued' AND (retry_after IS NULL OR retry_after <= now()))
                OR (status = 'claimed' AND claimed_at < now() - interval '15 minutes')
              )
            ORDER BY priority DESC,
                     CASE complexity WHEN 'simple' THEN 0 WHEN 'standard' THEN 1 ELSE 2 END,
                     id
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        )
        RETURNING id, job_id, path, sha256, doc_id, complexity, attempts, max_attempts, force
        """,
        (worker_id, batch),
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
    with db.connection(settings) as conn:
        counts = dict(conn.execute(
            "SELECT status, count(*) FROM pro_queue GROUP BY status"
        ).fetchall())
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
