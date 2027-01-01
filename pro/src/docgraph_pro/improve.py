# SPDX-License-Identifier: AGPL-3.0-or-later
"""Phase 3 self-improvement: measure -> compare -> promote -> route -> monitor.

- evaluation history: every `pro evaluate` run is recorded with metrics, latency
  and config, so accuracy/cost trends are queryable over time.
- champion/challenger: the best config is the champion; a challenger is promoted
  only if it beats the champion on relaxed F1 AND stays within a latency budget
  (no silent regression). Promotion is auditable and reversible.
- cost-aware routing: per document type, learn which cascade tier gives the best
  accuracy-per-cost from recorded metrics; the cascade can skip tiers unlikely
  to help.
- drift monitoring: compare recent verified-rate/confidence against the historical
  baseline and flag degradation.
- active learning: surface the lowest-confidence facts most worth human review.
"""

import json
import math

from . import db


def record_evaluation(conn, model: str, metrics: dict, latency_s: float,
                      n_docs: int, config: dict | None = None,
                      prompt_version: str = "v1") -> int:
    row = conn.execute(
        "INSERT INTO pro_evaluations(model, prompt_version, config, strict_f1, "
        "relaxed_f1, strict_p, strict_r, relaxed_p, relaxed_r, latency_s, n_docs) "
        "VALUES (%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (model, prompt_version, json.dumps(config or {}),
         metrics.get("f1"), metrics.get("relaxed", {}).get("f1"),
         metrics.get("precision"), metrics.get("recall"),
         metrics.get("relaxed", {}).get("precision"),
         metrics.get("relaxed", {}).get("recall"), latency_s, n_docs),
    ).fetchone()[0]
    db.audit(conn, "evaluate", {"eval_id": row, "model": model,
                                "relaxed_f1": metrics.get("relaxed", {}).get("f1")}, "evaluator")
    return row


def evaluations_list(conn, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        "SELECT id, at, model, prompt_version, strict_f1, relaxed_f1, relaxed_p, "
        "relaxed_r, latency_s, n_docs FROM pro_evaluations ORDER BY id DESC LIMIT %s",
        (limit,),
    ).fetchall()
    return [
        {"id": i, "at": at.isoformat(), "model": m, "prompt_version": pv,
         "strict_f1": sf, "relaxed_f1": rf, "relaxed_p": rp, "relaxed_r": rr,
         "latency_s": lat, "n_docs": n}
        for i, at, m, pv, sf, rf, rp, rr, lat, n in rows
    ]


