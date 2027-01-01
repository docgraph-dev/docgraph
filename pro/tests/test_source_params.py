# SPDX-License-Identifier: AGPL-3.0-or-later
"""Source intake parameters: schedule computation + due runs (priority lane),
sensitivity propagation + role-restricted visibility, allowed formats,
audited retention prune, API role gating."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from docgraph_pro import queue, search, sources

from conftest import FakeEmbedder, requires_pg

pytestmark = requires_pg


def test_compute_next_run_boundaries():
    after = datetime(2027, 1, 1, 10, 30, tzinfo=timezone.utc)  # a Friday
    assert sources.compute_next_run("manual", after=after) is None
    assert sources.compute_next_run("interval", minutes=15, after=after) == after + timedelta(minutes=15)
    assert sources.compute_next_run("hourly", after=after) == datetime(2027, 1, 1, 11, 0, tzinfo=timezone.utc)
    assert sources.compute_next_run("daily", at_time="02:00", after=after) == datetime(2027, 1, 2, 2, 0, tzinfo=timezone.utc)
    assert sources.compute_next_run("daily", at_time="11:00", after=after) == datetime(2027, 1, 1, 11, 0, tzinfo=timezone.utc)
    # weekly Monday 02:00 after Friday 10:30 -> next Monday
    assert sources.compute_next_run("weekly", at_time="02:00", weekday=0, after=after) == datetime(2027, 1, 4, 2, 0, tzinfo=timezone.utc)


def test_register_validates_params(conn):
    with pytest.raises(SystemExit):
        sources.register(conn, "s", mode="streaming")
    with pytest.raises(SystemExit):
        sources.register(conn, "s", freq="cron")
    with pytest.raises(SystemExit):
        sources.register(conn, "s", freq="interval")            # needs minutes
    with pytest.raises(SystemExit):
        sources.register(conn, "s", freq="daily")               # needs HH:MM
    with pytest.raises(SystemExit):
        sources.register(conn, "s", freq="weekly", at_time="02:00")  # needs weekday
    with pytest.raises(SystemExit):
        sources.register(conn, "s", retention_days=0)
    r = sources.register(conn, "s", mode="realtime", sensitive=True,
                         freq="interval", minutes=30, retention_days=90,
                         owner="Cardiology", allowed_formats=["PDF", "docx", "pdf"])
    s = sources.get_source(conn, source_id=r["id"])
    assert s["mode"] == "realtime" and s["sensitive"] is True
    assert s["schedule_freq"] == "interval" and s["schedule_minutes"] == 30
    assert s["next_run"] is not None
    assert s["retention_days"] == 90 and s["owner"] == "Cardiology"
    assert s["allowed_formats"] == ["pdf", "docx"]
    # omitted schedule on update keeps current values
    sources.register(conn, "s", owner="New Team")
    s2 = sources.get_source(conn, source_id=r["id"])
    assert s2["schedule_freq"] == "interval" and s2["next_run"] == s["next_run"]
    assert s2["owner"] == "New Team"


def _sensitive_doc(conn, doc_id="doc:sens", sensitive=True):
    conn.execute(
        "INSERT INTO pro_documents(id, sha256, title, doc_type, sensitive) "
        "VALUES (%s,%s,'Secret Trial','article',%s)", (doc_id, "sha-" + doc_id, sensitive))
    conn.execute(
        "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence, confidence) "
        "VALUES (%s,'DrugX','treats','DiseaseY','secret evidence',0.9)", (doc_id,))


def test_sensitivity_propagates_to_documents(conn, settings, tmp_path, embedder, fake_llm):
    from docgraph_pro.pipeline import ingest_paths

    r = sources.register(conn, "sec", kind="folder", sensitive=True)
    doc = tmp_path / "x.md"
    doc.write_text("Title: T\nAll staff are entitled to 25 days of annual leave.\n",
                   encoding="utf-8")
    reports = ingest_paths([str(doc)], settings, embedder=embedder, source_id=r["id"])
    assert reports[0].status == "ingested"
    assert conn.execute("SELECT sensitive FROM pro_documents").fetchone()[0] is True
    sources.register(conn, "sec", sensitive=False)
    assert conn.execute("SELECT sensitive FROM pro_documents").fetchone()[0] is False


def test_sensitive_facts_hidden_from_unprivileged(conn, settings):
    _sensitive_doc(conn)
    conn.commit()
    emb = FakeEmbedder()
    hidden = search.search(conn, "DrugX", settings, emb, mode="text", show_sensitive=False)
    shown = search.search(conn, "DrugX", settings, emb, mode="text", show_sensitive=True)
    assert hidden == [] and len(shown) == 1
    from docgraph_pro import analytics
    g = analytics.graph_view(conn, show_sensitive=False)
    assert all(n["id"] != "DrugX" for n in g["nodes"])
    g2 = analytics.graph_view(conn, show_sensitive=True)
    assert any(n["id"] == "DrugX" for n in g2["nodes"])


def test_run_due_schedule_and_priority(conn, settings, tmp_path):
    folder = tmp_path / "data"
    folder.mkdir()
    (folder / "a.md").write_text("Title: A\nBody text.\n", encoding="utf-8")
    r = sources.register(conn, "batch-src", kind="folder", path=str(folder),
                         freq="interval", minutes=60)
    # not due yet (next_run ~ now+60m)
    assert sources.run_due(conn, settings) == []
    conn.execute("UPDATE pro_data_sources SET next_run = now() - interval '1 minute'")
    conn.commit()
    ran = sources.run_due(conn, settings)
    assert len(ran) == 1 and "enqueued" in ran[0]["status"]
    prio = conn.execute("SELECT priority FROM pro_queue").fetchone()[0]
    assert prio == 0                                     # batch lane
    s = sources.get_source(conn, source_id=r["id"])
    assert s["last_status"] and s["next_run"] > datetime.now(timezone.utc).isoformat()
    # realtime folder: always due, priority lane (own file — same content dedupes)
    folder2 = tmp_path / "rt"
    folder2.mkdir()
    (folder2 / "b.md").write_text("Title: B\nDifferent body.\n", encoding="utf-8")
    r2 = sources.register(conn, "rt-src", kind="folder", path=str(folder2), mode="realtime")
    ran = sources.run_due(conn, settings)
    assert any(x["name"] == "rt-src" for x in ran)
    prio = conn.execute(
        "SELECT max(priority) FROM pro_queue WHERE source_id=%s", (r2["id"],)).fetchone()[0]
    assert prio == sources.REALTIME_PRIORITY


def test_run_due_lease_prevents_double_trigger(conn, settings, tmp_path):
    folder = tmp_path / "d"
    folder.mkdir()
    (folder / "a.md").write_text("Title: A\nBody.\n", encoding="utf-8")
    sources.register(conn, "leased", kind="folder", path=str(folder),
                     freq="interval", minutes=60)
    conn.execute("UPDATE pro_data_sources SET next_run = now() - interval '1 minute'")
    conn.commit()
    first = sources.run_due(conn, settings)
    assert len(first) == 1
    assert sources.run_due(conn, settings) == []          # lease/next_run guards re-claim
    # a failed run still holds its lease (no hot-loop retry; due again after 10 min)
    sources.register(conn, "broken", kind="folder", path=str(tmp_path / "missing"),
                     freq="interval", minutes=60)
    conn.execute(
        "UPDATE pro_data_sources SET next_run = now() - interval '1 minute' WHERE name='broken'")
    conn.commit()
    ran = sources.run_due(conn, settings)
    assert any("error" in x["status"] for x in ran)
    assert sources.run_due(conn, settings) == []


def test_allowed_formats_filter(conn, settings, tmp_path):
    folder = tmp_path / "mixed"
    folder.mkdir()
    (folder / "a.md").write_text("Title: A\nBody.\n", encoding="utf-8")
    (folder / "b.txt").write_text("plain text", encoding="utf-8")
    r = sources.register(conn, "pdf-only", kind="folder", path=str(folder),
                         allowed_formats=["md"])
    res = queue.enqueue([str(folder)], settings, recursive=True, source_id=r["id"])
    assert res["enqueued"] == 1
    assert conn.execute("SELECT path FROM pro_queue").fetchone()[0].endswith("a.md")


def test_retention_prunes_old_documents(conn):
    r = sources.register(conn, "expiring", retention_days=5)
    conn.execute(
        "INSERT INTO pro_documents(id, sha256, title, doc_type, source_id, ingested_at) "
        "VALUES ('old','sha-old','Old','article',%s, now() - interval '10 days')", (r["id"],))
    conn.execute(
        "INSERT INTO pro_documents(id, sha256, title, doc_type, source_id) "
        "VALUES ('new','sha-new','New','article',%s)", (r["id"],))
    fid = conn.execute(
        "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence) "
        "VALUES ('old','S','p','O','ev') RETURNING id").fetchone()[0]
    conn.execute("INSERT INTO pro_reviews(fact_id, action) VALUES (%s,'accepted')", (fid,))
    conn.execute("INSERT INTO pro_doc_usage(doc_id, step, total_tokens) VALUES ('old','extract',10)")
    conn.commit()
    pruned = sources.apply_retention(conn)
    assert pruned == [{"source": "expiring", "documents": 1, "facts": 1}]
    assert conn.execute("SELECT count(*) FROM pro_documents").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM pro_facts").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM pro_reviews").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM pro_doc_usage").fetchone()[0] == 0
    assert conn.execute(
        "SELECT 1 FROM pro_audit WHERE action='source_retention_prune'").fetchone()
    assert sources.apply_retention(conn) == []           # nothing left to prune


@pytest.fixture
def rbac_settings(settings):
    return replace(settings, dashboard_password="bootpw")


@pytest.fixture
def app(rbac_settings, monkeypatch):
    from docgraph_pro import api

    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    return api.create_app(rbac_settings)


def test_params_api_and_role_visibility(app, conn):
    from fastapi.testclient import TestClient

    with TestClient(app) as admin:
        assert admin.post("/login", json={"username": "admin",
                                          "password": "bootpw"}).status_code == 200
        for name, role in (("eng", "data_engineer"), ("mgr", "management")):
            admin.post("/admin/users", json={"username": name, "password": "pw12345",
                                             "role": role})
        r = admin.post("/sources", json={
            "name": "trials", "kind": "folder", "path": "/data/trials",
            "mode": "realtime", "sensitive": True, "schedule_freq": "daily",
            "schedule_time": "03:00", "retention_days": 365, "owner": "Oncology",
            "allowed_formats": ["pdf"]})
        assert r.status_code == 200
        s = admin.get("/sources").json()[0]
        assert s["mode"] == "realtime" and s["sensitive"] is True
        assert s["schedule_freq"] == "daily" and s["retention_days"] == 365
        assert s["owner"] == "Oncology" and s["allowed_formats"] == ["pdf"]
        _sensitive_doc(conn)
        conn.commit()
        # admin sees sensitive content
        hits = admin.get("/search", params={"q": "DrugX", "mode": "text"}).json()
        assert len(hits) == 1
        assert admin.get("/documents/doc:sens/graph").status_code == 200
        with TestClient(app) as mgr:
            mgr.post("/login", json={"username": "mgr", "password": "pw12345"})
            assert mgr.get("/search", params={"q": "DrugX", "mode": "text"}).json() == []
            assert all(d["id"] != "doc:sens" for d in mgr.get("/documents").json())
            assert mgr.get("/documents/doc:sens/graph").status_code == 404
            assert mgr.post("/sources", json={"name": "x"}).status_code == 403
        assert conn.execute(
            "SELECT 1 FROM pro_audit WHERE action='sensitive_access_denied'").fetchone()
