# SPDX-License-Identifier: AGPL-3.0-or-later
"""Phase 1 self-correction: verification stage, contradiction detection, feedback."""

from dataclasses import replace

import pytest

from docgraph_pro import db, history
from docgraph_pro.pipeline import ingest_paths

from conftest import FakeEmbedder, requires_pg

pytestmark = requires_pg

EV = "The committee reviewed the proposal and recorded attendance."


@pytest.fixture
def doc(tmp_path):
    p = tmp_path / "prose.md"
    p.write_text("Title: Prose\n" + EV + "\n", encoding="utf-8")
    return p


def _llm(entailed):
    from docgraph.models import ChunkExtraction, DocMeta, Entity, Relation

    def llm(text, schema, system):
        if schema is DocMeta:
            return DocMeta(title="Prose", doc_type="other")
        if getattr(schema, "__name__", "") == "Verdicts":
            n = text.count("\n") + 1
            return schema(verdicts=[
                {"index": i, "entailed": entailed, "corrected_predicate": None,
                 "reason": "test"} for i in range(n)
            ])
        return ChunkExtraction(
            entities=[Entity(name="committee", type="Organisation")],
            relations=[Relation(subject="committee", predicate="references",
                                object="proposal", evidence=EV)],
        )

    return llm


def _mock_judge(monkeypatch, entailed):
    def fake_judge(llm, ontology, items, batch=8):
        return {i: {"entailed": entailed, "corrected_predicate": None, "reason": "test"}
                for i in range(len(items))}
    monkeypatch.setattr("docgraph_pro.refine._judge", fake_judge)


def _fact(conn, subject, object_, evidence, conf):
    return conn.execute(
        "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence, status, confidence) "
        "VALUES ('d1',%s,'references',%s,%s,'candidate',%s) RETURNING id",
        (subject, object_, evidence, conf),
    ).fetchone()[0]


def test_verify_guard_keeps_well_grounded_reject(conn, settings, monkeypatch):
    from docgraph_pro import selfcorrect
    from docgraph_pro.ontology import Ontology

    conn.execute("INSERT INTO pro_documents(id, sha256, title) VALUES ('d1','s1','T')")
    # subject+object fully anchored in evidence -> a judge reject is a false-negative
    fid = _fact(conn, "committee", "proposal", EV, 0.9)
    conn.commit()
    _mock_judge(monkeypatch, False)
    rate = selfcorrect.verify_facts(conn, "d1", None, Ontology(), settings)
    assert rate == 1.0  # kept by the grounding guard
    assert conn.execute(
        "SELECT count(*) FROM pro_reviews WHERE fact_id=%s AND action='rejected'", (fid,)
    ).fetchone()[0] == 0
    assert any(f["verdict"] == "accepted" and "grounding guard" in (f["reason"] or "")
               for f in db.feedback_list(conn))


def test_verify_consensus_quarantines_weak_reject(conn, settings, monkeypatch):
    from docgraph_pro import selfcorrect
    from docgraph_pro.ontology import Ontology

    conn.execute("INSERT INTO pro_documents(id, sha256, title) VALUES ('d1','s1','T')")
    # weakly grounded (coverage 0.5 < guard 0.8): consensus confirms -> quarantine
    fid = _fact(conn, "committee members", "proposal document", EV, 0.9)
    conn.commit()
    _mock_judge(monkeypatch, False)
    rate = selfcorrect.verify_facts(conn, "d1", None, Ontology(), settings)
    assert rate == 0.0
    rev = conn.execute(
        "SELECT action, reviewer FROM pro_reviews WHERE fact_id=%s ORDER BY id DESC LIMIT 1",
        (fid,),
    ).fetchone()
    assert rev == ("rejected", "auto-verify")
    assert any(f["source"] == "auto-verify" and f["verdict"] == "rejected"
               for f in db.feedback_list(conn))


def test_verify_targets_low_confidence_first(conn, settings, monkeypatch):
    from docgraph_pro import selfcorrect
    from docgraph_pro.ontology import Ontology

    conn.execute("INSERT INTO pro_documents(id, sha256, title) VALUES ('d1','s1','T')")
    hi = _fact(conn, "committee", "proposal", EV, 0.9)
    lo = _fact(conn, "committee", "attendance", EV, 0.3)
    conn.commit()
    _mock_judge(monkeypatch, True)
    s = replace(settings, verify_sample=1)
    selfcorrect.verify_facts(conn, "d1", None, Ontology(), s)
    fb_facts = {f["fact_id"] for f in db.feedback_list(conn) if f["source"] == "auto-verify"}
    assert lo in fb_facts and hi not in fb_facts  # only the least-confident judged


def test_resolve_contradictions_by_confidence(conn, settings):
    from docgraph_pro import selfcorrect

    conn.execute("INSERT INTO pro_documents(id, sha256, title) VALUES ('d1','s1','T')")
    hi = _fact(conn, "Staff", "25 days", EV, 0.9)
    lo = _fact(conn, "Staff", "27 days", EV, 0.5)
    conn.commit()
    db.detect_contradictions(conn)
    conn.commit()
    resolved = selfcorrect.resolve_contradictions(conn)
    assert len(resolved) == 1 and resolved[0]["kept"] == hi and resolved[0]["rejected"] == lo
    assert conn.execute(
        "SELECT count(*) FROM pro_reviews WHERE fact_id=%s AND action='rejected'", (lo,)
    ).fetchone()[0] == 1
    assert db.contradictions_list(conn, open_only=True) == []  # resolved


