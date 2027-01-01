# SPDX-License-Identifier: AGPL-3.0-or-later
"""Daily metrics rollups for the Reports dashboard.

pro_daily_metrics holds one row per day, recomputed from the raw operational
tables (done/failed/skipped events, document metrics, token usage, stage times).
Today's row is refreshed after each worker batch / ingest run and lazily on
read when older than 60 s; past days are finalized once, on the first read
after the day ends. Reads are a single indexed range scan.
"""

import csv
import io
import json
from datetime import timedelta

_COLUMNS = (
    "day, docs_done, docs_failed, docs_skipped, facts, runs, avg_run_seconds, "
    "tokens_prompt, tokens_completion, tokens_total, llm_calls, tokens_by_step, "
    "tier_mix, escalated, gate_rate, mean_conf, verified_rate, stage_p50, stage_p95, "
    "updated_at"
)


REFRESH_SECONDS = 60


def _avg(vals):
    vals = [v for v in vals if v is not None]
    return round(sum(vals) / len(vals), 4) if vals else None


def add_batch(conn, *, done: int = 0, failed: int = 0, facts: int = 0,
              tokens: int = 0) -> None:
    """Incrementally add one batch's volume/cost to today's row (cheap UPDATE).
    Quality/tier/latency columns reconcile on the throttled full refresh; the
    full refresh recomputes counters from raw events, so deltas never double-count.
    Does not touch updated_at — the throttle must still fire."""
    if not (done or failed or facts or tokens):
        return
    conn.execute(
        "INSERT INTO pro_daily_metrics(day, docs_done, docs_failed, facts, tokens_total) "
        "VALUES (current_date, %s, %s, %s, %s) "
        "ON CONFLICT (day) DO UPDATE SET "
        "docs_done = pro_daily_metrics.docs_done + EXCLUDED.docs_done, "
        "docs_failed = pro_daily_metrics.docs_failed + EXCLUDED.docs_failed, "
        "facts = pro_daily_metrics.facts + EXCLUDED.facts, "
        "tokens_total = pro_daily_metrics.tokens_total + EXCLUDED.tokens_total",
        (done, failed, facts, tokens),
    )
    conn.commit()


