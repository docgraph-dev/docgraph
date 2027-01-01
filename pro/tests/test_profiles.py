# SPDX-License-Identifier: AGPL-3.0-or-later
"""Adaptive run profiles: learning gates (min sample, accuracy/speed gain,
no-regression), pinning, drift rollback, budget-capped exploration trials,
pipeline application, API role gating."""

from dataclasses import replace

import pytest

from docgraph_pro import improve, profiles

from conftest import FakeEmbedder, requires_pg

pytestmark = requires_pg


def test_wilson_lower_properties():
    # lower bound is below the raw proportion, non-negative, and tightens with n
    assert profiles.wilson_lower(8, 10) < 0.8
    assert profiles.wilson_lower(8, 10) >= 0.0
    assert profiles.wilson_lower(80, 100) > profiles.wilson_lower(8, 10)
    assert profiles.wilson_lower(0, 10) == 0.0
    assert profiles.wilson_lower(0, 0) == 0.0
    assert profiles.wilson_lower(10, 10) <= 1.0


def test_file_format():
    assert profiles.file_format("/x/y/Doc.PDF") == "pdf"
    assert profiles.file_format("notes.md") == "md"
    assert profiles.file_format("noextension") == "*"


def _seed_combo(conn, doc_type, fmt, tier, acc, n, chunk=12000, model=None,
                tokens=10000, secs=30.0):
    for i in range(n):
        did = f"{doc_type}-{fmt}-{tier}-{chunk}-{i}"
        conn.execute(
            "INSERT INTO pro_documents(id, sha256, title, doc_type, format) "
            "VALUES (%s,%s,'T',%s,%s)", (did, "sha-" + did, doc_type, fmt))
        conn.execute(
            "INSERT INTO pro_doc_metrics(doc_id, kind, extraction_tier, verified_rate, "
            "gate_rate, facts_final, chunk_size, model) "
            "VALUES (%s,'ingest',%s,%s,%s,3,%s,%s)",
            (did, tier, acc, acc, chunk, model))
        conn.execute(
            "INSERT INTO pro_doc_usage(doc_id, run_id, step, total_tokens) "
            "VALUES (%s,'r','extract',%s)", (did, tokens))
        conn.execute(
            "INSERT INTO pro_stage_times(doc_id, run_id, stage, seconds) "
            "VALUES (%s,'r','extract',%s),(%s,'r','write',0)", (did, secs, did))


def test_resolve_fallbacks(conn):
    assert profiles.resolve(conn, "policy", "pdf") is None
    p_exact = profiles._activate(conn, "policy", "pdf", {"chunk_size": 6000}, {}, 0.7, "t")
    p_type = profiles._activate(conn, "policy", "*", {"chunk_size": 9000}, {}, 0.6, "t")
    p_glob = profiles._activate(conn, "*", "*", {"chunk_size": 12000}, {}, 0.5, "t")
    conn.commit()
    assert profiles.resolve(conn, "policy", "pdf")["profile_id"] == p_exact
    assert profiles.resolve(conn, "policy", "md")["profile_id"] == p_type
    assert profiles.resolve(conn, "article", "pdf")["profile_id"] == p_glob
    assert profiles.resolve(conn, None, None)["profile_id"] == p_glob


def test_one_active_profile_per_key(conn):
    profiles._activate(conn, "policy", "md", {}, {}, 0.5, "t")
    conn.commit()
    with pytest.raises(Exception):
        conn.execute("INSERT INTO pro_run_profiles(doc_type, format) VALUES ('policy','md')")
    conn.rollback()
    # activation supersedes instead of violating the unique-active index
    p2 = profiles._activate(conn, "policy", "md", {}, {}, 0.6, "t")
    conn.commit()
    rows = profiles.list_profiles(conn)
    assert len(rows) == 1 and rows[0]["id"] == p2
    hist = profiles.list_profiles(conn, include_history=True)
    assert len(hist) == 2
    assert sum(1 for h in hist if h["status"] == "superseded") == 1


def test_learn_requires_min_sample(conn):
    _seed_combo(conn, "policy", "md", "llm", 1.0, 5)
    conn.commit()
    assert profiles.learn_profiles(conn, min_sample=8) == []
    assert profiles.resolve(conn, "policy", "md") is None


