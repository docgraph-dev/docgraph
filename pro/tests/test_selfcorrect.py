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


def test_verify_quarantines_unentailed(conn, settings, doc, embedder):
    s = replace(settings, verify_on_ingest=True, verify_sample=8)
    reports = ingest_paths([str(doc)], s, embedder=embedder, llm=_llm(False))
    doc_id = reports[0].doc_id
    fid = conn.execute("SELECT id FROM pro_facts WHERE doc_id=%s", (doc_id,)).fetchone()[0]
    rev = conn.execute(
        "SELECT action, reviewer FROM pro_reviews WHERE fact_id=%s ORDER BY id DESC LIMIT 1",
        (fid,),
    ).fetchone()
    assert rev == ("rejected", "auto-verify")
    fb = db.feedback_list(conn)
    assert any(f["source"] == "auto-verify" and f["verdict"] == "rejected" for f in fb)
    m = [x for x in db.doc_metrics(conn, doc_id) if x["kind"] == "verify"][0]
    assert m["verified_rate"] == 0.0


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
    monkeypatch.setattr(api, "get_embedder", lambda s: FakeEmbedder())
    app = api.create_app(settings)
    with TestClient(app) as client:
        assert client.get("/contradictions").json()
        assert isinstance(client.get("/feedback").json(), list)
