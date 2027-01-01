# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stage A — vocabulary production governance: validation gates, staged
lifecycle with hybrid activation, rollback, impact analysis, canary binding.

Integration tests use the isolated test store (DOCGRAPH_PRO_TEST_DSN ->
docgraph_test, never the live fleet database).
"""

import pytest

from docgraph_pro import vocab
from docgraph_pro.pipeline import ingest_paths

from conftest import requires_pg

pytestmark = requires_pg

V1 = "term,aliases,type\nEmployees,staff|workers,Person\nAnnual Leave,holiday,Concept\n"
V2_ADDITIVE = ("term,aliases,type\nEmployees,staff|workers|perm staff,Person\n"
               "Annual Leave,holiday,Concept\nSick Leave,sickness absence,Concept\n")
V3_STRUCTURAL = "term,aliases,type\nStaff,employees,Person\nAnnual Leave,holiday,Requirement\n"
V_BAD_DUP = "term,aliases,type\nEmployees,staff,Person\nemployees,workers,Person\n"
V_BAD_ALIAS = ("term,aliases,type\nEmployees,staff,Person\n"
               "Annual Leave,Employees,Concept\n")


@pytest.fixture
def vocab_file(tmp_path):
    def make(content, name="v.csv"):
        p = tmp_path / name
        p.write_text(content, encoding="utf-8")
        return p
    return make


def test_validation_errors_reject_load(conn, vocab_file):
    r = vocab.load_vocabulary(conn, vocab_file(V_BAD_DUP), name="dup")
    assert r["status"] == "rejected"
    assert any("duplicate" in e for e in r["validation"]["errors"])
    assert vocab.active_by_name(conn, "dup") is None
    r2 = vocab.load_vocabulary(conn, vocab_file(V_BAD_ALIAS, "a.csv"), name="alias")
    assert r2["status"] == "rejected"
    assert any("collides" in e or "ambiguous" in e for e in r2["validation"]["errors"])


def test_hierarchy_cycle_detected(conn, vocab_file):
    p = vocab_file("term,aliases,type,broader\nA,,Concept,B\nB,,Concept,A\n", "cyc.csv")
    r = vocab.load_vocabulary(conn, p, name="cyc")
    assert r["status"] == "rejected"
    assert any("cycle" in e for e in r["validation"]["errors"])


def test_additive_auto_activates_structural_stages(conn, vocab_file):
    r1 = vocab.load_vocabulary(conn, vocab_file(V1), name="hr")
    assert r1["status"] == "active" and r1["validation"]["change_class"] == "initial"
    r2 = vocab.load_vocabulary(conn, vocab_file(V2_ADDITIVE, "v2.csv"), name="hr")
    assert r2["status"] == "active" and r2["validation"]["change_class"] == "additive"
    assert vocab.active_by_name(conn, "hr")["version"] == 2
    r3 = vocab.load_vocabulary(conn, vocab_file(V3_STRUCTURAL, "v3.csv"), name="hr")
    assert r3["status"] == "staged" and r3["validation"]["change_class"] == "structural"
    # staged does not displace the active version
    assert vocab.active_by_name(conn, "hr")["version"] == 2


def test_approve_reject_rollback(conn, vocab_file):
    r1 = vocab.load_vocabulary(conn, vocab_file(V1), name="hr")
    r3 = vocab.load_vocabulary(conn, vocab_file(V3_STRUCTURAL, "v3.csv"), name="hr")
    assert r3["status"] == "staged"
    vocab.approve_version(conn, r3["id"], actor="ontologist")
    assert vocab.active_by_name(conn, "hr")["version"] == 2  # v3 is version 2
    # rollback reactivates the superseded v1
    rb = vocab.rollback(conn, "hr")
    assert rb["active_version"] == 1
    assert vocab.active_by_name(conn, "hr")["id"] == r1["id"]
    # reject a staged version
    r4 = vocab.load_vocabulary(conn, vocab_file(V2_ADDITIVE, "v4.csv"), name="hr",
                               activate=False)
    assert r4["status"] == "staged"
    vocab.reject_version(conn, r4["id"])
    assert vocab.active_by_name(conn, "hr")["version"] == 1


def test_impact_analysis(conn, settings, embedder, fake_llm, vocab_file, tmp_path):
    vocab.load_vocabulary(conn, vocab_file(V1), name="hr")
    doc = tmp_path / "policy.md"
    doc.write_text(
        "Title: Leave Policy\nEffective from: 2025-04-01\n"
        "All permanent staff are entitled to 25 days of annual leave per leave year.\n",
        encoding="utf-8",
    )
    ingest_paths([str(doc)], settings, embedder=embedder, vocab_name="hr")
    # structural change: Employees -> Staff renames the linked subject
    r3 = vocab.load_vocabulary(conn, vocab_file(V3_STRUCTURAL, "v3.csv"), name="hr")
    impact = vocab.impact_analysis(conn, r3["id"], budget_tokens=1_000_000)
    assert impact["affected_docs"] >= 1
    assert impact["estimated_tokens"] >= impact["avg_tokens_per_doc"]
    assert impact["budget_ok"] is True
    assert impact["sample_relinks"] >= 1
    tight = vocab.impact_analysis(conn, r3["id"], budget_tokens=1)
    assert tight["budget_ok"] is False


def test_canary_binding_and_report(conn, settings, embedder, fake_llm, vocab_file, tmp_path):
    vocab.load_vocabulary(conn, vocab_file(V1), name="hr")
    staged = vocab.load_vocabulary(conn, vocab_file(V3_STRUCTURAL, "v3.csv"), name="hr")
    doc = tmp_path / "canary.md"
    doc.write_text(
        "Title: Canary Policy\nEffective from: 2025-04-01\n"
        "All permanent staff are entitled to 25 days of annual leave per leave year.\n",
        encoding="utf-8",
    )
    reports = ingest_paths([str(doc)], settings, embedder=embedder,
                           vocab_version=staged["id"])
    row = conn.execute(
        "SELECT vocab_version FROM pro_documents WHERE id = %s", (reports[0].doc_id,)
    ).fetchone()
    assert row[0] == staged["id"]
    report = vocab.canary_report(conn, staged["id"])
    assert report["n_canary"] == 1
    assert report["verdict"] in ("hold", "promote", "rollback")


def test_governance_api(conn, settings, vocab_file, monkeypatch):
    from fastapi.testclient import TestClient

    from conftest import FakeEmbedder
    from docgraph_pro import api

    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    with TestClient(api.create_app(settings)) as client:
        with open(vocab_file(V1), "rb") as f:
            r1 = client.post("/vocabularies", files={"file": ("v.csv", f, "text/csv")},
                             data={"name": "hr"})
        assert r1.json()["status"] == "active"
        with open(vocab_file(V3_STRUCTURAL, "v3.csv"), "rb") as f:
            r3 = client.post("/vocabularies", files={"file": ("v3.csv", f, "text/csv")},
                             data={"name": "hr"})
        vid = r3.json()["id"]
        assert r3.json()["status"] == "staged"
        assert client.get(f"/vocabularies/{vid}/validation").json()["change_class"] == "structural"
        assert "terms_removed" in client.get(f"/vocabularies/{vid}/diff").json()
        assert "affected_docs" in client.get(f"/vocabularies/{vid}/impact").json()
        assert client.post(f"/vocabularies/{vid}/approve").json()["status"] == "active"
        assert client.post("/vocabularies/rollback", json={"name": "hr"}).json()["active_version"] == 1
        allv = client.get("/vocabularies?all=true").json()
        assert len(allv) == 2
