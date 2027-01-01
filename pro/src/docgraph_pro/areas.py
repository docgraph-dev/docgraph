# SPDX-License-Identifier: AGPL-3.0-or-later
"""Business areas: per-source cost attribution and token budgets.

Every data source (SharePoint source, enqueue batch, upload, direct ingest) is
tagged with one or more business areas; a document's token cost is split evenly
across its tags and accumulated in an incremental per-period ledger
(pro_area_spend) at cost-flush time, so budget checks stay O(areas) even at
18M documents. Each area has a token budget on a calendar period (monthly /
weekly / daily); crossing the warn threshold raises an audited alert, and at
100% sources whose per-source policy is 'stop' are held at claim time (queued,
not claimed) until the next period or a budget raise. 'warn' sources keep
ingesting. Tagging is required once any area exists; untagged legacy documents
report as 'unattributed'.
"""

from datetime import date, timedelta

from . import db

PERIODS = ("monthly", "weekly", "daily")
POLICIES = ("stop", "warn")


def period_start(period: str, today: date | None = None) -> date:
    today = today or date.today()
    if period == "daily":
        return today
    if period == "weekly":
        return today - timedelta(days=today.weekday())
    return today.replace(day=1)


def _shift_period(period: str, start: date, back: int) -> date:
    if period == "daily":
        return start - timedelta(days=back)
    if period == "weekly":
        return start - timedelta(weeks=back)
    m = start.month - 1 - back
    y = start.year + m // 12
    return date(y, m % 12 + 1, 1)


def create_area(conn, name: str, budget_tokens: int | None = None,
                period: str = "monthly", warn_pct: int = 80,
                description: str = "", actor: str = "admin") -> dict:
    name = name.strip()
    if not name:
        raise SystemExit("area name required")
    if period not in PERIODS:
        raise SystemExit(f"period must be one of {PERIODS}")
    if not 1 <= warn_pct <= 100:
        raise SystemExit("warn_pct must be 1..100")
    if budget_tokens is not None and budget_tokens < 0:
        raise SystemExit("budget_tokens must be >= 0 (or null for no cap)")
    row = conn.execute(
        "INSERT INTO pro_business_areas(name, description, budget_tokens, budget_period, warn_pct) "
        "VALUES (%s,%s,%s,%s,%s) "
        "ON CONFLICT (name) DO UPDATE SET description=EXCLUDED.description, "
        "budget_tokens=EXCLUDED.budget_tokens, budget_period=EXCLUDED.budget_period, "
        "warn_pct=EXCLUDED.warn_pct RETURNING id",
        (name, description, budget_tokens, period, warn_pct),
    ).fetchone()[0]
    db.audit(conn, "area_set", {"id": row, "name": name, "budget_tokens": budget_tokens,
                                "period": period, "warn_pct": warn_pct}, actor)
    conn.commit()
    return {"id": row, "name": name, "budget_tokens": budget_tokens,
            "budget_period": period, "warn_pct": warn_pct}


def area_names(conn) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT name FROM pro_business_areas ORDER BY name").fetchall()]


def validate_tags(conn, areas: list[str] | None) -> list[str]:
    """Normalize + validate source tags. Required once any area exists."""
    tags = list(dict.fromkeys(a.strip() for a in (areas or []) if a and a.strip()))
    known = area_names(conn)
    if not known:
        return tags
    if not tags:
        raise SystemExit(
            "tag at least one business area (--area); defined areas: " + ", ".join(known))
    unknown = [t for t in tags if t not in known]
    if unknown:
        raise SystemExit(
            f"unknown business area(s): {', '.join(unknown)}; defined: {', '.join(known)}")
    return tags


def budget_status(conn) -> list[dict]:
    """Current-period spend vs budget per area (ledger read, O(areas))."""
    out = []
    for aid, name, budget, period, warn in conn.execute(
        "SELECT id, name, budget_tokens, budget_period, warn_pct "
        "FROM pro_business_areas ORDER BY name"
    ).fetchall():
        start = period_start(period)
        row = conn.execute(
            "SELECT tokens, docs FROM pro_area_spend WHERE area_id=%s AND period_start=%s",
            (aid, start),
        ).fetchone()
        spent, docs = (int(row[0]), int(row[1])) if row else (0, 0)
        pct = (spent / budget * 100.0) if budget else None
        state = "ok"
        if budget:
            if spent >= budget:
                state = "exceeded"
            elif pct >= warn:
                state = "warning"
        out.append({"id": aid, "name": name, "budget_tokens": budget,
                    "budget_period": period, "warn_pct": warn,
                    "period_start": start.isoformat(), "tokens": spent, "docs": docs,
                    "pct": round(pct, 1) if pct is not None else None, "state": state})
    return out


def list_areas(conn) -> list[dict]:
    status = {s["id"]: s for s in budget_status(conn)}
    out = []
    for aid, name, desc, created in conn.execute(
        "SELECT id, name, description, created_at FROM pro_business_areas ORDER BY name"
    ).fetchall():
        s = dict(status[aid])
        s["description"] = desc
        s["created_at"] = created.isoformat()
        out.append(s)
    return out


