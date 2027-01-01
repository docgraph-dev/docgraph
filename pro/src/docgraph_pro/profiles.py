# SPDX-License-Identifier: AGPL-3.0-or-later
"""Adaptive run profiles: self-learning defaults per type of run.

A profile bundles the levers that shape a run — tier policy, model, chunk size,
verification sample, cascade threshold — keyed by (doc_type, format) with
fallbacks (type, '*') -> ('*', '*'). Profiles are learned from measured outcomes
(verified/gate rate, tokens/doc, seconds/doc), applied autonomously within
statistical safety gates (Wilson bounds, minimum sample, no-regression), rolled
back on detected degradation, and improved via budget-capped exploration trials
that re-extract samples without writing facts. Admins can pin a profile to
freeze it. Every change is audited; nothing mutates fact rows.
"""

import json
import math
from pathlib import Path

from . import db

LEVERS = ("tier_policy", "model", "chunk_size", "verify_sample", "cascade_threshold")
ACC_TOLERANCE = 0.03      # allowed accuracy slack when buying speed
SPEED_GAIN = 0.85         # cost must drop to <=85% to qualify as a speed win
DRIFT_MARGIN = 0.05       # verified-rate drop that triggers rollback


def wilson_lower(successes: float, n: float, z: float = 1.96) -> float:
    if n <= 0:
        return 0.0
    p = successes / n
    z2 = z * z
    denom = 1 + z2 / n
    center = (p + z2 / (2 * n)) / denom
    margin = (z / denom) * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n))
    return max(0.0, center - margin)


def file_format(path) -> str:
    suf = Path(str(path)).suffix.lower().lstrip(".")
    return suf or "*"


def resolve(conn, doc_type: str | None, fmt: str | None) -> dict | None:
    """Active profile for a run type, with fallbacks. Returns the settings dict
    plus its id, or None when nothing is learned yet (env/global defaults)."""
    keys = []
    if doc_type:
        keys.append((doc_type, fmt or "*"))
        keys.append((doc_type, "*"))
    keys.append(("*", "*"))
    for dt, fm in keys:
        row = conn.execute(
            "SELECT id, settings FROM pro_run_profiles "
            "WHERE doc_type = %s AND format = %s AND status = 'active'",
            (dt, fm),
        ).fetchone()
        if row:
            s = dict(row[1] or {})
            s["profile_id"] = row[0]
            return s
    return None


def list_profiles(conn, include_history: bool = False) -> list[dict]:
    sql = ("SELECT id, doc_type, format, settings, metrics, score, status, pinned, created_at "
           "FROM pro_run_profiles ")
    if not include_history:
        sql += "WHERE status = 'active' "
    sql += "ORDER BY doc_type, format, id DESC"
    return [{"id": i, "doc_type": dt, "format": fm, "settings": s, "metrics": m,
             "score": sc, "status": st, "pinned": p, "created_at": at.isoformat()}
            for i, dt, fm, s, m, sc, st, p, at in conn.execute(sql).fetchall()]


def _activate(conn, doc_type, fmt, settings, metrics, score, actor) -> int:
    prev = conn.execute(
        "SELECT id FROM pro_run_profiles WHERE doc_type=%s AND format=%s AND status='active'",
        (doc_type, fmt),
    ).fetchone()
    if prev:
        # free the unique-active slot before inserting (partial unique index)
        conn.execute(
            "UPDATE pro_run_profiles SET status='superseded' WHERE id=%s", (prev[0],)
        )
    row = conn.execute(
        "INSERT INTO pro_run_profiles(doc_type, format, settings, metrics, score, status) "
        "VALUES (%s,%s,%s::jsonb,%s::jsonb,%s,'active') RETURNING id",
        (doc_type, fmt, json.dumps(settings), json.dumps(metrics), score),
    ).fetchone()[0]
    if prev:
        conn.execute(
            "UPDATE pro_run_profiles SET superseded_by=%s WHERE id=%s",
            (row, prev[0]),
        )
    db.audit(conn, "profile_activate", {"id": row, "doc_type": doc_type, "format": fmt,
                                        "settings": settings, "metrics": metrics}, actor)
    return row