def current_champion(conn) -> dict | None:
    row = conn.execute(
        "SELECT id, at, eval_id, model, config, relaxed_f1, latency_s "
        "FROM pro_champions WHERE active ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not row:
        return None
    return {"id": row[0], "at": row[1].isoformat(), "eval_id": row[2], "model": row[3],
            "config": row[4], "relaxed_f1": row[5], "latency_s": row[6]}


def promote(conn, eval_id: int, latency_budget: float = 1.2, force: bool = False) -> dict:
    """Promote an evaluation to champion iff it beats the current champion on
    relaxed F1 and stays within latency_budget x champion latency."""
    ev = conn.execute(
        "SELECT model, config, relaxed_f1, latency_s FROM pro_evaluations WHERE id = %s",
        (eval_id,),
    ).fetchone()
    if not ev:
        raise SystemExit(f"No evaluation {eval_id}")
    model, config, f1, lat = ev
    champ = current_champion(conn)
    if champ and not force:
        better = (f1 or 0) > (champ["relaxed_f1"] or 0)
        within = (lat or 0) <= (champ["latency_s"] or 0) * latency_budget
        if not (better and within):
            return {"promoted": False,
                    "reason": f"challenger F1 {f1} vs champion {champ['relaxed_f1']}; "
                              f"latency {lat} vs budget {(champ['latency_s'] or 0) * latency_budget:.1f}"}
    conn.execute("UPDATE pro_champions SET active = FALSE WHERE active")
    row = conn.execute(
        "INSERT INTO pro_champions(eval_id, model, config, relaxed_f1, latency_s, active) "
        "VALUES (%s,%s,%s::jsonb,%s,%s,TRUE) RETURNING id",
        (eval_id, model, json.dumps(config or {}), f1, lat),
    ).fetchone()[0]
    db.audit(conn, "promote", {"champion_id": row, "eval_id": eval_id, "model": model,
                               "relaxed_f1": f1}, "evaluator")
    conn.commit()
    return {"promoted": True, "champion_id": row, "model": model, "relaxed_f1": f1}


def learn_routing(conn) -> list[dict]:
    """Per doc_type, score each tier by accuracy (verified/gate rate) and cost
    (mean extract+write seconds); store the best accuracy-per-cost tier."""
    rows = conn.execute(
        """
        SELECT d.doc_type, m.extraction_tier,
               avg(coalesce(m.verified_rate, m.gate_rate)) AS acc,
               avg(m.facts_final) AS facts, count(*) AS n
        FROM pro_doc_metrics m JOIN pro_documents d ON d.id = m.doc_id
        WHERE m.kind = 'ingest' AND d.doc_type IS NOT NULL
        GROUP BY d.doc_type, m.extraction_tier
        """
    ).fetchall()
    cost = {}
    for stage, secs in conn.execute(
        "SELECT stage, avg(seconds) FROM pro_stage_times GROUP BY stage"
    ).fetchall():
        cost[stage] = secs
    base_cost = (cost.get("extract", 0) + cost.get("write", 0)) or 1.0
    out = []
    for doc_type, tier, acc, facts, n in rows:
        tier_cost = base_cost * (3.0 if tier == "big_llm" else 1.0 if tier == "llm" else 0.1)
        conn.execute(
            "INSERT INTO pro_routing(doc_type, tier, accuracy, cost_s, n) "
            "VALUES (%s,%s,%s,%s,%s) ON CONFLICT (doc_type, tier) DO UPDATE SET "
            "accuracy=EXCLUDED.accuracy, cost_s=EXCLUDED.cost_s, n=EXCLUDED.n, updated_at=now()",
            (doc_type, tier, acc, tier_cost, n),
        )
        out.append({"doc_type": doc_type, "tier": tier, "accuracy": acc,
                    "cost_s": tier_cost, "n": n})
    conn.commit()
    return out


def routing_for(conn, doc_type: str | None) -> str | None:
    """Recommended cheapest tier meeting an accuracy floor for this doc_type."""
    rows = conn.execute(
        "SELECT tier, accuracy, cost_s FROM pro_routing WHERE doc_type = %s "
        "ORDER BY accuracy DESC, cost_s ASC",
        (doc_type,),
    ).fetchall()
    if not rows:
        return None
    best_acc = rows[0][1] or 0
    acceptable = [r for r in rows if (r[1] or 0) >= best_acc * 0.95]
    acceptable.sort(key=lambda r: r[2] or 0)
    return acceptable[0][0] if acceptable else rows[0][0]


def skip_cheap_tiers(conn, doc_type: str | None) -> bool:
    """True when learned routing says the LLM tier is the best accuracy-per-cost
    for this doc_type AND cheap tiers were actually tried before (so we are not
    skipping tiers we have never measured). Lets the cascade skip work that
    history shows will only escalate."""
    rec = routing_for(conn, doc_type)
    if rec not in ("llm", "big_llm"):
        return False
    tried = conn.execute(
        "SELECT 1 FROM pro_routing WHERE doc_type = %s AND tier IN ('regex','gliner') LIMIT 1",
        (doc_type,),
    ).fetchone()
    return tried is not None


def _wilson_upper(successes: float, n: float, z: float) -> float:
    """Upper bound of the Wilson score interval for a binomial proportion.

    Unlike a normal approximation it stays sane for small n and p near 0/1."""
    if n <= 0:
        return 1.0
    p = successes / n
    z2 = z * z
    denom = 1 + z2 / n
    center = (p + z2 / (2 * n)) / denom
    margin = (z / denom) * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n))
    return min(1.0, center + margin)