def test_learn_initial_profile(conn):
    _seed_combo(conn, "policy", "md", "llm", 0.9, 10, chunk=6000)
    conn.commit()
    changes = profiles.learn_profiles(conn)
    assert len(changes) == 1 and changes[0]["reason"] == "initial profile"
    p = profiles.resolve(conn, "policy", "md")
    assert p["tier_policy"] == "llm" and p["chunk_size"] == 6000
    # dry run applies nothing
    conn.execute("UPDATE pro_run_profiles SET status='superseded'")
    conn.commit()
    assert profiles.learn_profiles(conn, auto_apply=False) == []
    assert profiles.resolve(conn, "policy", "md") is None


def test_learn_accuracy_gain_supersedes(conn):
    profiles._activate(conn, "policy", "md", {"chunk_size": 12000},
                       {"verified_rate": 0.5, "tokens_per_doc": 10000,
                        "seconds_per_doc": 30, "n": 10}, 0.3, "t")
    conn.commit()
    _seed_combo(conn, "policy", "md", "llm", 1.0, 10, chunk=6000)
    conn.commit()
    changes = profiles.learn_profiles(conn)
    assert len(changes) == 1 and changes[0]["reason"] == "accuracy gain"
    assert profiles.resolve(conn, "policy", "md")["chunk_size"] == 6000


def test_learn_speed_gain_without_regression(conn):
    # incumbent: acc 0.9 but expensive (20k tokens + 60s per doc -> cost 3.0)
    profiles._activate(conn, "policy", "md", {"chunk_size": 12000},
                       {"verified_rate": 0.9, "tokens_per_doc": 20000,
                        "seconds_per_doc": 60, "n": 30}, 0.8, "t")
    conn.commit()
    # challenger: perfect accuracy, half the cost (10k tokens + 30s -> 1.5)
    _seed_combo(conn, "policy", "md", "llm", 1.0, 30, chunk=6000,
                tokens=10000, secs=30.0)
    conn.commit()
    changes = profiles.learn_profiles(conn)
    assert len(changes) == 1 and changes[0]["reason"] == "speed gain"


def test_learn_no_regression_gate(conn):
    profiles._activate(conn, "policy", "md", {"chunk_size": 12000},
                       {"verified_rate": 0.9, "tokens_per_doc": 10000,
                        "seconds_per_doc": 30, "n": 30}, 0.8, "t")
    conn.commit()
    # worse accuracy AND no cheaper -> must not replace the incumbent
    _seed_combo(conn, "policy", "md", "llm", 0.8, 30, chunk=6000)
    conn.commit()
    assert profiles.learn_profiles(conn) == []
    assert profiles.resolve(conn, "policy", "md")["chunk_size"] == 12000


def test_pinned_profile_is_frozen(conn):
    pid = profiles._activate(conn, "policy", "md", {"chunk_size": 12000},
                             {"verified_rate": 0.5, "tokens_per_doc": 10000,
                              "seconds_per_doc": 30, "n": 10}, 0.3, "t")
    profiles.set_pinned(conn, pid, True)
    _seed_combo(conn, "policy", "md", "llm", 1.0, 10, chunk=6000)
    conn.commit()
    assert profiles.learn_profiles(conn) == []
    assert profiles.resolve(conn, "policy", "md")["profile_id"] == pid
    profiles.set_pinned(conn, pid, False)
    assert len(profiles.learn_profiles(conn)) == 1


def _seed_recent(conn, doc_type, fmt, acc, n, prefix="recent"):
    for i in range(n):
        did = f"{prefix}-{doc_type}-{i}"
        conn.execute(
            "INSERT INTO pro_documents(id, sha256, title, doc_type, format) "
            "VALUES (%s,%s,'T',%s,%s)", (did, "sha-" + did, doc_type, fmt))
        conn.execute(
            "INSERT INTO pro_doc_metrics(doc_id, kind, verified_rate, gate_rate, facts_final) "
            "VALUES (%s,'ingest',%s,%s,3)", (did, acc, acc))


def test_check_drift_rolls_back(conn):
    p1 = profiles._activate(conn, "policy", "md", {"chunk_size": 12000},
                            {"verified_rate": 0.9, "n": 10}, 0.8, "t")
    profiles._activate(conn, "policy", "md", {"chunk_size": 6000},
                       {"verified_rate": 0.9, "n": 10}, 0.8, "t")
    conn.commit()
    _seed_recent(conn, "policy", "md", 0.3, 12)
    conn.commit()
    rbs = profiles.check_drift(conn)
    assert len(rbs) == 1 and rbs[0]["rolled_back_to"] == p1
    assert profiles.resolve(conn, "policy", "md")["profile_id"] == p1