def set_pinned(conn, profile_id: int, pinned: bool, actor: str = "admin") -> dict:
    conn.execute("UPDATE pro_run_profiles SET pinned=%s WHERE id=%s", (pinned, profile_id))
    db.audit(conn, "profile_pin" if pinned else "profile_unpin", {"id": profile_id}, actor)
    conn.commit()
    return {"id": profile_id, "pinned": pinned}


def _combo_metrics(conn, days: int = 30) -> dict:
    """Observed (doc_type, format, tier, model, chunk) combos with accuracy and
    cost, from recent ingests. Cost = tokens/doc + seconds/doc (normalized)."""
    rows = conn.execute(
        "SELECT m.doc_id, d.doc_type, coalesce(d.format, '*'), m.extraction_tier, "
        "coalesce(m.model, ''), coalesce(m.chunk_size, 0), "
        "coalesce(m.verified_rate, m.gate_rate), m.gate_rate, m.facts_final "
        "FROM pro_doc_metrics m JOIN pro_documents d ON d.id = m.doc_id "
        "WHERE m.kind = 'ingest' AND m.at > now() - (%s || ' days')::interval",
        (days,),
    ).fetchall()
    tokens = {did: float(t) for did, t in conn.execute(
        "SELECT doc_id, sum(total_tokens) FROM pro_doc_usage "
        "WHERE at > now() - (%s || ' days')::interval GROUP BY doc_id", (days,)
    ).fetchall()}
    secs = {did: float(s) for did, s in conn.execute(
        "SELECT doc_id, sum(seconds) FROM pro_stage_times "
        "WHERE stage IN ('extract', 'write') AND at > now() - (%s || ' days')::interval "
        "GROUP BY doc_id", (days,)
    ).fetchall()}
    combos: dict[tuple, dict] = {}
    for did, dt, fm, tier, model, chunk, acc, gate, facts in rows:
        if not dt:
            continue
        key = (dt, fm, tier, model, chunk)
        c = combos.setdefault(key, {"n": 0, "acc_sum": 0.0, "gate_sum": 0.0,
                                    "tok": 0.0, "sec": 0.0, "facts": 0.0})
        c["n"] += 1
        c["acc_sum"] += acc or 0.0
        c["gate_sum"] += gate or 0.0
        c["tok"] += tokens.get(did, 0)
        c["sec"] += secs.get(did, 0.0)
        c["facts"] += facts or 0
    for c in combos.values():
        n = c["n"]
        c["acc"] = c["acc_sum"] / n
        c["gate"] = c["gate_sum"] / n
        c["tok_per_doc"] = c["tok"] / n
        c["sec_per_doc"] = c["sec"] / n
        c["lower"] = wilson_lower(c["acc_sum"], n)
        # normalized cost: tokens dominate; seconds scaled to comparable units
        c["cost"] = c["tok_per_doc"] / 10000.0 + c["sec_per_doc"] / 60.0
    return combos


def _settings_from_combo(key, model_registry):
    dt, fm, tier, model, chunk = key
    policy = "llm" if tier in ("llm", "big_llm") else "auto"
    return {"tier_policy": policy,
            "model": model_registry.get(model),
            "chunk_size": chunk or None,
            "verify_sample": None,
            "cascade_threshold": None}


