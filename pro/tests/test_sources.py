# SPDX-License-Identifier: AGPL-3.0-or-later
"""Data-source registry: CRUD + validation, source-cap ledger/alerts, claim
holds by source cap (alone and combined with area budgets), source defaults
flowing through enqueue/ingest, SharePoint auto-registration, API gating."""

from dataclasses import replace

import pytest

from docgraph_pro import areas, cost, db, queue, sources

from conftest import FakeEmbedder, requires_pg

pytestmark = requires_pg


def test_register_validates_and_upserts(conn):
    with pytest.raises(SystemExit):
        sources.register(conn, "s", kind="ftp")
    with pytest.raises(SystemExit):
        sources.register(conn, "s", period="hourly")
    with pytest.raises(SystemExit):
        sources.register(conn, "s", policy="pause")
    r = sources.register(conn, "medical", kind="folder", path="/data/x",
                         tags=[" medical ", "2026", "medical"],
                         budget_tokens=1000, period="weekly", warn_pct=70,
                         policy="warn")
    s = sources.get_source(conn, name="medical")
    assert s["id"] == r["id"] and s["tags"] == ["medical", "2026"]
    assert s["budget_tokens"] == 1000 and s["budget_period"] == "weekly"
    assert s["warn_pct"] == 70 and s["over_budget_policy"] == "warn"
    sources.register(conn, "medical", budget_tokens=2000)
    assert sources.get_source(conn, name="medical")["budget_tokens"] == 2000


def test_register_requires_known_areas(conn):
    areas.create_area(conn, "A")
    with pytest.raises(SystemExit):
        sources.register(conn, "s", area_tags=["nope"])
    with pytest.raises(SystemExit):
        sources.register(conn, "s")                     # tagging mandatory
    s = sources.register(conn, "s", area_tags=["A"])
    assert sources.get_source(conn, source_id=s["id"])["business_areas"] == ["A"]


def test_delete_source(conn):
    r = sources.register(conn, "gone", kind="folder", path="/x")
    sources.delete_source(conn, r["id"])
    assert sources.get_source(conn, name="gone") is None
    with pytest.raises(SystemExit):
        sources.delete_source(conn, r["id"])


def _doc(conn, doc_id, source_id=None, tags=None, areas_=None):
    conn.execute(
        "INSERT INTO pro_documents(id, sha256, title, doc_type, source_id, tags, business_areas) "
        "VALUES (%s,%s,'T','article',%s,%s,%s)",
        (doc_id, "sha-" + doc_id, source_id, tags, areas_))


def test_source_ledger_full_tokens_and_alerts(conn):
    r = sources.register(conn, "s", budget_tokens=100, warn_pct=80)
    _doc(conn, "d1", source_id=r["id"])
    conn.commit()
    sources.record_spend(conn, "d1", 85)
    s = sources.source_status(conn)[0]
    assert s["tokens"] == 85 and s["state"] == "warning" and s["docs"] == 1
    sources.record_spend(conn, "d1", 30, count_doc=False)
    s = sources.source_status(conn)[0]
    assert s["tokens"] == 115 and s["state"] == "exceeded" and s["docs"] == 1
    assert sources.exceeded_source_ids(conn) == [r["id"]]
    kinds = [x[0] for x in conn.execute(
        "SELECT kind FROM pro_source_alerts ORDER BY kind").fetchall()]
    assert kinds == ["exceeded", "warning"]
    sources.record_spend(conn, "d1", 10)                # deduped per period
    assert conn.execute("SELECT count(*) FROM pro_source_alerts").fetchone()[0] == 2
    sources.record_spend(conn, "no-such-doc", 500)      # unattributed: no-op
    assert sources.source_status(conn)[0]["tokens"] == 125


def test_source_ledger_queue_fallback(conn):
    r = sources.register(conn, "s", budget_tokens=1000)
    conn.execute("INSERT INTO pro_jobs(id, label) VALUES ('j','t')")
    conn.execute(
        "INSERT INTO pro_queue(job_id, path, sha256, doc_id, source_id) "
        "VALUES ('j','p','sha-q','dq',%s)", (r["id"],))
    conn.commit()
    sources.record_spend(conn, "dq", 60)                # no document row yet
    assert sources.source_status(conn)[0]["tokens"] == 60