def test_check_drift_skips_pinned_and_small_samples(conn):
    pid = profiles._activate(conn, "policy", "md", {}, {"verified_rate": 0.9, "n": 10},
                             0.8, "t")
    profiles.set_pinned(conn, pid, True)
    _seed_recent(conn, "policy", "md", 0.3, 12)
    conn.commit()
    assert profiles.check_drift(conn) == []          # pinned: exempt
    profiles.set_pinned(conn, pid, False)
    conn.execute("DELETE FROM pro_doc_metrics")
    _seed_recent(conn, "policy", "md", 0.3, 5, prefix="recent2")
    conn.commit()
    assert profiles.check_drift(conn) == []          # n < 10: not enough evidence


def _explore_env(conn, tmp_path, monkeypatch, judge_rate, n_docs=4):
    from docgraph.models import ChunkExtraction, Relation

    from docgraph_pro import cascade, cost, pipeline

    for i in range(n_docs):
        f = tmp_path / f"d{i}.md"
        f.write_text("body", encoding="utf-8")
        conn.execute(
            "INSERT INTO pro_documents(id, sha256, path, title, doc_type, format) "
            "VALUES (%s,%s,%s,'T','policy','md')", (f"d{i}", f"sha{i}", str(f)))
    conn.commit()
    x = ChunkExtraction(entities=[], relations=[Relation(
        subject="S", predicate="references", object="O", evidence="ev")])
    monkeypatch.setattr(pipeline, "pro_parse", lambda path: ("markdown", "sha"))
    monkeypatch.setattr(pipeline, "_extract_chunk", lambda llm, ch, dt, ont, **kw: (x, 1))
    monkeypatch.setattr(pipeline, "_make_llm", lambda s, **kw: (lambda *a: None))
    monkeypatch.setattr(cascade, "judge_gate", lambda *a, **kw: (judge_rate, False))
    monkeypatch.setattr(cost, "flush",
                        lambda c, did, run_id="": {"total_tokens": 50000, "steps": {}})


def test_explore_promotes_confident_challenger(conn, settings, tmp_path, monkeypatch):
    _explore_env(conn, tmp_path, monkeypatch, judge_rate=1.0)
    old = profiles._activate(conn, "policy", "md", {"chunk_size": 12000},
                             {"verified_rate": 0.5, "n": 8}, 0.3, "t")
    conn.commit()
    res = profiles.explore(conn, settings, budget_tokens=200000, sample=6)
    assert len(res) == 1 and res[0]["verdict"] == "promoted"
    assert res[0]["tokens_spent"] == 200000        # 4 docs x 50k, capped
    p = profiles.resolve(conn, "policy", "md")
    assert p["chunk_size"] == 6000 and p["profile_id"] != old
    trials = profiles.list_trials(conn)
    assert trials[0]["verdict"] == "promoted" and trials[0]["sample_docs"] == 4


def test_explore_rejects_worse_challenger(conn, settings, tmp_path, monkeypatch):
    _explore_env(conn, tmp_path, monkeypatch, judge_rate=0.0)
    pid = profiles._activate(conn, "policy", "md", {"chunk_size": 12000},
                             {"verified_rate": 0.5, "n": 8}, 0.3, "t")
    conn.commit()
    res = profiles.explore(conn, settings, budget_tokens=200000)
    assert len(res) == 1 and res[0]["verdict"] == "rejected"
    assert profiles.resolve(conn, "policy", "md")["profile_id"] == pid