def learn_profiles(conn, min_sample: int = 8, auto_apply: bool = True,
                   actor: str = "auto-learn") -> list[dict]:
    """Learn the best observed lever combo per run type and (optionally) apply
    it when it clears the safety gates: enough samples, and either a confident
    accuracy gain or a material speed gain with no accuracy regression."""
    combos = _combo_metrics(conn)
    registry = {m["model_id"]: m["id"] for m in _list_models(conn)}
    by_key: dict[tuple, list] = {}
    for key, c in combos.items():
        by_key.setdefault((key[0], key[1]), []).append((key, c))
    changes = []
    for (dt, fm), candidates in by_key.items():
        eligible = [(k, c) for k, c in candidates if c["n"] >= min_sample]
        if not eligible:
            continue
        # accuracy-first: rank by Wilson lower bound; speed breaks near-ties
        eligible.sort(key=lambda kc: (-kc[1]["lower"], kc[1]["cost"]))
        best_key, best = eligible[0]
        current = conn.execute(
            "SELECT id, settings, metrics, pinned FROM pro_run_profiles "
            "WHERE doc_type=%s AND format=%s AND status='active'", (dt, fm),
        ).fetchone()
        settings = _settings_from_combo(best_key, registry)
        metrics = {"verified_rate": round(best["acc"], 4), "gate_rate": round(best["gate"], 4),
                   "tokens_per_doc": int(best["tok_per_doc"]),
                   "seconds_per_doc": round(best["sec_per_doc"], 2), "n": best["n"]}
        if current is None:
            if auto_apply:
                pid = _activate(conn, dt, fm, settings, metrics, best["lower"], actor)
                changes.append({"doc_type": dt, "format": fm, "profile_id": pid,
                                "reason": "initial profile", "metrics": metrics})
            continue
        if current[3]:  # pinned — frozen by admin
            continue
        cur_m = current[2] or {}
        cur_acc = cur_m.get("verified_rate", 0.0)
        cur_cost = cur_m.get("tokens_per_doc", 0) / 10000.0 + cur_m.get("seconds_per_doc", 0) / 60.0
        acc_gain = best["lower"] > cur_acc + 0.02
        speed_gain = (best["lower"] >= cur_acc - ACC_TOLERANCE
                      and best["cost"] <= cur_cost * SPEED_GAIN)
        if not (acc_gain or speed_gain):
            continue
        if auto_apply:
            pid = _activate(conn, dt, fm, settings, metrics, best["lower"], actor)
            changes.append({"doc_type": dt, "format": fm, "profile_id": pid,
                            "reason": "accuracy gain" if acc_gain else "speed gain",
                            "metrics": metrics})
    conn.commit()
    return changes


def _list_models(conn):
    from . import runtime_config

    return runtime_config.list_models(conn)


def check_drift(conn, recent: int = 50, actor: str = "auto-drift") -> list[dict]:
    """Roll back an active profile whose recent verified-rate has confidently
    degraded below its recorded baseline (pinned profiles are exempt)."""
    rollbacks = []
    for p in list_profiles(conn):
        if p["pinned"]:
            continue
        base = (p["metrics"] or {}).get("verified_rate")
        if base is None:
            continue
        rows = conn.execute(
            "SELECT coalesce(m.verified_rate, m.gate_rate) FROM pro_doc_metrics m "
            "JOIN pro_documents d ON d.id = m.doc_id "
            "WHERE m.kind='ingest' AND d.doc_type=%s AND coalesce(d.format,'*')=%s "
            "ORDER BY m.id DESC LIMIT %s",
            (p["doc_type"], p["format"], recent),
        ).fetchall()
        n = len(rows)
        if n < 10:
            continue
        acc_sum = sum(r[0] or 0.0 for r in rows)
        from .improve import _wilson_upper

        if _wilson_upper(acc_sum, n, 1.96) < base - DRIFT_MARGIN:
            prev = conn.execute(
                "SELECT id, settings, metrics FROM pro_run_profiles WHERE superseded_by=%s",
                (p["id"],),
            ).fetchone()
            if not prev:
                continue
            conn.execute("UPDATE pro_run_profiles SET status='superseded' WHERE id=%s", (p["id"],))
            conn.execute(
                "UPDATE pro_run_profiles SET status='active', superseded_by=NULL WHERE id=%s",
                (prev[0],),
            )
            db.audit(conn, "profile_rollback", {"from": p["id"], "to": prev[0],
                                                "doc_type": p["doc_type"],
                                                "recent_acc": acc_sum / n, "baseline": base}, actor)
            rollbacks.append({"doc_type": p["doc_type"], "format": p["format"],
                              "rolled_back_to": prev[0], "recent_acc": acc_sum / n,
                              "baseline": base})
    conn.commit()
    return rollbacks