def test_resolve_contradictions_ambiguous_stays_open(conn, settings):
    from docgraph_pro import selfcorrect

    conn.execute("INSERT INTO pro_documents(id, sha256, title) VALUES ('d1','s1','T')")
    _fact(conn, "Staff", "25 days", EV, 0.7)
    _fact(conn, "Staff", "27 days", EV, 0.7)  # equal confidence, no dates -> ambiguous
    conn.commit()
    db.detect_contradictions(conn)
    conn.commit()
    assert selfcorrect.resolve_contradictions(conn) == []
    assert len(db.contradictions_list(conn, open_only=True)) == 1


def test_verify_accepts_entailed(conn, settings, doc, embedder):
    s = replace(settings, verify_on_ingest=True)
    reports = ingest_paths([str(doc)], s, embedder=embedder, llm=_llm(True))
    doc_id = reports[0].doc_id
    fid = conn.execute("SELECT id FROM pro_facts WHERE doc_id=%s", (doc_id,)).fetchone()[0]
    assert conn.execute(
        "SELECT count(*) FROM pro_reviews WHERE fact_id=%s AND action='rejected'", (fid,)
    ).fetchone()[0] == 0
    assert any(f["source"] == "auto-verify" and f["verdict"] == "accepted"
               for f in db.feedback_list(conn))
    m = [x for x in db.doc_metrics(conn, doc_id) if x["kind"] == "verify"][0]
    assert m["verified_rate"] == 1.0


def test_contradiction_detection(conn, settings):
    conn.execute("INSERT INTO pro_documents(id, sha256, title) VALUES ('d1','s1','T')")
    conn.execute(
        "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence, status) VALUES "
        "('d1','Staff','entitled_to','25 days','ev','candidate'),"
        "('d1','Staff','entitled_to','27 days','ev','candidate')"
    )
    conn.commit()
    new = db.detect_contradictions(conn)
    assert len(new) == 1
    assert new[0]["subject"] == "staff" and new[0]["predicate"] == "entitled_to"
    assert db.detect_contradictions(conn) == []  # deduplicated
    listed = db.contradictions_list(conn)
    assert listed and listed[0]["object_a"] != listed[0]["object_b"]


def test_human_review_records_feedback(conn, settings, doc, embedder):
    reports = ingest_paths([str(doc)], settings, embedder=embedder, llm=_llm(True))
    doc_id = reports[0].doc_id
    fid = conn.execute("SELECT id FROM pro_facts WHERE doc_id=%s", (doc_id,)).fetchone()[0]
    history.review_fact(conn, fid, "rejected", "wrong source", reviewer="alice")
    fb = db.feedback_list(conn)
    assert any(f["source"] == "human" and f["verdict"] == "rejected"
               and f["reason"] == "wrong source" for f in fb)


def test_selfcorrect_api(conn, settings, doc, embedder, monkeypatch):
    from fastapi.testclient import TestClient

    from docgraph_pro import api

    ingest_paths([str(doc)], settings, embedder=embedder, llm=_llm(True))
    conn.execute(
        "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence, status) "
        "SELECT doc_id, subject, predicate, 'other proposal', evidence, 'candidate' "
        "FROM pro_facts LIMIT 1"
    )
    conn.commit()
    db.detect_contradictions(conn)
    conn.commit()
    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    app = api.create_app(settings)
    with TestClient(app) as client:
        assert client.get("/contradictions").json()
        assert isinstance(client.get("/feedback").json(), list)


def _doc_fact(conn, doc_id, subject, predicate, object_, evidence, conf=0.7):
    conn.execute(
        "INSERT INTO pro_documents(id, sha256, title) VALUES (%s,%s,'T') "
        "ON CONFLICT (id) DO NOTHING", (doc_id, "sha-" + doc_id)
    )
    return conn.execute(
        "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence, status, confidence) "
        "VALUES (%s,%s,%s,%s,%s,'candidate',%s) RETURNING id",
        (doc_id, subject, predicate, object_, evidence, conf),
    ).fetchone()[0]


def test_corroboration_links_agreeing_facts(conn, settings):
    f1 = _doc_fact(conn, "d1", "Staff", "entitled_to", "25 days", "ev one")
    f2 = _doc_fact(conn, "d2", "Staff", "entitled_to", "25 days", "ev two")
    conn.commit()
    new = db.detect_corroboration(conn)
    conn.commit()
    assert len(new) == 1
    canonical = min(f1, f2)
    assert new[0]["fact_id"] == canonical
    counts = db.corroboration_counts(conn)
    assert counts.get(canonical) == 1
    listed = db.corroboration_list(conn)
    assert listed and listed[0]["sources"] == 1
    # detecting again is idempotent
    assert db.detect_corroboration(conn) == []


def test_corroboration_ignores_conflicting_objects(conn, settings):
    _doc_fact(conn, "d1", "Staff", "entitled_to", "25 days", "ev one")
    _doc_fact(conn, "d2", "Staff", "entitled_to", "27 days", "ev two")
    conn.commit()
    assert db.detect_corroboration(conn) == []
    assert db.corroboration_counts(conn) == {}


def test_literal_objects_are_not_graph_nodes(conn, settings):
    from docgraph_pro import analytics

    _doc_fact(conn, "d1", "Staff", "entitled_to", "25 days", "Staff get 25 days.")
    _doc_fact(conn, "d1", "Staff", "references", "Leave Policy", "Staff see Leave Policy.")
    conn.commit()
    g = analytics.build_graph(conn)
    assert "Staff" in g.nodes and "Leave Policy" in g.nodes
    assert "25 days" not in g.nodes  # value leaf -> attribute, not a node
    lits = g.nodes["Staff"].get("literals", [])
    assert any(lit["object"] == "25 days" for lit in lits)