def learn_ml_routing(conn, prior_strength: float = 2.0, win_threshold: float = 0.5,
                     confidence: float = 0.80) -> list[dict]:
    """Learn, per doc_type, whether the ML (GLiNER) tier is worth running.

    The ML tier only runs when regex fails; it 'wins' if its output clears the
    cascade gate, otherwise the document escalates to the LLM. win_rate =
    gliner_wins / (gliner_wins + escalations).

    Robust to small samples two ways:
    - Cold-start shrinkage: the per-type rate is shrunk toward the global prior
      (overall win-rate) with `prior_strength` pseudo-observations, so a type with
      little data borrows the fleet's experience instead of trusting 1–2 flips.
    - Uncertainty: we skip only when the Wilson UPPER bound (at `confidence`) of
      the shrunk rate is below `win_threshold` — i.e. even the optimistic estimate
      is low. This is deliberately conservative: a borderline type keeps running
      the ML tier until the evidence is convincing, rather than skipping on noise.

    win_threshold defaults to 0.5 on cost grounds: the ML tier costs ~49 s/doc and
    only pays off when it wins often (break-even ~0.8 vs the LLM it replaces), so
    skipping a type confidently below 0.5 is sound and avoids costly overhead.

    Regex is unaffected (it is cheap); only the costly ML step is bypassed.
    Tunable: raise win_threshold or lower confidence to skip more eagerly."""
    from scipy.stats import norm

    z = float(norm.ppf((1 + confidence) / 2))
    rows = conn.execute(
        """
        SELECT d.doc_type,
               count(*) FILTER (WHERE m.extraction_tier = 'gliner') AS won,
               count(*) FILTER (WHERE m.extraction_tier = 'llm' AND m.escalated) AS escalated
        FROM pro_doc_metrics m JOIN pro_documents d ON d.id = m.doc_id
        WHERE m.kind = 'ingest' AND d.doc_type IS NOT NULL
        GROUP BY d.doc_type
        """
    ).fetchall()
    total_won = sum(w for _, w, _ in rows)
    total_tried = sum(w + e for _, w, e in rows)
    prior = total_won / total_tried if total_tried else 0.5
    out = []
    for doc_type, won, escalated in rows:
        tried = won + escalated
        win_rate = won / tried if tried else None
        n_eff = tried + prior_strength
        adj = (won + prior_strength * prior) / n_eff
        ub = _wilson_upper(won + prior_strength * prior, n_eff, z)
        skip = ub < win_threshold
        conn.execute(
            "INSERT INTO pro_ml_routing(doc_type, win_rate, win_rate_adj, upper_bound, "
            "tried, won, skip) VALUES (%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (doc_type) DO UPDATE SET win_rate=EXCLUDED.win_rate, "
            "win_rate_adj=EXCLUDED.win_rate_adj, upper_bound=EXCLUDED.upper_bound, "
            "tried=EXCLUDED.tried, won=EXCLUDED.won, skip=EXCLUDED.skip, updated_at=now()",
            (doc_type, win_rate, adj, ub, tried, won, skip),
        )
        out.append({"doc_type": doc_type, "win_rate": win_rate, "win_rate_adj": adj,
                    "upper_bound": ub, "tried": tried, "won": won, "skip": skip})
    conn.commit()
    return out


def ml_routing_list(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT doc_type, win_rate, win_rate_adj, upper_bound, tried, won, skip "
        "FROM pro_ml_routing ORDER BY tried DESC, doc_type"
    ).fetchall()
    return [{"doc_type": dt, "win_rate": wr, "win_rate_adj": adj, "upper_bound": ub,
             "tried": t, "won": w, "skip": s}
            for dt, wr, adj, ub, t, w, s in rows]


def skip_ml(conn, doc_type: str | None) -> bool:
    """True when learned routing says the ML tier rarely wins for this doc_type,
    so the cascade should skip straight from regex to the LLM."""
    row = conn.execute(
        "SELECT skip FROM pro_ml_routing WHERE doc_type = %s", (doc_type,)
    ).fetchone()
    return bool(row and row[0])