def explore(conn, settings, budget_tokens: int = 200000, sample: int = 6,
            min_sample: int = 8, auto_apply: bool = True, actor: str = "auto-explore") -> list[dict]:
    """Budget-capped champion/challenger trials: re-extract a sample of recent
    docs with a mutated lever set (dry run — no facts written), compare Wilson
    bounds against the incumbent, and promote confident improvements."""
    from . import chunking, cost, queue, runtime_config
    from .cascade import judge_gate
    from .ontology import Ontology
    from .pipeline import _extract_chunk, _make_llm, pro_parse

    spent_today = int(conn.execute(
        "SELECT coalesce(sum(tokens_spent), 0) FROM pro_profile_trials "
        "WHERE created_at::date = current_date"
    ).fetchone()[0])
    ont = Ontology.load()
    results = []
    for p in list_profiles(conn):
        if p["pinned"] or (p["metrics"] or {}).get("n", 0) < min_sample:
            continue
        if spent_today >= budget_tokens:
            break
        cur = dict(p["settings"])
        challenger = dict(cur)
        # mutate one lever at a time (chunk size first — cheapest to trial)
        if cur.get("chunk_size") in (None, 12000):
            challenger["chunk_size"] = 6000
        elif cur.get("chunk_size") == 6000:
            challenger["chunk_size"] = 12000
        else:
            continue
        docs = conn.execute(
            "SELECT id, path FROM pro_documents WHERE doc_type=%s "
            "AND coalesce(format,'*')=%s ORDER BY ingested_at DESC LIMIT %s",
            (p["doc_type"], p["format"], sample),
        ).fetchall()
        if not docs:
            continue
        llm_cfg = runtime_config.resolve_llm(conn, settings, "extraction",
                                             override=challenger.get("model"))
        llm = _make_llm(settings, llm_config=llm_cfg)
        acc_sum, tok_total, tested = 0.0, 0, 0
        for did, path in docs:
            if spent_today + tok_total >= budget_tokens:
                break
            try:
                md, _sha = pro_parse(queue.map_path(path, settings))
            except Exception:
                continue
            xs = []
            with cost.attribute(did, "extract"):
                for ch in chunking.chunks(md, size=challenger["chunk_size"]):
                    try:
                        x, _n = _extract_chunk(llm, ch, p["doc_type"], ont)
                    except Exception:
                        continue  # a bad chunk never kills the trial
                    xs.append(x)
            usage = cost.flush(conn, did, run_id="explore")
            tok_total += usage["total_tokens"]
            merged = type(xs[0])(entities=[], relations=[r for x in xs for r in x.relations]) if xs else None
            if merged is None or not merged.relations:
                continue
            try:
                rate, _esc = judge_gate(merged, llm, ont, settings.judge_sample,
                                        settings.big_threshold)
            except Exception:
                continue
            acc_sum += rate
            tested += 1
        if tested < 3:
            continue
        ch_lower = wilson_lower(acc_sum, tested)
        inc_acc = (p["metrics"] or {}).get("verified_rate", 0.0)
        inc_n = (p["metrics"] or {}).get("n", min_sample)
        inc_lower = wilson_lower(inc_acc * inc_n, inc_n)
        verdict = "inconclusive"
        if ch_lower > inc_lower + 0.02:
            verdict = "promoted"
        elif ch_lower < inc_lower - 0.05:
            verdict = "rejected"
        conn.execute(
            "INSERT INTO pro_profile_trials(doc_type, format, challenger, incumbent, "
            "sample_docs, tokens_spent, challenger_acc, incumbent_acc, verdict) "
            "VALUES (%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s,%s,%s)",
            (p["doc_type"], p["format"], json.dumps(challenger), json.dumps(cur),
             tested, tok_total, acc_sum / tested, inc_acc, verdict),
        )
        spent_today += tok_total
        if verdict == "promoted" and auto_apply:
            metrics = dict(p["metrics"] or {})
            metrics.update({"verified_rate": round(acc_sum / tested, 4),
                            "tokens_per_doc": int(tok_total / tested), "n": tested})
            _activate(conn, p["doc_type"], p["format"], challenger, metrics, ch_lower, actor)
        results.append({"doc_type": p["doc_type"], "format": p["format"],
                        "verdict": verdict, "challenger_acc": acc_sum / tested,
                        "incumbent_acc": inc_acc, "tokens_spent": tok_total})
    conn.commit()
    return results


def list_trials(conn, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        "SELECT id, doc_type, format, challenger, incumbent, sample_docs, tokens_spent, "
        "challenger_acc, incumbent_acc, verdict, created_at FROM pro_profile_trials "
        "ORDER BY id DESC LIMIT %s", (limit,),
    ).fetchall()
    return [{"id": i, "doc_type": dt, "format": fm, "challenger": ch, "incumbent": inc,
             "sample_docs": n, "tokens_spent": t, "challenger_acc": ca, "incumbent_acc": ia,
             "verdict": v, "created_at": at.isoformat()}
            for i, dt, fm, ch, inc, n, t, ca, ia, v, at in rows]