def refresh_day(conn, day=None, force: bool = False) -> dict:
    """Recompute one day's rollup from the raw tables and upsert it. Today's
    row is throttled to one full recompute per REFRESH_SECONDS (a full-day scan
    per batch does not survive an 18M-document backfill); past days always
    recompute when called (callers gate them with the finalize rule)."""
    today = conn.execute("SELECT current_date").fetchone()[0]
    if day is None:
        day = today
    if day == today and not force:
        row = conn.execute(
            "SELECT updated_at FROM pro_daily_metrics WHERE day = %s", (day,)
        ).fetchone()
        if row:
            now = conn.execute("SELECT now()").fetchone()[0]
            if (now - row[0]).total_seconds() < REFRESH_SECONDS:
                return _row_to_dict(conn.execute(
                    f"SELECT {_COLUMNS} FROM pro_daily_metrics WHERE day = %s", (day,)
                ).fetchone())
    # done/failed events cover both ingestion paths (direct CLI and queue
    # workers); distinct docs per day, parse failures before doc_id use path
    done = conn.execute(
        "SELECT count(DISTINCT coalesce(doc_id, path)) FROM pro_events "
        "WHERE stage = 'done' AND at::date = %s", (day,)
    ).fetchone()[0]
    failed = conn.execute(
        "SELECT count(DISTINCT coalesce(doc_id, path)) FROM pro_events "
        "WHERE stage = 'failed' AND at::date = %s", (day,)
    ).fetchone()[0]
    skipped = conn.execute(
        "SELECT count(*) FROM pro_events WHERE stage = 'skipped' AND at::date = %s", (day,)
    ).fetchone()[0]
    runs, avg_secs = conn.execute(
        "SELECT count(*), avg((detail->>'seconds')::real) FROM pro_events "
        "WHERE stage = 'run_end' AND at::date = %s", (day,),
    ).fetchone()
    mrows = conn.execute(
        "SELECT facts_final, gate_rate, mean_conf, verified_rate, extraction_tier, escalated "
        "FROM pro_doc_metrics WHERE kind = 'ingest' AND at::date = %s", (day,),
    ).fetchall()
    tier_mix: dict[str, int] = {}
    for r in mrows:
        tier_mix[r[4]] = tier_mix.get(r[4], 0) + 1
    urows = conn.execute(
        "SELECT step, sum(prompt_tokens), sum(completion_tokens), sum(total_tokens), sum(calls) "
        "FROM pro_doc_usage WHERE at::date = %s GROUP BY step", (day,),
    ).fetchall()
    srows = conn.execute(
        "SELECT stage, percentile_cont(0.5) WITHIN GROUP (ORDER BY seconds), "
        "percentile_cont(0.95) WITHIN GROUP (ORDER BY seconds) "
        "FROM pro_stage_times WHERE at::date = %s GROUP BY stage", (day,),
    ).fetchall()
    vals = (
        day, done, failed, skipped,
        sum(r[0] for r in mrows), runs, round(avg_secs, 3) if avg_secs is not None else None,
        sum(int(r[1]) for r in urows), sum(int(r[2]) for r in urows),
        sum(int(r[3]) for r in urows), sum(int(r[4]) for r in urows),
        json.dumps({r[0]: int(r[3]) for r in urows}), json.dumps(tier_mix),
        sum(1 for r in mrows if r[5]),
        _avg([r[1] for r in mrows]), _avg([r[2] for r in mrows]), _avg([r[3] for r in mrows]),
        json.dumps({r[0]: round(r[1], 3) for r in srows}),
        json.dumps({r[0]: round(r[2], 3) for r in srows}),
    )
    updates = ", ".join(
        f"{c.strip()}=EXCLUDED.{c.strip()}" for c in _COLUMNS.split(",")[1:]
    )
    conn.execute(
        f"INSERT INTO pro_daily_metrics({_COLUMNS}) "
        f"VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s,%s,"
        f"%s::jsonb,%s::jsonb,now()) "
        f"ON CONFLICT (day) DO UPDATE SET {updates}",
        vals,
    )
    conn.commit()
    return _row_to_dict(conn.execute(
        f"SELECT {_COLUMNS} FROM pro_daily_metrics WHERE day = %s", (day,)
    ).fetchone())


def _row_to_dict(r) -> dict:
    (day, done, failed, skipped, facts, runs, avg_secs, tp, tc, tt, calls,
     by_step, tier_mix, escalated, gate, conf, ver, p50, p95, upd) = r
    return {
        "day": day.isoformat(), "docs_done": done, "docs_failed": failed,
        "docs_skipped": skipped, "facts": facts, "runs": runs,
        "avg_run_seconds": avg_secs, "tokens_prompt": int(tp), "tokens_completion": int(tc),
        "tokens_total": int(tt), "llm_calls": int(calls), "tokens_by_step": by_step or {},
        "tier_mix": tier_mix or {}, "escalated": escalated,
        "gate_rate": gate, "mean_conf": conf, "verified_rate": ver,
        "stage_p50": p50 or {}, "stage_p95": p95 or {}, "updated_at": upd.isoformat(),
    }


def daily_series(conn, days: int = 30) -> list[dict]:
    """Ascending daily rows for the last `days` days, refreshing stale rows."""
    days = max(1, min(days, 366))
    today = conn.execute("SELECT current_date").fetchone()[0]
    start = today - timedelta(days=days - 1)
    have = {d: u for d, u in conn.execute(
        "SELECT day, updated_at FROM pro_daily_metrics WHERE day >= %s", (start,)
    ).fetchall()}
    now = conn.execute("SELECT now()").fetchone()[0]
    for i in range(days):
        day = start + timedelta(days=i)
        upd = have.get(day)
        if day == today:
            stale = upd is None or (now - upd).total_seconds() > 60
        else:
            # a past day is finalized once: recompute only if it was last
            # updated while still in progress (or never written)
            stale = upd is None or upd.date() <= day
        if stale:
            refresh_day(conn, day)
    return [_row_to_dict(r) for r in conn.execute(
        f"SELECT {_COLUMNS} FROM pro_daily_metrics WHERE day >= %s ORDER BY day", (start,)
    ).fetchall()]


