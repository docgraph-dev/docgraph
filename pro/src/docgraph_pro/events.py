# SPDX-License-Identifier: AGPL-3.0-or-later
"""Ingestion event log: the dashboard's source of truth.

Events live in Postgres (pro_events), so ingestions from ANY process — CLI,
API, scheduled jobs — are visible to every connected dashboard. The emitter
commits each event immediately on its own pooled connection, independent of
the document write transaction.
"""

import json
import logging
import uuid

from . import db
from .config import Settings

log = logging.getLogger(__name__)


class EventEmitter:
    def __init__(self, settings: Settings, run_id: str | None = None):
        self.settings = settings
        self.run_id = run_id or uuid.uuid4().hex[:12]

    def emit(self, stage: str, doc_id: str | None = None, path: str | None = None, **detail) -> None:
        try:
            with db.connection(self.settings) as conn:
                conn.execute(
                    "INSERT INTO pro_events(run_id, doc_id, path, stage, detail) "
                    "VALUES (%s,%s,%s,%s,%s::jsonb)",
                    (self.run_id, doc_id, path, stage, json.dumps(detail, default=str)),
                )
                conn.commit()
        except Exception as e:
            # monitoring must never break ingestion
            log.warning("event emit failed (%s): %s", stage, e)


def read_events(settings: Settings, after_id: int = 0, limit: int = 500) -> list[dict]:
    with db.connection(settings) as conn:
        rows = conn.execute(
            "SELECT id, at, run_id, doc_id, path, stage, detail "
            "FROM pro_events WHERE id > %s ORDER BY id LIMIT %s",
            (after_id, limit),
        ).fetchall()
    return [
        {"id": i, "at": at.isoformat(), "run_id": r, "doc_id": d, "path": p,
         "stage": s, "detail": det or {}}
        for i, at, r, d, p, s, det in rows
    ]


def run_events(settings: Settings, run_id: str) -> list[dict]:
    with db.connection(settings) as conn:
        rows = conn.execute(
            "SELECT id, at, run_id, doc_id, path, stage, detail "
            "FROM pro_events WHERE run_id = %s ORDER BY id",
            (run_id,),
        ).fetchall()
    return [
        {"id": i, "at": at.isoformat(), "run_id": r, "doc_id": d, "path": p,
         "stage": s, "detail": det or {}}
        for i, at, r, d, p, s, det in rows
    ]


def recent_runs(settings: Settings, limit: int = 20) -> list[dict]:
    with db.connection(settings) as conn:
        rows = conn.execute(
            """
            SELECT run_id, min(id), min(at), max(at),
                   count(*) FILTER (WHERE stage = 'done'),
                   count(*) FILTER (WHERE stage = 'failed'),
                   count(*) FILTER (WHERE stage = 'skipped'),
                   coalesce(sum((detail->>'facts')::int) FILTER (WHERE stage = 'done'), 0)
            FROM pro_events GROUP BY run_id ORDER BY min(at) DESC LIMIT %s
            """,
            (limit,),
        ).fetchall()
        start = conn.execute(
            "SELECT detail FROM pro_events WHERE stage = 'run_start' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return {
        "runs": [
            {"run_id": r, "first_id": fid, "started": s.isoformat(), "ended": e.isoformat(),
             "done": d, "failed": f, "skipped": sk, "facts": fa}
            for r, fid, s, e, d, f, sk, fa in rows
        ],
        "models": (start[0] if start else {}),
    }