def exceeded_areas(conn) -> list[str]:
    return [s["name"] for s in budget_status(conn) if s["state"] == "exceeded"]


def check_gate(conn, areas: list[str] | None, policy: str = "stop") -> None:
    """Refuse to start a run whose areas are over budget under a 'stop' policy."""
    if policy != "stop" or not areas:
        return
    hit = sorted(set(areas) & set(exceeded_areas(conn)))
    if hit:
        raise SystemExit(
            "business area(s) over budget: " + ", ".join(hit) +
            " — ingestion held; raise the budget or wait for the next period")


def _resolve_doc_areas(conn, doc_id: str) -> list[str]:
    row = conn.execute(
        "SELECT business_areas FROM pro_documents WHERE id = %s", (doc_id,)
    ).fetchone()
    if row and row[0]:
        return list(row[0])
    row = conn.execute(
        "SELECT business_areas FROM pro_queue WHERE doc_id = %s "
        "AND business_areas IS NOT NULL ORDER BY id DESC LIMIT 1", (doc_id,)
    ).fetchone()
    return list(row[0]) if row and row[0] else []


def record_spend(conn, doc_id: str, tokens: int, count_doc: bool = True) -> None:
    """Split one flush's tokens evenly across the document's areas (remainder
    to the first tag), accumulate the current-period ledger, and raise deduped
    warning/exceeded alerts. Untagged documents stay 'unattributed'."""
    if tokens <= 0:
        return
    tags = _resolve_doc_areas(conn, doc_id)
    if not tags:
        return
    rows = conn.execute(
        "SELECT id, name, budget_tokens, budget_period, warn_pct "
        "FROM pro_business_areas WHERE name = ANY(%s)", (tags,)
    ).fetchall()
    n = len(rows)
    if not n:
        return
    base, rem = divmod(tokens, n)
    for i, (aid, name, budget, period, warn) in enumerate(rows):
        share = base + (rem if i == 0 else 0)
        if share <= 0:
            continue
        start = period_start(period)
        spent = conn.execute(
            "INSERT INTO pro_area_spend(area_id, period_start, tokens, docs) "
            "VALUES (%s,%s,%s,%s) ON CONFLICT (area_id, period_start) DO UPDATE SET "
            "tokens=pro_area_spend.tokens+EXCLUDED.tokens, "
            "docs=pro_area_spend.docs+EXCLUDED.docs RETURNING tokens",
            (aid, start, share, 1 if count_doc else 0),
        ).fetchone()[0]
        if not budget:
            continue
        for kind, crossed in (("warning", spent >= budget * warn / 100.0),
                              ("exceeded", spent >= budget)):
            if not crossed:
                continue
            ins = conn.execute(
                "INSERT INTO pro_area_alerts(area_id, period_start, kind) "
                "VALUES (%s,%s,%s) ON CONFLICT DO NOTHING RETURNING area_id",
                (aid, start, kind),
            ).fetchone()
            if ins:
                db.audit(conn, f"area_budget_{kind}",
                         {"area": name, "period_start": start.isoformat(),
                          "tokens": int(spent), "budget_tokens": budget}, "budget")


def held_count(conn) -> int:
    """Queued documents held because a 'stop' source's area is over budget."""
    over = exceeded_areas(conn)
    if not over:
        return 0
    return conn.execute(
        "SELECT count(*) FROM pro_queue WHERE status='queued' "
        "AND over_budget_policy='stop' AND business_areas && %s::text[]",
        (over,),
    ).fetchone()[0]


def area_usage(conn, periods: int = 6) -> dict:
    """Per-area spend history (last N period boundaries) plus unattributed
    tokens over the last 30 days for legacy/untagged documents."""
    out = []
    for s in budget_status(conn):
        start = date.fromisoformat(s["period_start"])
        starts = [_shift_period(s["budget_period"], start, i) for i in range(periods)]
        rows = {r[0]: (int(r[1]), int(r[2])) for r in conn.execute(
            "SELECT period_start, tokens, docs FROM pro_area_spend "
            "WHERE area_id=%s AND period_start = ANY(%s)", (s["id"], starts)
        ).fetchall()}
        hist = [{"period_start": d.isoformat(),
                 "tokens": rows.get(d, (0, 0))[0], "docs": rows.get(d, (0, 0))[1]}
                for d in starts]
        out.append({**s, "history": hist})
    unattributed = conn.execute(
        "SELECT coalesce(sum(u.total_tokens), 0) FROM pro_doc_usage u "
        "LEFT JOIN pro_documents d ON d.id = u.doc_id "
        "LEFT JOIN pro_queue q ON q.doc_id = u.doc_id "
        "WHERE u.at > now() - interval '30 days' "
        "AND coalesce(d.business_areas, q.business_areas) IS NULL"
    ).fetchone()[0]
    return {"areas": out, "unattributed_tokens_30d": int(unattributed)}