def weekly_series(conn, weeks: int = 12) -> dict:
    """ISO-week aggregations of the daily rollups for management reporting:
    volume, cost by step, quality (mean of daily rates), plus the period's
    top-cost documents. Read-only; all roles may view."""
    weeks = max(1, min(weeks, 104))
    days = weeks * 7
    rows = conn.execute(
        "SELECT date_trunc('week', day)::date AS wk, sum(docs_done), sum(docs_failed), "
        "sum(docs_skipped), sum(facts), sum(runs), sum(tokens_prompt), "
        "sum(tokens_completion), sum(tokens_total), sum(llm_calls), sum(escalated), "
        "avg(gate_rate), avg(verified_rate) "
        "FROM pro_daily_metrics WHERE day >= current_date - (%s || ' days')::interval "
        "GROUP BY wk ORDER BY wk", (days,),
    ).fetchall()
    steps_by_week: dict = {}
    for wk, steps in conn.execute(
        "SELECT date_trunc('week', day)::date, tokens_by_step FROM pro_daily_metrics "
        "WHERE day >= current_date - (%s || ' days')::interval", (days,),
    ).fetchall():
        agg = steps_by_week.setdefault(wk, {})
        for k, v in (steps or {}).items():
            agg[k] = agg.get(k, 0) + int(v)
    out = []
    for wk, done, failed, skipped, facts, runs, tp, tc, tt, calls, esc, gate, ver in rows:
        out.append({
            "week": wk.isoformat(), "docs_done": int(done), "docs_failed": int(failed),
            "docs_skipped": int(skipped), "facts": int(facts), "runs": int(runs),
            "tokens_prompt": int(tp), "tokens_completion": int(tc), "tokens_total": int(tt),
            "llm_calls": int(calls), "escalated": int(esc),
            "gate_rate": round(gate, 4) if gate is not None else None,
            "verified_rate": round(ver, 4) if ver is not None else None,
            "tokens_by_step": steps_by_week.get(wk, {}),
        })
    top = conn.execute(
        "SELECT u.doc_id, d.title, sum(u.total_tokens) AS t, sum(u.calls) AS c "
        "FROM pro_doc_usage u LEFT JOIN pro_documents d ON d.id = u.doc_id "
        "WHERE u.at >= now() - (%s || ' days')::interval "
        "GROUP BY u.doc_id, d.title ORDER BY t DESC LIMIT 10", (days,),
    ).fetchall()
    return {"weeks": out,
            "top_docs": [{"doc_id": i, "title": t, "total_tokens": int(tt), "calls": int(c)}
                         for i, t, tt, c in top]}


def export_weekly_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["week", "docs_done", "docs_failed", "docs_skipped", "facts", "runs",
                "tokens_prompt", "tokens_completion", "tokens_total", "llm_calls",
                "escalated", "gate_rate", "verified_rate"])
    for r in rows:
        w.writerow([r["week"], r["docs_done"], r["docs_failed"], r["docs_skipped"],
                    r["facts"], r["runs"], r["tokens_prompt"], r["tokens_completion"],
                    r["tokens_total"], r["llm_calls"], r["escalated"],
                    r["gate_rate"], r["verified_rate"]])
    return buf.getvalue()


def export_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([
        "day", "docs_done", "docs_failed", "docs_skipped", "facts", "runs",
        "avg_run_seconds", "tokens_prompt", "tokens_completion", "tokens_total",
        "llm_calls", "gate_rate", "mean_conf", "verified_rate", "escalated",
    ])
    for r in rows:
        w.writerow([
            r["day"], r["docs_done"], r["docs_failed"], r["docs_skipped"], r["facts"],
            r["runs"], r["avg_run_seconds"], r["tokens_prompt"], r["tokens_completion"],
            r["tokens_total"], r["llm_calls"], r["gate_rate"], r["mean_conf"],
            r["verified_rate"], r["escalated"],
        ])
    return buf.getvalue()