def test_check_gate_source(conn):
    r = sources.register(conn, "s", budget_tokens=100)
    _doc(conn, "d1", source_id=r["id"])
    conn.commit()
    sources.record_spend(conn, "d1", 150)
    with pytest.raises(SystemExit, match="budget"):
        sources.check_gate(conn, r["id"], "stop")
    sources.check_gate(conn, r["id"], "warn")
    sources.check_gate(conn, None, "stop")


def _qrow(conn, sha, source_id=None, areas_=None, policy="stop"):
    conn.execute("INSERT INTO pro_jobs(id, label) VALUES ('j','t') ON CONFLICT DO NOTHING")
    conn.execute(
        "INSERT INTO pro_queue(job_id, path, sha256, doc_id, source_id, business_areas, "
        "over_budget_policy) VALUES ('j',%s,%s,%s,%s,%s,%s)",
        ("p-" + sha, sha, "doc:" + sha, source_id, areas_, policy))


def test_claim_holds_over_cap_source(conn):
    r = sources.register(conn, "s", budget_tokens=100)
    _doc(conn, "d1", source_id=r["id"])
    conn.commit()
    sources.record_spend(conn, "d1", 150)
    _qrow(conn, "s1", source_id=r["id"], policy="stop")
    _qrow(conn, "s2", source_id=r["id"], policy="warn")
    _qrow(conn, "s3")                                    # no source: never held
    conn.commit()
    items = queue.claim_batch(conn, "w1", 10,
                              held_areas=areas.exceeded_areas(conn),
                              held_sources=sources.exceeded_source_ids(conn))
    assert {it[3] for it in items} == {"s2", "s3"}
    assert items[0][18] == r["id"]                       # source_id returned
    sources.register(conn, "s", budget_tokens=10000)     # raise -> release
    items = queue.claim_batch(conn, "w2", 10,
                              held_areas=areas.exceeded_areas(conn),
                              held_sources=sources.exceeded_source_ids(conn))
    assert {it[3] for it in items} == {"s1"}


def test_claim_holds_when_either_budget_exceeded(conn):
    areas.create_area(conn, "A", budget_tokens=100)
    r = sources.register(conn, "s", budget_tokens=100000, area_tags=["A"])
    _doc(conn, "d1", source_id=r["id"], areas_=["A"])
    conn.commit()
    areas.record_spend(conn, "d1", 150)                  # area exceeded, source fine
    _qrow(conn, "s1", source_id=r["id"], areas_=["A"], policy="stop")
    conn.commit()
    items = queue.claim_batch(conn, "w1", 10,
                              held_areas=areas.exceeded_areas(conn),
                              held_sources=sources.exceeded_source_ids(conn))
    assert items == []                                   # area budget alone holds


def test_enqueue_applies_source_defaults(conn, settings, tmp_path):
    areas.create_area(conn, "A")
    r = sources.register(conn, "s", kind="folder", area_tags=["A"],
                         tags=["medical"], policy="warn", vocab_name="hr")
    doc = tmp_path / "x.md"
    doc.write_text("Title: T\nBody.\n", encoding="utf-8")
    res = queue.enqueue([str(doc)], settings, source_id=r["id"])
    assert res["enqueued"] == 1
    row = conn.execute(
        "SELECT business_areas, tags, over_budget_policy, source_id, vocab_name "
        "FROM pro_queue").fetchone()
    assert row[0] == ["A"] and row[1] == ["medical"] and row[2] == "warn"
    assert row[3] == r["id"] and row[4] == "hr"
    src = sources.get_source(conn, source_id=r["id"])
    assert src["last_status"] and "enqueued" in src["last_status"]


def test_ingest_stores_source_and_tags(conn, settings, tmp_path, embedder, fake_llm,
                                       monkeypatch):
    from types import SimpleNamespace

    from docgraph_pro.pipeline import ingest_paths

    r = sources.register(conn, "s", budget_tokens=1000000, tags=["clinical"])
    doc = tmp_path / "leave.md"
    doc.write_text("Title: Leave\nAll staff are entitled to 25 days of annual leave.\n",
                   encoding="utf-8")

    def metered(text, schema, system):
        cost.record("m", SimpleNamespace(prompt_tokens=100, completion_tokens=20,
                                         total_tokens=120))
        return fake_llm(text, schema, system)

    monkeypatch.setattr("docgraph_pro.pipeline._make_llm", lambda s, **kw: metered)
    reports = ingest_paths([str(doc)], settings, embedder=embedder, source_id=r["id"])
    assert reports[0].status == "ingested" and reports[0].tokens > 0
    row = conn.execute("SELECT source_id, tags FROM pro_documents").fetchone()
    assert row[0] == r["id"] and row[1] == ["clinical"]
    assert sources.source_status(conn)[0]["tokens"] == reports[0].tokens


