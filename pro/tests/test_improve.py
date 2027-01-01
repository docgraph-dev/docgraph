# SPDX-License-Identifier: AGPL-3.0-or-later
"""Phase 3 self-improvement: eval history, champion/challenger promotion gate,
cost-aware routing, drift monitoring, active-learning review queue."""

from docgraph_pro import improve

from conftest import requires_pg

pytestmark = requires_pg


def _metrics(strict_f1=0.8, relaxed_f1=0.9):
    return {
        "precision": strict_f1, "recall": strict_f1, "f1": strict_f1,
        "relaxed": {"precision": relaxed_f1, "recall": relaxed_f1, "f1": relaxed_f1},
    }


def _eval(conn, model="m", relaxed_f1=0.9, latency=10.0, strict_f1=0.8):
    return improve.record_evaluation(
        conn, model, _metrics(strict_f1, relaxed_f1), latency, n_docs=5,
        config={"mode": "gate"},
    )


def test_record_evaluation_and_list(conn):
    eid = _eval(conn, model="qwen-3b", relaxed_f1=0.72, latency=12.5)
    conn.commit()
    rows = improve.evaluations_list(conn)
    assert rows and rows[0]["id"] == eid
    assert rows[0]["model"] == "qwen-3b"
    assert abs(rows[0]["relaxed_f1"] - 0.72) < 1e-6
    assert abs(rows[0]["latency_s"] - 12.5) < 1e-6
    assert rows[0]["n_docs"] == 5


def test_promote_first_champion(conn):
    eid = _eval(conn, relaxed_f1=0.7, latency=10.0)
    conn.commit()
    assert improve.current_champion(conn) is None
    res = improve.promote(conn, eid)
    assert res["promoted"] is True
    champ = improve.current_champion(conn)
    assert champ["eval_id"] == eid
    assert abs(champ["relaxed_f1"] - 0.7) < 1e-6


def test_promote_rejects_worse_f1(conn):
    champ = _eval(conn, model="champ", relaxed_f1=0.9, latency=10.0)
    improve.promote(conn, champ)
    worse = _eval(conn, model="worse", relaxed_f1=0.6, latency=5.0)
    conn.commit()
    res = improve.promote(conn, worse)
    assert res["promoted"] is False
    assert improve.current_champion(conn)["eval_id"] == champ


def test_promote_rejects_latency_regression(conn):
    champ = _eval(conn, model="champ", relaxed_f1=0.8, latency=10.0)
    improve.promote(conn, champ)
    # better F1 but 3x slower -> outside the 1.2x latency budget
    slow = _eval(conn, model="slow", relaxed_f1=0.95, latency=30.0)
    conn.commit()
    res = improve.promote(conn, slow)
    assert res["promoted"] is False
    assert improve.current_champion(conn)["eval_id"] == champ


def test_promote_accepts_better_within_budget(conn):
    champ = _eval(conn, model="champ", relaxed_f1=0.8, latency=10.0)
    improve.promote(conn, champ)
    better = _eval(conn, model="better", relaxed_f1=0.9, latency=11.0)
    conn.commit()
    res = improve.promote(conn, better)
    assert res["promoted"] is True
    cur = improve.current_champion(conn)
    assert cur["eval_id"] == better
    # old champion deactivated, exactly one active
    n = conn.execute("SELECT count(*) FROM pro_champions WHERE active").fetchone()[0]
    assert n == 1


def test_promote_force_overrides_gate(conn):
    champ = _eval(conn, model="champ", relaxed_f1=0.9, latency=10.0)
    improve.promote(conn, champ)
    worse = _eval(conn, model="worse", relaxed_f1=0.5, latency=50.0)
    conn.commit()
    res = improve.promote(conn, worse, force=True)
    assert res["promoted"] is True
    assert improve.current_champion(conn)["eval_id"] == worse


