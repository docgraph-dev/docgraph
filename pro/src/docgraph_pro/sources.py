# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unified data-source registry: the Data Engineering surface.

Every ingestion origin — SharePoint library, server/shared folder, browser
upload batch — is a registered source carrying intake parameters that drive
processing:

- mode: 'realtime' (high-priority queue lane, synced every watch cycle and on
  SharePoint webhooks) vs 'batch' (processed on its schedule);
- sensitive: content visible only to admin/ontologist (SQL-level visibility
  filter; denials audited);
- tags (free-form labels) + business-area tags (cost ownership, area budgets);
- schedule: manual / every N minutes / hourly / daily at HH:MM / weekly on a
  weekday at HH:MM — the watch loop runs due sources each cycle;
- budget: optional per-source token cap on a calendar period, enforced at
  claim time alongside the areas' budgets ('stop' holds, 'warn' alerts);
- retention_days: audited prune of the source's documents/facts past the window;
- owner, allowed_formats (enforced at enqueue), vocab/model defaults.

Spend accumulates in incremental per-period ledgers at cost-flush time
(pro_source_spend in full; pro_area_spend split evenly across area tags), so
budget checks stay O(sources + areas) even at 18M documents.
"""

import re
from datetime import date, datetime, timedelta, timezone

from . import areas, db

KINDS = ("folder", "upload", "sharepoint")
MODES = ("batch", "realtime")
FREQS = ("manual", "interval", "hourly", "daily", "weekly")
REALTIME_PRIORITY = 10
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def compute_next_run(freq: str, minutes: int | None = None, at_time: str | None = None,
                     weekday: int | None = None, after: datetime | None = None) -> datetime | None:
    """Next scheduled run strictly after `after` (UTC). None for manual."""
    after = after or datetime.now(timezone.utc)
    if freq == "manual":
        return None
    if freq == "interval":
        return after + timedelta(minutes=minutes or 60)
    if freq == "hourly":
        nxt = after.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        return nxt
    hh, mm = (int(x) for x in (at_time or "02:00").split(":"))
    if freq == "daily":
        cand = after.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return cand if cand > after else cand + timedelta(days=1)
    if freq == "weekly":
        wd = weekday if weekday is not None else 0
        cand = after.replace(hour=hh, minute=mm, second=0, microsecond=0)
        delta = (wd - cand.weekday()) % 7
        cand += timedelta(days=delta)
        return cand if cand > after else cand + timedelta(days=7)
    raise SystemExit(f"unknown schedule freq '{freq}'")


def _validate_schedule(freq, minutes, at_time, weekday):
    if freq not in FREQS:
        raise SystemExit(f"schedule freq must be one of {FREQS}")
    if freq == "interval" and not (minutes and minutes >= 1):
        raise SystemExit("interval schedule needs --minutes >= 1")
    if freq in ("daily", "weekly") and not _TIME_RE.match(at_time or ""):
        raise SystemExit("daily/weekly schedule needs a time as HH:MM (24h)")
    if freq == "weekly" and not (weekday is not None and 0 <= weekday <= 6):
        raise SystemExit("weekly schedule needs a weekday 0..6 (0 = Monday)")


def register(conn, name: str, kind: str = "folder", path: str = "",
             tags: list[str] | None = None, area_tags: list[str] | None = None,
             budget_tokens: int | None = None, period: str = "monthly",
             warn_pct: int = 80, policy: str = "stop",
             vocab_name: str | None = None, vocab_mode: str | None = None,
             vocab_version: int | None = None, model_override: str | None = None,
             sharepoint_source_id: int | None = None,
             mode: str | None = None, sensitive: bool | None = None,
             freq: str | None = None, minutes: int | None = None,
             at_time: str | None = None, weekday: int | None = None,
             retention_days: int | None = None, owner: str | None = None,
             allowed_formats: list[str] | None = None, actor: str = "api") -> dict:
    """Create or update (by name) a registered data source. Omitted tags/areas/
    schedule keep their current values on update; explicit values replace."""
    name = name.strip()
    if not name:
        raise SystemExit("source name required")
    if kind not in KINDS:
        raise SystemExit(f"kind must be one of {KINDS}")
    if period not in areas.PERIODS:
        raise SystemExit(f"period must be one of {areas.PERIODS}")
    if policy not in areas.POLICIES:
        raise SystemExit(f"policy must be one of {areas.POLICIES}")
    if not 1 <= warn_pct <= 100:
        raise SystemExit("warn_pct must be 1..100")
    if budget_tokens is not None and budget_tokens < 0:
        raise SystemExit("budget_tokens must be >= 0 (or null for no cap)")
    if mode is not None and mode not in MODES:
        raise SystemExit(f"mode must be one of {MODES}")
    if retention_days is not None and retention_days < 1:
        raise SystemExit("retention_days must be >= 1 (or null to keep forever)")
    existing = get_source(conn, name=name)
    # on update, omitted tags/areas/schedule keep their current values
    if area_tags is None and existing:
        atags = existing["business_areas"]
    else:
        atags = areas.validate_tags(conn, area_tags)
    if tags is None and existing:
        ttags = existing["tags"]
    else:
        ttags = list(dict.fromkeys(t.strip() for t in (tags or []) if t and t.strip()))
    if freq is None and existing:
        freq = existing["schedule_freq"]
        minutes = existing["schedule_minutes"]
        at_time = existing["schedule_time"]
        weekday = existing["schedule_weekday"]
        next_run = (datetime.fromisoformat(existing["next_run"])
                    if existing["next_run"] else None)
    else:
        freq = freq or "manual"
        _validate_schedule(freq, minutes, at_time, weekday)
        next_run = compute_next_run(freq, minutes, at_time, weekday)
    if mode is None:
        mode = existing["mode"] if existing else "batch"
    if sensitive is None:
        sensitive = existing["sensitive"] if existing else False
    if owner is None:
        owner = existing["owner"] if existing else ""
    if allowed_formats is None and existing:
        fmts = existing["allowed_formats"]
    else:
        fmts = list(dict.fromkeys(
            f.strip().lower().lstrip(".") for f in (allowed_formats or []) if f and f.strip()))
    row = conn.execute(
        "INSERT INTO pro_data_sources(name, kind, path, sharepoint_source_id, tags, "
        "business_areas, budget_tokens, budget_period, warn_pct, over_budget_policy, "
        "vocab_name, vocab_mode, vocab_version, model_override, mode, sensitive, "
        "schedule_freq, schedule_minutes, schedule_time, schedule_weekday, next_run, "
        "retention_days, owner, allowed_formats) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (name) DO UPDATE SET kind=EXCLUDED.kind, path=EXCLUDED.path, "
        "sharepoint_source_id=COALESCE(EXCLUDED.sharepoint_source_id, "
        "pro_data_sources.sharepoint_source_id), tags=EXCLUDED.tags, "
        "business_areas=EXCLUDED.business_areas, budget_tokens=EXCLUDED.budget_tokens, "
        "budget_period=EXCLUDED.budget_period, warn_pct=EXCLUDED.warn_pct, "
        "over_budget_policy=EXCLUDED.over_budget_policy, "
        "vocab_name=EXCLUDED.vocab_name, vocab_mode=EXCLUDED.vocab_mode, "
        "vocab_version=EXCLUDED.vocab_version, model_override=EXCLUDED.model_override, "
        "mode=EXCLUDED.mode, sensitive=EXCLUDED.sensitive, "
        "schedule_freq=EXCLUDED.schedule_freq, schedule_minutes=EXCLUDED.schedule_minutes, "
        "schedule_time=EXCLUDED.schedule_time, schedule_weekday=EXCLUDED.schedule_weekday, "
        "next_run=EXCLUDED.next_run, retention_days=EXCLUDED.retention_days, "
        "owner=EXCLUDED.owner, allowed_formats=EXCLUDED.allowed_formats "
        "RETURNING id",
        (name, kind, path, sharepoint_source_id, ttags, atags or None, budget_tokens,
         period, warn_pct, policy, vocab_name, vocab_mode, vocab_version, model_override,
         mode, sensitive, freq, minutes, at_time, weekday, next_run,
         retention_days, owner, fmts or None),
    ).fetchone()[0]
    if sharepoint_source_id:
        # keep the connection row's bindings consistent with the registry
        conn.execute(
            "UPDATE pro_sharepoint_sources SET business_areas=%s, over_budget_policy=%s "
            "WHERE id=%s", (atags or None, policy, sharepoint_source_id))
    if existing and sensitive != existing["sensitive"]:
        # propagate the sensitivity decision to the source's documents
        conn.execute(
            "UPDATE pro_documents SET sensitive=%s WHERE source_id=%s",
            (sensitive, row))
    db.audit(conn, "source_set", {"id": row, "name": name, "kind": kind,
                                  "tags": ttags, "areas": atags,
                                  "budget_tokens": budget_tokens, "policy": policy,
                                  "mode": mode, "sensitive": sensitive, "freq": freq}, actor)
    conn.commit()
    return {"id": row, "name": name, "kind": kind}


_SOURCE_COLS = (
    "id, name, kind, path, tags, business_areas, budget_tokens, budget_period, "
    "warn_pct, over_budget_policy, vocab_name, vocab_mode, vocab_version, "
    "model_override, enabled, sharepoint_source_id, last_run, last_status, "
    "mode, sensitive, schedule_freq, schedule_minutes, schedule_time, "
    "schedule_weekday, next_run, retention_days, owner, allowed_formats"
)


def _source_row(row) -> dict:
    return {"id": row[0], "name": row[1], "kind": row[2], "path": row[3],
            "tags": row[4] or [], "business_areas": row[5] or [],
            "budget_tokens": row[6], "budget_period": row[7], "warn_pct": row[8],
            "over_budget_policy": row[9], "vocab_name": row[10], "vocab_mode": row[11],
            "vocab_version": row[12], "model_override": row[13], "enabled": row[14],
            "sharepoint_source_id": row[15],
            "last_run": row[16].isoformat() if row[16] else None, "last_status": row[17],
            "mode": row[18], "sensitive": row[19], "schedule_freq": row[20],
            "schedule_minutes": row[21], "schedule_time": row[22],
            "schedule_weekday": row[23],
            "next_run": row[24].isoformat() if row[24] else None,
            "retention_days": row[25], "owner": row[26],
            "allowed_formats": row[27] or []}


def get_source(conn, name: str | None = None, source_id: int | None = None) -> dict | None:
    if source_id is not None:
        row = conn.execute(
            f"SELECT {_SOURCE_COLS} FROM pro_data_sources WHERE id=%s",
            (source_id,)).fetchone()
    elif name:
        row = conn.execute(
            f"SELECT {_SOURCE_COLS} FROM pro_data_sources WHERE name=%s",
            (name,)).fetchone()
    else:
        return None
    return _source_row(row) if row else None


def delete_source(conn, source_id: int, actor: str = "api") -> dict:
    src = get_source(conn, source_id=source_id)
    if not src:
        raise SystemExit(f"no source {source_id}")
    if src["sharepoint_source_id"]:
        conn.execute("DELETE FROM pro_sharepoint_sources WHERE id=%s",
                     (src["sharepoint_source_id"],))
    conn.execute("DELETE FROM pro_data_sources WHERE id=%s", (source_id,))
    db.audit(conn, "source_delete", {"id": source_id, "name": src["name"]}, actor)
    conn.commit()
    return {"id": source_id, "deleted": True}


def source_status(conn) -> list[dict]:
    """Current-period spend vs budget per source (ledger read, O(sources))."""
    out = []
    for sid, name, budget, period, warn in conn.execute(
        "SELECT id, name, budget_tokens, budget_period, warn_pct "
        "FROM pro_data_sources ORDER BY name"
    ).fetchall():
        start = areas.period_start(period)
        row = conn.execute(
            "SELECT tokens, docs FROM pro_source_spend WHERE source_id=%s AND period_start=%s",
            (sid, start),
        ).fetchone()
        spent, docs = (int(row[0]), int(row[1])) if row else (0, 0)
        pct = (spent / budget * 100.0) if budget else None
        state = "ok"
        if budget:
            if spent >= budget:
                state = "exceeded"
            elif pct >= warn:
                state = "warning"
        out.append({"id": sid, "name": name, "budget_tokens": budget,
                    "budget_period": period, "warn_pct": warn,
                    "period_start": start.isoformat(), "tokens": spent, "docs": docs,
                    "pct": round(pct, 1) if pct is not None else None, "state": state})
    return out


def list_sources(conn) -> list[dict]:
    status = {s["id"]: s for s in source_status(conn)}
    out = []
    for row in conn.execute(
        f"SELECT {_SOURCE_COLS} FROM pro_data_sources ORDER BY name"
    ).fetchall():
        s = _source_row(row)
        s.update(status[s["id"]])
        out.append(s)
    return out


def exceeded_source_ids(conn) -> list[int]:
    return [s["id"] for s in source_status(conn) if s["state"] == "exceeded"]


def check_gate(conn, source_id: int | None, policy: str = "stop") -> None:
    if policy != "stop" or source_id is None:
        return
    if source_id in exceeded_source_ids(conn):
        src = get_source(conn, source_id=source_id)
        raise SystemExit(
            f"data source '{src['name']}' is over its token budget — ingestion held; "
            "raise the budget or wait for the next period")


def _resolve_doc_source(conn, doc_id: str) -> int | None:
    row = conn.execute(
        "SELECT source_id FROM pro_documents WHERE id = %s", (doc_id,)
    ).fetchone()
    if row and row[0] is not None:
        return row[0]
    row = conn.execute(
        "SELECT source_id FROM pro_queue WHERE doc_id = %s AND source_id IS NOT NULL "
        "ORDER BY id DESC LIMIT 1", (doc_id,)
    ).fetchone()
    return row[0] if row else None


def record_spend(conn, doc_id: str, tokens: int, count_doc: bool = True) -> None:
    """Full tokens to the owning source's current-period ledger + deduped alerts."""
    if tokens <= 0:
        return
    sid = _resolve_doc_source(conn, doc_id)
    if sid is None:
        return
    row = conn.execute(
        "SELECT name, budget_tokens, budget_period, warn_pct FROM pro_data_sources "
        "WHERE id = %s", (sid,)
    ).fetchone()
    if not row:
        return
    name, budget, period, warn = row
    start = areas.period_start(period)
    spent = conn.execute(
        "INSERT INTO pro_source_spend(source_id, period_start, tokens, docs) "
        "VALUES (%s,%s,%s,%s) ON CONFLICT (source_id, period_start) DO UPDATE SET "
        "tokens=pro_source_spend.tokens+EXCLUDED.tokens, "
        "docs=pro_source_spend.docs+EXCLUDED.docs RETURNING tokens",
        (sid, start, tokens, 1 if count_doc else 0),
    ).fetchone()[0]
    if not budget:
        return
    for kind, crossed in (("warning", spent >= budget * warn / 100.0),
                          ("exceeded", spent >= budget)):
        if not crossed:
            continue
        ins = conn.execute(
            "INSERT INTO pro_source_alerts(source_id, period_start, kind) "
            "VALUES (%s,%s,%s) ON CONFLICT DO NOTHING RETURNING source_id",
            (sid, start, kind),
        ).fetchone()
        if ins:
            db.audit(conn, f"source_budget_{kind}",
                     {"source": name, "period_start": start.isoformat(),
                      "tokens": int(spent), "budget_tokens": budget}, "budget")