def test_explore_survives_chunk_failures(conn, settings, tmp_path, monkeypatch):
    from docgraph.models import ChunkExtraction, Relation

    from docgraph_pro import pipeline

    _explore_env(conn, tmp_path, monkeypatch, judge_rate=1.0)
    x = ChunkExtraction(entities=[], relations=[Relation(
        subject="S", predicate="references", object="O", evidence="ev")])
    calls = {"n": 0}

    def flaky(llm, ch, dt, ont, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("completion length limit reached")
        return (x, 1)

    monkeypatch.setattr(pipeline, "_extract_chunk", flaky)
    profiles._activate(conn, "policy", "md", {"chunk_size": 12000},
                       {"verified_rate": 0.5, "n": 8}, 0.3, "t")
    conn.commit()
    res = profiles.explore(conn, settings, budget_tokens=200000)
    assert len(res) == 1                                  # trial completed despite failures
    assert res[0]["verdict"] == "promoted"


def test_explore_daily_budget_cap(conn, settings, tmp_path, monkeypatch):
    _explore_env(conn, tmp_path, monkeypatch, judge_rate=1.0)
    profiles._activate(conn, "policy", "md", {"chunk_size": 12000},
                       {"verified_rate": 0.5, "n": 8}, 0.3, "t")
    conn.execute("INSERT INTO pro_profile_trials(doc_type, format, tokens_spent) "
                 "VALUES ('policy','md',200000)")
    conn.commit()
    assert profiles.explore(conn, settings, budget_tokens=200000) == []


def test_explore_skips_pinned(conn, settings, tmp_path, monkeypatch):
    _explore_env(conn, tmp_path, monkeypatch, judge_rate=1.0)
    pid = profiles._activate(conn, "policy", "md", {"chunk_size": 12000},
                             {"verified_rate": 0.5, "n": 8}, 0.3, "t")
    profiles.set_pinned(conn, pid, True)
    assert profiles.explore(conn, settings, budget_tokens=200000) == []


def test_ingest_applies_learned_profile(conn, settings, tmp_path, embedder, fake_llm):
    from docgraph_pro.pipeline import ingest_paths

    doc = tmp_path / "leave.md"
    doc.write_text("Title: Leave\nAll staff are entitled to 25 days of annual leave.\n",
                   encoding="utf-8")
    profiles._activate(conn, "policy", "md",
                       {"tier_policy": "llm", "chunk_size": 6000},
                       {"verified_rate": 0.9, "n": 10}, 0.8, "t")
    conn.commit()
    reports = ingest_paths([str(doc)], replace(settings, cascade=True), embedder=embedder)
    assert reports[0].status == "ingested"
    fmt = conn.execute("SELECT format FROM pro_documents").fetchone()[0]
    assert fmt == "md"
    tier, reason, chunk, model = conn.execute(
        "SELECT extraction_tier, reprocess_reason, chunk_size, model "
        "FROM pro_doc_metrics WHERE kind='ingest'").fetchone()
    assert tier == "llm" and reason == "profile: llm policy"
    assert chunk == 6000 and model


def test_improve_cycle_adapts_profiles(conn, settings, monkeypatch):
    from docgraph_pro import runtime_config

    monkeypatch.setattr(runtime_config, "get_config",
                        lambda c, force=False: {"profiles.explore_enabled": False})
    _seed_combo(conn, "policy", "md", "llm", 1.0, 10)
    conn.commit()
    summary = improve.improve_cycle(conn, settings=settings)
    assert summary["profile_changes"]
    assert summary["profile_rollbacks"] == [] and summary["profile_trials"] == []
    assert profiles.resolve(conn, "policy", "md") is not None


@pytest.fixture
def rbac_settings(settings):
    return replace(settings, dashboard_password="bootpw")


@pytest.fixture
def app(rbac_settings, monkeypatch):
    from docgraph_pro import api

    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    return api.create_app(rbac_settings)


def test_profiles_api_gating(app, conn):
    from fastapi.testclient import TestClient

    with TestClient(app) as admin:
        assert admin.post("/login", json={"username": "admin",
                                          "password": "bootpw"}).status_code == 200
        for name, role in (("onto", "ontologist"), ("eng", "data_engineer"),
                           ("mgr", "management")):
            admin.post("/admin/users", json={"username": name, "password": "pw12345",
                                             "role": role})
        pid = profiles._activate(conn, "policy", "md", {"chunk_size": 6000},
                                 {"verified_rate": 0.9, "n": 10}, 0.8, "t")
        conn.commit()
        # reads: every role
        for name in ("onto", "eng", "mgr"):
            with TestClient(app) as c:
                c.post("/login", json={"username": name, "password": "pw12345"})
                assert c.get("/profiles").status_code == 200
                assert c.get("/profiles/trials").status_code == 200
                assert c.post("/admin/profiles/learn").status_code == 403
                assert c.post("/admin/profiles/explore").status_code == 403
                assert c.post(f"/admin/profiles/{pid}/pin",
                              json={"pinned": True}).status_code == 403
        # admin: learn / explore / pin
        assert admin.get("/profiles").json()[0]["id"] == pid
        assert admin.post("/admin/profiles/learn").status_code == 200
        assert admin.post("/admin/profiles/explore").status_code == 200
        assert admin.post(f"/admin/profiles/{pid}/pin",
                          json={"pinned": True}).json()["pinned"] is True
        assert profiles.list_profiles(conn)[0]["pinned"] is True