def _doc(conn, doc_id, doc_type):
    conn.execute(
        "INSERT INTO pro_documents(id, sha256, title, doc_type) VALUES (%s,%s,'T',%s)",
        (doc_id, "sha-" + doc_id, doc_type),
    )


def _metric(conn, doc_id, tier, verified_rate, n=1):
    for _ in range(n):
        conn.execute(
            "INSERT INTO pro_doc_metrics(doc_id, kind, extraction_tier, verified_rate, "
            "facts_final) VALUES (%s,'ingest',%s,%s,3)",
            (doc_id, tier, verified_rate),
        )


def test_learn_routing_prefers_accurate_tier(conn):
    _doc(conn, "d1", "policy")
    _metric(conn, "d1", "regex", 0.5, n=2)
    _metric(conn, "d1", "llm", 0.9, n=2)
    conn.execute("INSERT INTO pro_stage_times(doc_id, run_id, stage, seconds) "
                 "VALUES ('d1','r','extract',2.0),('d1','r','write',1.0)")
    conn.commit()
    rows = improve.learn_routing(conn)
    assert {r["tier"] for r in rows} == {"regex", "llm"}
    # llm is far more accurate; regex (0.5) is below the 95% accuracy floor
    assert improve.routing_for(conn, "policy") == "llm"
    assert improve.skip_cheap_tiers(conn, "policy") is True


def test_routing_keeps_cheap_tier_when_accurate(conn):
    _doc(conn, "d1", "policy")
    _metric(conn, "d1", "regex", 0.9, n=2)
    _metric(conn, "d1", "llm", 0.92, n=2)
    conn.execute("INSERT INTO pro_stage_times(doc_id, run_id, stage, seconds) "
                 "VALUES ('d1','r','extract',2.0),('d1','r','write',1.0)")
    conn.commit()
    improve.learn_routing(conn)
    # regex within 95% of best and far cheaper -> keep the cheap tier
    assert improve.routing_for(conn, "policy") == "regex"
    assert improve.skip_cheap_tiers(conn, "policy") is False


def test_skip_cheap_requires_prior_cheap_trial(conn):
    _doc(conn, "d1", "policy")
    _metric(conn, "d1", "llm", 0.9, n=2)  # only LLM ever tried
    conn.execute("INSERT INTO pro_stage_times(doc_id, run_id, stage, seconds) "
                 "VALUES ('d1','r','extract',2.0),('d1','r','write',1.0)")
    conn.commit()
    improve.learn_routing(conn)
    assert improve.routing_for(conn, "policy") == "llm"
    # never measured a cheap tier -> must not skip it
    assert improve.skip_cheap_tiers(conn, "policy") is False


def test_routing_for_unknown_type(conn):
    assert improve.routing_for(conn, "nonexistent") is None
    assert improve.skip_cheap_tiers(conn, "nonexistent") is False


def test_drift_report_flags_degradation(conn):
    _doc(conn, "d1", "policy")
    # historical baseline: high verified-rate, well outside the recent window
    for _ in range(8):
        conn.execute(
            "INSERT INTO pro_doc_metrics(doc_id, kind, verified_rate, mean_conf, at) "
            "VALUES ('d1','ingest',0.95,0.9, now() - interval '10 hours')"
        )
    # recent: sharply lower verified-rate
    for _ in range(2):
        conn.execute(
            "INSERT INTO pro_doc_metrics(doc_id, kind, verified_rate, mean_conf) "
            "VALUES ('d1','ingest',0.4,0.5)"
        )
    conn.commit()
    report = improve.drift_report(conn, recent_minutes=120)
    assert report["degraded"] is True
    assert report["verified_drop"] > 0.1
    assert report["recent_n"] == 2


def test_drift_report_stable(conn):
    _doc(conn, "d1", "policy")
    for _ in range(4):
        conn.execute(
            "INSERT INTO pro_doc_metrics(doc_id, kind, verified_rate, mean_conf) "
            "VALUES ('d1','ingest',0.9,0.9)"
        )
    conn.commit()
    report = improve.drift_report(conn, recent_minutes=120)
    assert report["degraded"] is False