def touch_run(conn, source_id: int | None, status: str) -> None:
    if source_id is None:
        return
    conn.execute(
        "UPDATE pro_data_sources SET last_run=now(), last_status=%s WHERE id=%s",
        (status[:500], source_id),
    )


def run_due(conn, settings, now: datetime | None = None) -> list[dict]:
    """Run sources whose schedule is due (called by the watch loop each cycle).
    Realtime folder sources run every cycle; realtime SharePoint sources sync
    every cycle via the watch loop itself, so only batch SharePoint schedules
    are handled here. Upload batches have no path and are never scheduled.

    HA-safe: due rows are CLAIMED with FOR UPDATE SKIP LOCKED and a lease on
    next_run (realtime: +60s, batch: +10min) before running, so concurrent
    scheduler replicas never double-trigger a source. A crashed run's lease
    expires and the source becomes due again (at-least-once)."""
    from . import queue, sharepoint

    now = now or datetime.now(timezone.utc)
    lease_rt = now + timedelta(seconds=60)
    lease_batch = now + timedelta(minutes=10)
    rows = conn.execute(
        f"""
        UPDATE pro_data_sources SET next_run = CASE
            WHEN mode = 'realtime' THEN %s::timestamptz ELSE %s::timestamptz END
        WHERE id IN (
            SELECT id FROM pro_data_sources
            WHERE enabled AND kind IN ('folder', 'sharepoint')
              AND NOT (kind = 'sharepoint' AND mode = 'realtime')
              AND (mode = 'realtime' OR (next_run IS NOT NULL AND next_run <= %s))
            ORDER BY name
            FOR UPDATE SKIP LOCKED
        )
        RETURNING {_SOURCE_COLS}
        """,
        (lease_rt, lease_batch, now),
    ).fetchall()
    conn.commit()  # release row locks; the lease guards against re-claim
    ran = []
    for row in rows:
        s = _source_row(row)
        if s["kind"] == "sharepoint" and s["mode"] != "realtime":
            sp = next((x for x in db.sharepoint_sources(conn)
                       if x["id"] == s["sharepoint_source_id"]), None)
            if not sp:
                continue
            try:
                r = sharepoint.sync_source(
                    conn, settings,
                    sharepoint.cfg_from_row(sp, sharepoint.credentials_from_env()))
                status = f"sync: {r['downloaded']} downloaded, {r['enqueued']} enqueued"
            except Exception as e:  # noqa: BLE001 - keep the scheduler alive
                status = f"sync error: {e}"
        elif s["kind"] == "folder":
            if not s["path"]:
                continue
            try:
                r = queue.enqueue(
                    [s["path"]], settings, recursive=True,
                    label=f"schedule:{s['name']}", source_id=s["id"],
                    priority=REALTIME_PRIORITY if s["mode"] == "realtime" else 0)
                status = f"enqueued {r['enqueued']} ({r['already_ingested']} known)"
            except SystemExit as e:
                status = f"enqueue error: {e}"
        else:
            continue
        nxt = (now + timedelta(seconds=60) if s["mode"] == "realtime"
               else compute_next_run(s["schedule_freq"], s["schedule_minutes"],
                                     s["schedule_time"], s["schedule_weekday"], after=now))
        conn.execute(
            "UPDATE pro_data_sources SET last_run=now(), last_status=%s, next_run=%s "
            "WHERE id=%s", (status[:500], nxt, s["id"]))
        db.audit(conn, "source_scheduled_run",
                 {"source": s["name"], "mode": s["mode"], "status": status[:200]}, "scheduler")
        ran.append({"name": s["name"], "mode": s["mode"], "status": status})
    conn.commit()
    return ran