def test_sharepoint_auto_registration_preserves_registry(conn):
    areas.create_area(conn, "A")
    sid = db.add_sharepoint_source(conn, "lib", "online", "https://x", areas=["A"])
    reg = sources.get_source(conn, name="lib")
    assert reg["kind"] == "sharepoint" and reg["sharepoint_source_id"] == sid
    assert reg["business_areas"] == ["A"]
    sources.register(conn, "lib", tags=["policies"], budget_tokens=500)
    db.add_sharepoint_source(conn, "lib", "online", "https://y", areas=["A"])
    reg2 = sources.get_source(conn, name="lib")
    assert reg2["tags"] == ["policies"] and reg2["budget_tokens"] == 500
    sources.delete_source(conn, reg2["id"])
    assert db.sharepoint_sources(conn) == []             # connection removed too


def test_enqueue_path_map_round_trip(conn, settings, tmp_path):
    host = (tmp_path / "host" / "corpus").as_posix()
    container = tmp_path / "container" / "corpus"
    container.mkdir(parents=True)
    (container / "a.md").write_text("Title: A\nBody.\n", encoding="utf-8")
    s = replace(settings, path_map=f"{host}={container.as_posix()}")
    r = queue.enqueue([host + "/a.md"], s)
    assert r["enqueued"] == 1
    path, uri = conn.execute("SELECT path, source_uri FROM pro_queue").fetchone()
    assert path == host + "/a.md"                        # original namespace stored
    assert uri == host + "/a.md"                         # stable source identity
    assert queue.map_path(path, s) == container.as_posix() + "/a.md"


def test_source_usage_history(conn):
    r = sources.register(conn, "s", budget_tokens=1000)
    _doc(conn, "d1", source_id=r["id"])
    conn.commit()
    sources.record_spend(conn, "d1", 100)
    data = sources.source_usage(conn, periods=3)
    s = data["sources"][0]
    assert len(s["history"]) == 3 and s["history"][0]["tokens"] == 100


@pytest.fixture
def rbac_settings(settings):
    return replace(settings, dashboard_password="bootpw")


@pytest.fixture
def app(rbac_settings, monkeypatch):
    from docgraph_pro import api

    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    return api.create_app(rbac_settings)


def test_sources_api_gating_and_sync(app, conn, tmp_path):
    from fastapi.testclient import TestClient

    folder = tmp_path / "corpus"
    folder.mkdir()
    (folder / "a.md").write_text("Title: A\nBody.\n", encoding="utf-8")
    with TestClient(app) as admin:
        assert admin.post("/login", json={"username": "admin",
                                          "password": "bootpw"}).status_code == 200
        for name, role in (("onto", "ontologist"), ("eng", "data_engineer"),
                           ("mgr", "management")):
            admin.post("/admin/users", json={"username": name, "password": "pw12345",
                                             "role": role})
        with TestClient(app) as eng:
            eng.post("/login", json={"username": "eng", "password": "pw12345"})
            r = eng.post("/sources", json={"name": "corpus", "kind": "folder",
                                           "path": str(folder), "tags": ["medical"]})
            assert r.status_code == 200
            sid = r.json()["id"]
            assert eng.get("/sources").json()[0]["tags"] == ["medical"]
            r = eng.post(f"/sources/{sid}/sync")
            assert r.status_code == 200 and r.json()["enqueued"] == 1
            assert eng.delete(f"/sources/{sid}").status_code == 200
        for name in ("onto", "mgr"):
            with TestClient(app) as c:
                c.post("/login", json={"username": name, "password": "pw12345"})
                assert c.get("/sources").status_code == 200
                assert c.get("/sources/usage").status_code == 200
                assert c.post("/sources", json={"name": "x"}).status_code == 403