def test_review_queue_orders_by_confidence(conn):
    _doc(conn, "d1", "policy")
    for conf, obj in [(0.9, "high"), (0.3, "low"), (0.6, "mid")]:
        conn.execute(
            "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence, "
            "status, confidence) VALUES ('d1','Staff','entitled_to',%s,'ev','accepted',%s)",
            (obj, conf),
        )
    conn.commit()
    queue = improve.review_queue(conn, limit=10)
    assert [q["object"] for q in queue] == ["low", "mid", "high"]
    assert queue[0]["confidence"] == 0.3


def _ml_metric(conn, doc_id, tier, escalated):
    conn.execute(
        "INSERT INTO pro_doc_metrics(doc_id, kind, extraction_tier, escalated, facts_final) "
        "VALUES (%s,'ingest',%s,%s,3)",
        (doc_id, tier, escalated),
    )


def test_wilson_upper_properties():
    # upper bound is above the raw proportion and bounded by 1
    assert improve._wilson_upper(2, 10, 1.96) > 0.2
    assert improve._wilson_upper(2, 10, 1.96) <= 1.0
    # zero successes still has a positive upper bound (uncertainty), shrinking with n
    assert 0 < improve._wilson_upper(0, 5, 1.96) < 0.5
    assert improve._wilson_upper(0, 50, 1.96) < improve._wilson_upper(0, 5, 1.96)
    # no observations -> fully uncertain
    assert improve._wilson_upper(0, 0, 1.96) == 1.0


def test_learn_ml_routing_confident_low_skips(conn):
    _doc(conn, "d1", "low")
    for _ in range(8):
        _ml_metric(conn, "d1", "llm", True)          # 0 wins, 8 escalations
    _doc(conn, "d2", "high")
    for _ in range(6):
        _ml_metric(conn, "d2", "gliner", False)      # 6 wins
    for _ in range(2):
        _ml_metric(conn, "d2", "llm", True)          # 2 escalations
    conn.commit()
    rows = {r["doc_type"]: r for r in improve.learn_ml_routing(conn)}
    assert rows["low"]["skip"] is True               # upper bound confidently < 0.3
    assert rows["low"]["upper_bound"] < 0.3
    assert rows["high"]["skip"] is False             # effective tier kept
    assert improve.skip_ml(conn, "low") is True
    assert improve.skip_ml(conn, "high") is False


def test_learn_ml_routing_borderline_is_conservative(conn):
    _doc(conn, "d1", "medical")
    _ml_metric(conn, "d1", "gliner", False)          # 1 win
    for _ in range(2):
        _ml_metric(conn, "d1", "llm", True)          # 2 escalations (raw 0.33)
    conn.commit()
    r = next(x for x in improve.learn_ml_routing(conn) if x["doc_type"] == "medical")
    assert abs(r["win_rate"] - 1 / 3) < 1e-6
    # raw 0.33 < 0.5, but the Wilson upper bound is not confidently low -> keep running
    assert r["upper_bound"] > 0.5
    assert r["skip"] is False
    assert improve.skip_ml(conn, "medical") is False


def test_learn_ml_routing_shrinks_toward_prior(conn):
    _doc(conn, "d1", "common")
    for _ in range(5):
        _ml_metric(conn, "d1", "gliner", False)      # 5 wins
    for _ in range(5):
        _ml_metric(conn, "d1", "llm", True)          # 5 escalations -> prior ~0.45
    _doc(conn, "d2", "rare")
    _ml_metric(conn, "d2", "llm", True)              # 0 wins, 1 try (raw 0.0)
    conn.commit()
    rows = {r["doc_type"]: r for r in improve.learn_ml_routing(conn)}
    rare = rows["rare"]
    assert rare["win_rate"] == 0.0
    assert rare["win_rate_adj"] > 0.0                # shrunk toward the global prior
    assert rare["skip"] is False                     # one observation is not evidence
    assert improve.skip_ml(conn, "unknown") is False  # no data


