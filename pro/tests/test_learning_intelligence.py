# SPDX-License-Identifier: AGPL-3.0-or-later
"""Autonomous + richer-signal learning and reliable reasoning: negatives,
feature calibration, active-learning strategies, improve cycle, filtered inference."""

from docgraph_pro import confidence, db, improve, learning, reasoning

from conftest import requires_pg

pytestmark = requires_pg


def _fact(conn, s, p, o, conf=0.7, doc="d1", ev="ev"):
    conn.execute(
        "INSERT INTO pro_documents(id, sha256, title, doc_type) VALUES (%s,%s,'T','policy') "
        "ON CONFLICT (id) DO NOTHING", (doc, "sha-" + doc)
    )
    return conn.execute(
        "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence, status, confidence) "
        "VALUES (%s,%s,%s,%s,%s,'candidate',%s) RETURNING id",
        (doc, s, p, o, ev, conf),
    ).fetchone()[0]


def test_mine_negatives_and_prompt(conn):
    fid = _fact(conn, "Staff", "entitled_to", "99 weeks sabbatical", conf=0.4)
    db.record_feedback(conn, "d1", fid, "human", "Staff", "entitled_to",
                       "99 weeks sabbatical", "ev", "rejected", reason="not in policy")
    conn.commit()
    n = learning.mine_negatives(conn)
    assert n >= 1
    negs = learning.negative_examples(conn, "policy", k=2)
    assert negs and negs[0]["object"] == "99 weeks sabbatical"
    prompt = learning.build_prompt("policy", examples=[], negatives=negs)
    assert "Do NOT extract" in prompt and "99 weeks sabbatical" in prompt


def test_feature_calibration_trains_and_applies(conn):
    # 12 labeled facts: well-grounded accepted, weak rejected
    for i in range(6):
        ev = "All permanent staff are entitled to 25 days of annual leave per leave year."
        fid = _fact(conn, "Staff", "entitled_to", f"25 days {i}", conf=0.9, ev=ev)
        db.record_feedback(conn, "d1", fid, "human", "Staff", "entitled_to",
                           f"25 days {i}", ev, "accepted")
    for i in range(6):
        fid = _fact(conn, "Staff", "entitled_to", f"99 weeks {i}", conf=0.4, ev="short")
        db.record_feedback(conn, "d1", fid, "human", "Staff", "entitled_to",
                           f"99 weeks {i}", "short", "rejected")
    conn.commit()
    model = confidence.learn_feature_calibration(conn)
    assert model and model["n"] == 12
    assert 0.0 <= model["accuracy"] <= 1.0
    loaded = confidence.load_feature_model(conn)
    assert loaded is not None
    known = frozenset({"entitled_to"})
    good = confidence.relation_features(
        "Staff", "entitled_to", "25 days",
        "All permanent staff are entitled to 25 days of annual leave per leave year.",
        0.9, known, 0)
    bad = confidence.relation_features("Staff", "entitled_to", "99 weeks", "short", 0.4, known, 0)
    assert confidence.feature_confidence(good, loaded) > confidence.feature_confidence(bad, loaded)


def test_review_queue_uncertainty_and_committee(conn):
    mid = _fact(conn, "Staff", "references", "Mid", conf=0.5)
    _fact(conn, "Staff", "references", "High", conf=0.95)
    _fact(conn, "Staff", "references", "Low", conf=0.1)
    conn.commit()
    uq = improve.review_queue(conn, limit=3, strategy="uncertainty")
    assert uq[0]["id"] == mid  # nearest the boundary first
    assert uq[0]["strategy"] == "uncertainty"
    # committee: a fact with disagreeing verdicts
    db.record_feedback(conn, "d1", mid, "judge", "Staff", "references", "Mid", "ev", "rejected")
    db.record_feedback(conn, "d1", mid, "human", "Staff", "references", "Mid", "ev", "accepted")
    conn.commit()
    cq = improve.review_queue(conn, limit=5, strategy="committee")
    assert any(f["id"] == mid for f in cq)


def test_improve_cycle(conn):
    fid = _fact(conn, "Staff", "entitled_to", "25 days", conf=0.9)
    db.record_feedback(conn, "d1", fid, "human", "Staff", "entitled_to", "25 days", "ev", "accepted")
    conn.commit()
    summary = improve.improve_cycle(conn)
    assert {"learn", "routing", "ml_routing", "drift"} <= set(summary)
    assert "negatives_mined" in summary["learn"]


def test_inference_confidence_filter(conn):
    _fact(conn, "A", "part_of", "B", conf=0.3)
    _fact(conn, "B", "part_of", "C", conf=0.3)
    conn.commit()
    # low-confidence sources are filtered out -> no derived edge
    assert reasoning.infer_relations(conn, min_confidence=0.7) == []
    # lowering the threshold allows inference, weighted by source confidence
    new = reasoning.infer_relations(conn, min_confidence=0.2)
    triples = {(r["subject"], r["predicate"], r["object"]) for r in new}
    assert ("A", "part_of", "C") in triples
    derived = next(r for r in new if (r["subject"], r["predicate"], r["object"]) == ("A", "part_of", "C"))
    assert derived["confidence"] <= 0.3  # bounded by weakest source x rule weight
