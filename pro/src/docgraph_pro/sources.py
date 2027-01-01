# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unified data-source registry: the Data Engineering surface.

Every ingestion origin — SharePoint library, server/shared folder, browser
upload batch — is a registered source carrying free-form tags (organizing /
filtering labels), business-area tags (cost ownership), an optional token
budget on a calendar period, and a per-source over-budget policy (stop | warn).
Source spend accumulates in an incremental per-period ledger at cost-flush
time (full tokens to the owning source; area splits are independent), so a
source cap and its areas' budgets are both enforced at claim time: a 'stop'
source is held when EITHER its own cap or a tagged area's budget is exceeded.
"""

from datetime import date

from . import areas, db

KINDS = ("folder", "upload", "sharepoint")


def register(conn, name: str, kind: str = "folder", path: str = "",
             tags: list[str] | None = None, area_tags: list[str] | None = None,
             budget_tokens: int | None = None, period: str = "monthly",
             warn_pct: int = 80, policy: str = "stop",
             vocab_name: str | None = None, vocab_mode: str | None = None,
             vocab_version: int | None = None, model_override: str | None = None,
             sharepoint_source_id: int | None = None, actor: str = "api") -> dict:
    """Create or update (by name) a registered data source."""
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
    existing = get_source(conn, name=name)
    # on update, omitted tags/areas keep their current values (explicit [] clears)
    if area_tags is None and existing:
        atags = existing["business_areas"]
    else:
        atags = areas.validate_tags(conn, area_tags)
    if tags is None and existing:
        ttags = existing["tags"]
    else:
        ttags = list(dict.fromkeys(t.strip() for t in (tags or []) if t and t.strip()))
    row = conn.execute(
        "INSERT INTO pro_data_sources(name, kind, path, sharepoint_source_id, tags, "
        "business_areas, budget_tokens, budget_period, warn_pct, over_budget_policy, "
        "vocab_name, vocab_mode, vocab_version, model_override) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (name) DO UPDATE SET kind=EXCLUDED.kind, path=EXCLUDED.path, "
        "sharepoint_source_id=COALESCE(EXCLUDED.sharepoint_source_id, "
        "pro_data_sources.sharepoint_source_id), tags=EXCLUDED.tags, "
        "business_areas=EXCLUDED.business_areas, budget_tokens=EXCLUDED.budget_tokens, "
        "budget_period=EXCLUDED.budget_period, warn_pct=EXCLUDED.warn_pct, "
        "over_budget_policy=EXCLUDED.over_budget_policy, "
        "vocab_name=EXCLUDED.vocab_name, vocab_mode=EXCLUDED.vocab_mode, "
        "vocab_version=EXCLUDED.vocab_version, model_override=EXCLUDED.model_override "
        "RETURNING id",
        (name, kind, path, sharepoint_source_id, ttags, atags or None, budget_tokens,
         period, warn_pct, policy, vocab_name, vocab_mode, vocab_version, model_override),
    ).fetchone()[0]
    if sharepoint_source_id:
        # keep the connection row's bindings consistent with the registry
        conn.execute(
            "UPDATE pro_sharepoint_sources SET business_areas=%s, over_budget_policy=%s "
            "WHERE id=%s", (atags or None, policy, sharepoint_source_id))
    db.audit(conn, "source_set", {"id": row, "name": name, "kind": kind,
                                  "tags": ttags, "areas": atags,
                                  "budget_tokens": budget_tokens, "policy": policy}, actor)
    conn.commit()
    return {"id": row, "name": name, "kind": kind}


_SOURCE_COLS = (
    "id, name, kind, path, tags, business_areas, budget_tokens, budget_period, "
    "warn_pct, over_budget_policy, vocab_name, vocab_mode, vocab_version, "
    "model_override, enabled, sharepoint_source_id, last_run, last_status"
)


def _source_row(row) -> dict:
    return {"id": row[0], "name": row[1], "kind": row[2], "path": row[3],
            "tags": row[4] or [], "business_areas": row[5] or [],
            "budget_tokens": row[6], "budget_period": row[7], "warn_pct": row[8],
            "over_budget_policy": row[9], "vocab_name": row[10], "vocab_mode": row[11],
            "vocab_version": row[12], "model_override": row[13], "enabled": row[14],
            "sharepoint_source_id": row[15],
            "last_run": row[16].isoformat() if row[16] else None, "last_status": row[17]}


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
