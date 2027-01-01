# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stage B — self-correcting vocabulary loop: OOV signals, proposal mining,
approval -> new version, append-only relink, budgeted re-ingest orchestration.

Integration tests use the isolated test store (DOCGRAPH_PRO_TEST_DSN ->
docgraph_test, never the live fleet database).
"""

import pytest

from docgraph_pro import improve, vocab
from docgraph_pro.pipeline import ingest_paths

from conftest import requires_pg

pytestmark = requires_pg

NARROW = "term,aliases,type\nAnnual Leave,holiday,Concept\n"
EMPLOYEES = "term,aliases,type\nEmployees,staff|workers,Person\nAnnual Leave,holiday,Concept\n"
RENAMED = "term,aliases,type\nStaff,employees,Person\nAnnual Leave,holiday,Concept\n"


@pytest.fixture
def vocab_file(tmp_path):
    def make(content, name="v.csv"):
        p = tmp_path / name
        p.write_text(content, encoding="utf-8")
        return p
    return make


@pytest.fixture
def policy_factory(tmp_path):
    def make(i):
        p = tmp_path / f"policy{i}.md"
        p.write_text(
            f"Title: Leave Policy {i}\nEffective from: 2025-04-01\n"
            "All permanent staff are entitled to 25 days of annual leave per leave year.\n",
            encoding="utf-8",
        )
        return p
    return make


def test_oov_signals_accumulate(conn, settings, embedder, fake_llm, vocab_file, policy_factory):
    vocab.load_vocabulary(conn, vocab_file(NARROW), name="narrow")
    for i in range(3):
        ingest_paths([str(policy_factory(i))], settings, embedder=embedder, vocab_name="narrow")
    row = conn.execute(
        "SELECT hits, role FROM pro_vocab_oov WHERE vocab_name = 'narrow' AND surface = 'Staff'"
    ).fetchone()
    assert row is not None and row[0] == 3 and row[1] == "subject"


def test_mine_approve_apply_closes_the_loop(conn, settings, embedder, fake_llm,
                                           vocab_file, policy_factory):
    vocab.load_vocabulary(conn, vocab_file(NARROW), name="narrow")
    for i in range(3):
        ingest_paths([str(policy_factory(i))], settings, embedder=embedder, vocab_name="narrow")
    n = vocab.mine_proposals(conn, "narrow", min_count=3)
    assert n >= 1
    props = vocab.list_proposals(conn, "narrow")
    staff = next(p for p in props if p["surface"] == "Staff")
    assert staff["kind"] == "new_term"
    vocab.decide_proposal(conn, staff["id"], True)
    result = vocab.apply_proposals(conn, "narrow")
    assert result["applied"] == 1 and result["status"] == "active"  # additive auto-activates
    active = vocab.active_by_name(conn, "narrow")
    assert active["version"] == 2
    cache = vocab.vocab_cache(conn, active["id"])
    assert "staff" in cache["terms"]
    applied = vocab.list_proposals(conn, "narrow", status="applied")
    assert any(p["id"] == staff["id"] for p in applied)


def test_similar_surface_becomes_alias_proposal(conn, vocab_file):
    vocab.load_vocabulary(conn, vocab_file(EMPLOYEES), name="hr")
    conn.execute(
        "INSERT INTO pro_vocab_oov(vocab_name, surface, norm_surface, role, hits) "
        "VALUES ('hr','Employes','employes','subject',5)"
    )
    conn.commit()
    vocab.mine_proposals(conn, "hr", min_count=3)
    props = vocab.list_proposals(conn, "hr")
    p = next(x for x in props if x["surface"] == "Employes")
    assert p["kind"] == "new_alias" and p["target_term"] == "Employees"


def test_relink_is_append_only(conn, settings, embedder, fake_llm, vocab_file, policy_factory):
    from docgraph_pro import analytics

    vocab.load_vocabulary(conn, vocab_file(EMPLOYEES), name="hr")
    r = ingest_paths([str(policy_factory(0))], settings, embedder=embedder, vocab_name="hr")
    old = conn.execute(
        "SELECT id, subject FROM pro_facts WHERE doc_id = %s", (r[0].doc_id,)
    ).fetchone()
    assert old[1] == "Employees"
    v2 = vocab.load_vocabulary(conn, vocab_file(RENAMED, "v2.csv"), name="hr")
    assert v2["status"] == "staged"
    n = vocab.relink_facts(conn, v2["id"])
    assert n == 1
    new = conn.execute(
        "SELECT id, subject, supersedes, status FROM pro_facts WHERE supersedes = %s", (old[0],)
    ).fetchone()
    assert new[1] == "Staff" and new[3] == "accepted"
    # old row untouched; current truth is the corrected fact
    assert conn.execute(
        "SELECT subject FROM pro_facts WHERE id = %s", (old[0],)
    ).fetchone()[0] == "Employees"
    assert {h.subject for h in analytics.visible_facts(conn)} == {"Staff"}


def test_orchestration_modes_and_budget(conn, settings, embedder, fake_llm,
                                        vocab_file, policy_factory):
    vocab.load_vocabulary(conn, vocab_file(EMPLOYEES), name="hr")
    ingest_paths([str(policy_factory(0))], settings, embedder=embedder, vocab_name="hr")
    v2 = vocab.load_vocabulary(conn, vocab_file(RENAMED, "v2.csv"), name="hr")
    # linking-only change -> cheap relink, no LLM spend
    r = vocab.orchestrate_reingest(conn, settings, v2["id"])
    assert r["mode"] == "relink" and r["relinked"] == 1
    # forced re-extraction with a tiny budget -> staged, never silently spent
    r2 = vocab.orchestrate_reingest(conn, settings, v2["id"], budget_tokens=1,
                                    force_reextract=True)
    assert r2["mode"] == "staged" and r2["queued"] == 0


def test_improve_cycle_includes_vocab_loop(conn, settings, embedder, fake_llm,
                                          vocab_file, policy_factory):
    vocab.load_vocabulary(conn, vocab_file(NARROW), name="narrow")
    for i in range(3):
        ingest_paths([str(policy_factory(i))], settings, embedder=embedder, vocab_name="narrow")
    result = improve.improve_cycle(conn)
    assert "vocab_proposals" in result and "vocab_alerts" in result
    assert result["vocab_proposals"] >= 1