def drift_report(conn, recent_minutes: int = 120, audit: bool = True) -> dict:
    """Compare recent verified-rate/confidence against the historical baseline.

    audit=False makes this read-only (for dashboard polling); the alert is then
    raised only by an explicit monitor invocation, not on every refresh."""
    recent = conn.execute(
        "SELECT avg(verified_rate), avg(mean_conf), count(*) FROM pro_doc_metrics "
        "WHERE at > now() - (%s || ' minutes')::interval AND verified_rate IS NOT NULL",
        (recent_minutes,),
    ).fetchone()
    base = conn.execute(
        "SELECT avg(verified_rate), avg(mean_conf), count(*) FROM pro_doc_metrics "
        "WHERE verified_rate IS NOT NULL"
    ).fetchone()
    r_v, r_c, r_n = recent
    b_v, b_c, b_n = base
    drift = (b_v - r_v) if (b_v is not None and r_v is not None) else None
    degraded = drift is not None and drift > 0.1
    if degraded and audit:
        db.audit(conn, "drift_alert", {"verified_drop": round(drift, 3),
                                       "recent": r_v, "baseline": b_v}, "monitor")
    return {"recent_verified": r_v, "baseline_verified": b_v,
            "recent_conf": r_c, "baseline_conf": b_c,
            "recent_n": r_n, "baseline_n": b_n,
            "verified_drop": drift, "degraded": degraded}


def review_queue(conn, limit: int = 50, impact: bool = False,
                 strategy: str = "confidence", show_sensitive: bool = True) -> list[dict]:
    """Active learning: facts most worth human review, by sampling strategy.

    - confidence (default): lowest-confidence visible facts (fast SQL; dashboard).
    - uncertainty: facts nearest the decision boundary (confidence ~0.5) — the
      corrections that teach the most per human effort.
    - committee: facts where feedback verdicts disagree (judge vs human, etc.).
    - impact (or impact=True): urgency = (1 - calibrated confidence) weighted by
      graph centrality, so low-confidence facts about central entities surface first.
    The heavier strategies are for on-demand CLI/API use."""
    from .search import _rows_to_hits

    if impact:
        strategy = "impact"
    p = db.defaults(conn, None, None, show_sensitive=show_sensitive)

    if strategy == "committee":
        ids = [r[0] for r in conn.execute(
            "SELECT fact_id FROM pro_feedback WHERE fact_id IS NOT NULL "
            "GROUP BY fact_id HAVING count(DISTINCT verdict) > 1"
        )]
        if not ids:
            return []
        rows = conn.execute(
            f"""
            {db.CHAIN_CTE}
            SELECT {db.FACT_COLUMNS}
            FROM pro_facts f {db.VISIBILITY} AND f.id = ANY(%(ids)s)
            ORDER BY f.confidence ASC LIMIT %(limit)s
            """,
            {**p, "ids": ids, "limit": limit},
        ).fetchall()
        out = []
        for h in _rows_to_hits(rows):
            d = h.as_dict()
            d["strategy"] = "committee"
            out.append(d)
        return out

    order = ("abs(f.confidence - 0.5) ASC, f.id DESC" if strategy == "uncertainty"
             else "f.confidence ASC, f.id DESC")
    fetch = limit * 5 if strategy == "impact" else limit
    rows = conn.execute(
        f"""
        {db.CHAIN_CTE}
        SELECT {db.FACT_COLUMNS}
        FROM pro_facts f {db.VISIBILITY}
        ORDER BY {order} LIMIT %(limit)s
        """,
        {**p, "limit": fetch},
    ).fetchall()
    hits = _rows_to_hits(rows)
    if strategy == "confidence":
        return [h.as_dict() for h in hits]
    if strategy == "uncertainty":
        out = []
        for h in hits:
            d = h.as_dict()
            d["uncertainty"] = round(1.0 - abs(h.confidence - 0.5) * 2, 3)
            d["strategy"] = "uncertainty"
            out.append(d)
        return out

    # impact: calibrated confidence x centrality
    import networkx as nx

    from . import analytics, confidence
    from .ontology import Ontology

    model = confidence.load_feature_model(conn)
    cal = confidence.calibration_map(conn)
    counts = db.corroboration_counts(conn)
    known = frozenset(Ontology.load().predicates)
    g = analytics.build_graph(conn, show_sensitive=show_sensitive)
    simple = nx.DiGraph()
    for u, v in g.edges():
        if u != v:
            simple.add_edge(u, v)
    cent = nx.pagerank(simple) if simple.number_of_edges() else {}
    maxc = max(cent.values()) if cent else 0.0
    out = []
    for h in hits:
        n_src = counts.get(h.id, 0)
        if model:
            feats = confidence.relation_features(
                h.subject, h.predicate, h.object, h.evidence, h.confidence, known, n_src)
            conf = confidence.feature_confidence(feats, model)
        else:
            base = confidence.corroborated_confidence(h.confidence, n_src)
            conf = confidence.apply_calibration(base, cal)
        imp = (max(cent.get(h.subject, 0.0), cent.get(h.object, 0.0)) / maxc) if maxc else 0.0
        d = h.as_dict()
        d["corroboration"] = n_src
        d["calibrated_confidence"] = round(conf, 3)
        d["impact"] = round(imp, 3)
        d["urgency"] = round((1 - conf) * (0.5 + 0.5 * imp), 3)
        d["strategy"] = "impact"
        out.append(d)
    out.sort(key=lambda d: d["urgency"], reverse=True)
    return out[:limit]