def apply_retention(conn, now: datetime | None = None) -> list[dict]:
    """Audited prune of documents (and their facts/children) past a source's
    retention window. Governance-sanctioned removal — never touches other
    sources' data; facts of kept documents are untouched."""
    now = now or datetime.now(timezone.utc)
    pruned = []
    for sid, name, days in conn.execute(
        "SELECT id, name, retention_days FROM pro_data_sources "
        "WHERE retention_days IS NOT NULL ORDER BY name"
    ).fetchall():
        cutoff = now - timedelta(days=days)
        docs = [r[0] for r in conn.execute(
            "SELECT id FROM pro_documents WHERE source_id=%s AND ingested_at < %s",
            (sid, cutoff)).fetchall()]
        if not docs:
            continue
        fids = [r[0] for r in conn.execute(
            "SELECT id FROM pro_facts WHERE doc_id = ANY(%s)", (docs,)).fetchall()]
        if fids:
            conn.execute("DELETE FROM pro_fact_vectors WHERE fact_id = ANY(%s)", (fids,))
            conn.execute("DELETE FROM pro_reviews WHERE fact_id = ANY(%s)", (fids,))
            conn.execute("DELETE FROM pro_corroboration WHERE fact_id = ANY(%s)", (fids,))
            conn.execute("DELETE FROM pro_feedback WHERE fact_id = ANY(%s)", (fids,))
            conn.execute(
                "DELETE FROM pro_contradictions WHERE fact_a = ANY(%s) OR fact_b = ANY(%s)",
                (fids, fids))
            conn.execute(
                "UPDATE pro_facts SET supersedes=NULL WHERE supersedes = ANY(%s)", (fids,))
            conn.execute("DELETE FROM pro_facts WHERE id = ANY(%s)", (fids,))
        for table in ("pro_doc_metrics", "pro_doc_usage", "pro_stage_times"):
            conn.execute(f"DELETE FROM {table} WHERE doc_id = ANY(%s)", (docs,))
        conn.execute("DELETE FROM pro_documents WHERE id = ANY(%s)", (docs,))
        db.audit(conn, "source_retention_prune",
                 {"source": name, "retention_days": days,
                  "documents": len(docs), "facts": len(fids)}, "retention")
        pruned.append({"source": name, "documents": len(docs), "facts": len(fids)})
    conn.commit()
    return pruned


def source_usage(conn, periods: int = 6) -> dict:
    out = []
    for s in source_status(conn):
        start = date.fromisoformat(s["period_start"])
        starts = [areas._shift_period(s["budget_period"], start, i) for i in range(periods)]
        rows = {r[0]: (int(r[1]), int(r[2])) for r in conn.execute(
            "SELECT period_start, tokens, docs FROM pro_source_spend "
            "WHERE source_id=%s AND period_start = ANY(%s)", (s["id"], starts)
        ).fetchall()}
        out.append({**s, "history": [
            {"period_start": d.isoformat(),
             "tokens": rows.get(d, (0, 0))[0], "docs": rows.get(d, (0, 0))[1]}
            for d in starts]})
    return {"sources": out}