def test_learn_ml_routing_keeps_effective_tier(conn):
    _doc(conn, "d1", "policy")
    for _ in range(4):
        _ml_metric(conn, "d1", "gliner", False)      # 4 wins
    _ml_metric(conn, "d1", "llm", True)              # 1 escalation
    conn.commit()
    improve.learn_ml_routing(conn)
    assert improve.skip_ml(conn, "policy") is False   # 0.8 win rate


def test_cheap_tiers_skip_ml_bypasses_gliner(monkeypatch):
    from docgraph.models import ChunkExtraction

    from docgraph_pro import cascade
    from docgraph_pro.config import Settings
    from docgraph_pro.ontology import Ontology

    calls = []
    monkeypatch.setattr(cascade, "gliner_available", lambda: True)

    def fake_gliner(md, ont, model):
        calls.append(1)
        return ChunkExtraction(entities=[], relations=[]), 0

    monkeypatch.setattr(cascade, "gliner_extract", fake_gliner)
    s = Settings(cascade_ml=True)
    ont = Ontology.load()
    md = "Some medical prose about melanoma and immune checkpoint inhibitors."
    # regex fails on this prose; skip_ml must bypass GLiNER entirely
    assert cascade.cheap_tiers(md, "medical", s, ont, skip_ml=True) is None
    assert calls == []
    # without the skip, the ML tier is consulted
    cascade.cheap_tiers(md, "medical", s, ont, skip_ml=False)
    assert calls == [1]


def test_learn_calibration(conn):
    from docgraph_pro import confidence

    _doc(conn, "d1", "policy")
    for conf, action in [(0.9, "accepted"), (0.9, "accepted"),
                         (0.3, "rejected"), (0.3, "rejected")]:
        fid = conn.execute(
            "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence, status, confidence) "
            "VALUES ('d1','S','entitled_to','O','ev','accepted',%s) RETURNING id", (conf,)
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO pro_reviews(fact_id, action, reason, reviewer) VALUES (%s,%s,'t','x')",
            (fid, action),
        )
    conn.commit()
    bins = confidence.learn_calibration(conn, bins=5)
    high = next(b for b in bins if b["lo"] <= 0.9 < b["hi"])
    low = next(b for b in bins if b["lo"] <= 0.3 < b["hi"])
    assert high["accept_rate"] == 1.0
    assert low["accept_rate"] == 0.0
    assert confidence.apply_calibration(0.9, bins) == 1.0
    assert confidence.apply_calibration(0.3, bins) == 0.0
    assert confidence.apply_calibration(0.5, bins) == 0.5  # no-data bin -> raw
    assert confidence.apply_calibration(0.7, []) == 0.7    # no calibration -> raw


def test_review_queue_impact_prioritizes_central(conn):
    _doc(conn, "d1", "policy")

    def fact(s, o, conf):
        conn.execute(
            "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence, status, confidence) "
            "VALUES ('d1',%s,'references',%s,'ev','accepted',%s)", (s, o, conf))

    for s in ["A", "B", "C", "D"]:
        fact(s, "Hub", 0.9)        # Hub is central (in-degree 4)
    fact("Hub", "X", 0.3)          # low-confidence fact about central Hub
    fact("Leaf", "Y", 0.3)         # low-confidence fact about peripheral Leaf
    conn.commit()
    q = improve.review_queue(conn, limit=10, impact=True)
    objs = [f["object"] for f in q]
    assert objs.index("X") < objs.index("Y")   # central low-conf ranks first
    assert "urgency" in q[0] and "impact" in q[0]
    assert "calibrated_confidence" in q[0]
    # default mode stays a plain confidence ordering with no impact fields
    plain = improve.review_queue(conn, limit=10)
    assert "urgency" not in plain[0]