def improve_cycle(conn, settings=None) -> dict:
    """One autonomous improvement cycle: re-mine the feedback store (aliases,
    positive + negative examples, binned + feature calibration), re-learn cost-aware
    and ML-tier routing, check drift, and adapt run profiles (learn defaults per
    doc_type x format, roll back degraded profiles, run budget-capped exploration
    trials). Designed to be called on a schedule."""
    from . import learning, profiles, runtime_config, vocab
    from .config import Settings

    learned = learning.learn(conn)
    routing = learn_routing(conn)
    ml_routing = learn_ml_routing(conn)
    drift = drift_report(conn, audit=True)
    if drift.get("degraded"):
        db.audit(conn, "drift_relearn",
                 {"verified_drop": drift.get("verified_drop")}, "auto-improve")
    # adaptive run profiles: autonomous within statistical safety gates
    cfg = runtime_config.get_config(conn)
    auto_apply = cfg.get("profiles.auto_apply")
    auto_apply = True if auto_apply is None else auto_apply
    min_sample = cfg.get("profiles.min_sample") or 8
    profile_changes = profiles.learn_profiles(conn, min_sample=min_sample,
                                              auto_apply=auto_apply)
    profile_rollbacks = profiles.check_drift(conn)
    trials = []
    if cfg.get("profiles.explore_enabled"):
        budget = cfg.get("profiles.explore_budget")
        budget = 200000 if budget is None else budget
        if settings is None:
            settings = runtime_config.effective_settings(Settings.from_env(), cfg)
        trials = profiles.explore(conn, settings, budget_tokens=budget,
                                  min_sample=min_sample, auto_apply=auto_apply)
    # vocabulary self-correction: mine OOV/mislink proposals for ontologist
    # review, and auto-rollback a degraded version once evidence is sufficient
    proposals = vocab.mine_proposals(conn)
    vocab_alerts = []
    for v in vocab.active_vocabularies(conn):
        rep = vocab.canary_report(conn, v["id"])
        if rep["verdict"] == "rollback" and rep["n_canary"] >= 20:
            rb = vocab.rollback(conn, v["name"], actor="auto-drift")
            vocab_alerts.append({"name": v["name"], "rolled_back_to": rb["active_version"],
                                 "reason": rep["reason"]})
    db.audit(conn, "improve_cycle",
             {"aliases": len(learned["aliases_promoted"]),
              "examples": learned["examples_mined"],
              "negatives": learned["negatives_mined"],
              "routing_rows": len(routing), "ml_rows": len(ml_routing),
              "drift_degraded": bool(drift.get("degraded")),
              "profile_changes": len(profile_changes),
              "profile_rollbacks": len(profile_rollbacks), "profile_trials": len(trials),
              "vocab_proposals": proposals, "vocab_rollbacks": len(vocab_alerts)}, "auto-improve")
    conn.commit()
    return {"learn": learned, "routing": routing, "ml_routing": ml_routing, "drift": drift,
            "profile_changes": profile_changes, "profile_rollbacks": profile_rollbacks,
            "profile_trials": trials,
            "vocab_proposals": proposals, "vocab_alerts": vocab_alerts}