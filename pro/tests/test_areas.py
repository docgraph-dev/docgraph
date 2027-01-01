# SPDX-License-Identifier: AGPL-3.0-or-later
"""Business areas: period boundaries, equal-split attribution, budget alerts,
claim-time holds (stop vs warn per source), mandatory tagging, API gating."""

from dataclasses import replace
from datetime import date

import pytest

from docgraph_pro import areas, cost, db, queue

from conftest import FakeEmbedder, requires_pg

pytestmark = requires_pg


def test_period_start_boundaries():
    d = date(2027, 1, 15)  # a Friday
    assert areas.period_start("monthly", d) == date(2027, 1, 1)
    assert areas.period_start("weekly", d) == date(2027, 1, 11)  # Monday
    assert areas.period_start("daily", d) == d


def test_shift_period_monthly_rolls_year():
    assert areas._shift_period("monthly", date(2027, 1, 1), 2) == date(2026, 11, 1)
    assert areas._shift_period("weekly", date(2027, 1, 11), 1) == date(2027, 1, 4)
    assert areas._shift_period("daily", date(2027, 1, 1), 1) == date(2026, 12, 31)


def test_create_area_validates_and_upserts(conn):
    with pytest.raises(SystemExit):
        areas.create_area(conn, "X", period="hourly")
    with pytest.raises(SystemExit):
        areas.create_area(conn, "X", warn_pct=0)
    r = areas.create_area(conn, "Cardiology", budget_tokens=1000, period="weekly")
    assert r["budget_tokens"] == 1000 and r["budget_period"] == "weekly"
    r2 = areas.create_area(conn, "Cardiology", budget_tokens=2000)
    assert r2["id"] == r["id"] and r2["budget_tokens"] == 2000
    assert areas.area_names(conn) == ["Cardiology"]


def test_validate_tags_required_once_areas_exist(conn):
    assert areas.validate_tags(conn, None) == []          # no areas defined yet
    areas.create_area(conn, "A")
    areas.create_area(conn, "B")
    with pytest.raises(SystemExit):
        areas.validate_tags(conn, None)                   # now mandatory
    with pytest.raises(SystemExit):
        areas.validate_tags(conn, ["A", "nope"])
    assert areas.validate_tags(conn, [" A ", "A", "B"]) == ["A", "B"]


def _tagged_doc(conn, doc_id, tags):
    conn.execute(
        "INSERT INTO pro_documents(id, sha256, title, doc_type, business_areas) "
        "VALUES (%s,%s,'T','article',%s)", (doc_id, "sha-" + doc_id, tags))


def test_record_spend_equal_split_with_remainder(conn):
    areas.create_area(conn, "A", budget_tokens=100000)
    areas.create_area(conn, "B", budget_tokens=100000)
    _tagged_doc(conn, "d1", ["A", "B"])
    conn.commit()
    areas.record_spend(conn, "d1", 101)
    rows = {r[0]: r[1] for r in conn.execute(
        "SELECT a.name, s.tokens FROM pro_area_spend s "
        "JOIN pro_business_areas a ON a.id = s.area_id").fetchall()}
    assert rows == {"A": 51, "B": 50}                     # remainder to first tag
    areas.record_spend(conn, "d1", 99, count_doc=False)
    docs = conn.execute("SELECT sum(docs) FROM pro_area_spend").fetchone()[0]
    assert docs == 2                                      # one doc-counted flush per area
    assert areas.record_spend(conn, "d1", 0) is None      # zero spend: no-op


def test_record_spend_queue_fallback_and_unattributed(conn):
    areas.create_area(conn, "A")
    conn.execute("INSERT INTO pro_jobs(id, label) VALUES ('j','t')")
    conn.execute(
        "INSERT INTO pro_queue(job_id, path, sha256, doc_id, business_areas) "
        "VALUES ('j','p','sha-q','dq',%s)", (["A"],))
    conn.commit()
    areas.record_spend(conn, "dq", 60)                    # no document row yet
    assert conn.execute("SELECT tokens FROM pro_area_spend").fetchone()[0] == 60
    areas.record_spend(conn, "unknown-doc", 500)          # untagged: no ledger row
    assert conn.execute("SELECT count(*) FROM pro_area_spend").fetchone()[0] == 1


def test_budget_alerts_warning_exceeded_and_dedup(conn):
    areas.create_area(conn, "A", budget_tokens=100, warn_pct=80)
    _tagged_doc(conn, "d1", ["A"])
    conn.commit()
    areas.record_spend(conn, "d1", 85)
    s = areas.budget_status(conn)[0]
    assert s["state"] == "warning" and s["pct"] == 85.0
    areas.record_spend(conn, "d1", 30)
    s = areas.budget_status(conn)[0]
    assert s["state"] == "exceeded" and areas.exceeded_areas(conn) == ["A"]
    kinds = [r[0] for r in conn.execute(
        "SELECT kind FROM pro_area_alerts ORDER BY kind").fetchall()]
    assert kinds == ["exceeded", "warning"]
    areas.record_spend(conn, "d1", 10)                    # alerts deduped per period
    assert conn.execute("SELECT count(*) FROM pro_area_alerts").fetchone()[0] == 2
    audits = [r[0] for r in conn.execute(
        "SELECT action FROM pro_audit WHERE action LIKE 'area_budget_%'").fetchall()]
    assert sorted(audits) == ["area_budget_exceeded", "area_budget_warning"]


def test_check_gate_stop_vs_warn(conn):
    areas.create_area(conn, "A", budget_tokens=100)
    _tagged_doc(conn, "d1", ["A"])
    conn.commit()
    areas.record_spend(conn, "d1", 150)
    with pytest.raises(SystemExit, match="over budget"):
        areas.check_gate(conn, ["A"], "stop")
    areas.check_gate(conn, ["A"], "warn")                 # warn sources proceed
    areas.check_gate(conn, [], "stop")                    # untagged: nothing to gate


def _queue_row(conn, sha, tags, policy):
    conn.execute("INSERT INTO pro_jobs(id, label) VALUES ('j','t') ON CONFLICT DO NOTHING")
    conn.execute(
        "INSERT INTO pro_queue(job_id, path, sha256, doc_id, business_areas, over_budget_policy) "
        "VALUES ('j',%s,%s,%s,%s,%s)", ("p-" + sha, sha, "doc:" + sha, tags, policy))


def test_claim_holds_stop_sources_not_warn(conn):
    areas.create_area(conn, "A", budget_tokens=100)
    _tagged_doc(conn, "d1", ["A"])
    conn.commit()
    areas.record_spend(conn, "d1", 150)                   # A exceeded
    _queue_row(conn, "s1", ["A"], "stop")
    _queue_row(conn, "s2", ["A"], "warn")
    _queue_row(conn, "s3", None, "stop")
    conn.commit()
    assert areas.held_count(conn) == 1
    items = queue.claim_batch(conn, "w1", 10, held_areas=areas.exceeded_areas(conn))
    shas = {it[3] for it in items}
    assert shas == {"s2", "s3"}                           # stop-source held, warn proceeds
    assert items[0][15] is not None or items[0][16]       # new fields returned
    # budget raise releases the hold without re-enqueue
    areas.create_area(conn, "A", budget_tokens=10000)
    assert areas.held_count(conn) == 0
    items = queue.claim_batch(conn, "w2", 10, held_areas=areas.exceeded_areas(conn))
    assert {it[3] for it in items} == {"s1"}


def test_enqueue_requires_tags_and_stores_them(conn, settings, tmp_path):
    areas.create_area(conn, "A")
    areas.create_area(conn, "B")
    doc = tmp_path / "x.md"
    doc.write_text("Title: T\nBody text.\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="business area"):
        queue.enqueue([str(doc)], settings)
    r = queue.enqueue([str(doc)], settings, areas=["A", "B"], over_budget_policy="warn")
    assert r["enqueued"] == 1
    row = conn.execute(
        "SELECT business_areas, over_budget_policy FROM pro_queue").fetchone()
    assert row[0] == ["A", "B"] and row[1] == "warn"
    job = conn.execute("SELECT business_areas FROM pro_jobs").fetchone()
    assert job[0] == ["A", "B"]


def test_ingest_attributes_cost_to_areas(conn, settings, tmp_path, embedder, fake_llm,
                                         monkeypatch):
    from types import SimpleNamespace

    from docgraph_pro.pipeline import ingest_paths

    areas.create_area(conn, "A", budget_tokens=1000000)
    areas.create_area(conn, "B", budget_tokens=1000000)
    doc = tmp_path / "leave.md"
    doc.write_text("Title: Leave\nAll staff are entitled to 25 days of annual leave.\n",
                   encoding="utf-8")

    def metered(text, schema, system):
        cost.record("m", SimpleNamespace(prompt_tokens=100, completion_tokens=20,
                                         total_tokens=120))
        return fake_llm(text, schema, system)

    monkeypatch.setattr("docgraph_pro.pipeline._make_llm", lambda s, **kw: metered)
    reports = ingest_paths([str(doc)], settings, embedder=embedder, areas=["A", "B"])
    assert reports[0].status == "ingested" and reports[0].tokens > 0
    tags = conn.execute("SELECT business_areas FROM pro_documents").fetchone()[0]
    assert tags == ["A", "B"]
    spend = {r[0]: int(r[1]) for r in conn.execute(
        "SELECT a.name, s.tokens FROM pro_area_spend s "
        "JOIN pro_business_areas a ON a.id = s.area_id").fetchall()}
    assert spend["A"] + spend["B"] == reports[0].tokens
    assert abs(spend["A"] - spend["B"]) <= 1              # equal split (+remainder)


def test_sharepoint_source_tagging(conn):
    from docgraph_pro import sharepoint

    areas.create_area(conn, "A")
    with pytest.raises(SystemExit):
        db.add_sharepoint_source(conn, "s", "online", "https://x")
    sid = db.add_sharepoint_source(conn, "s", "online", "https://x",
                                   areas=["A"], over_budget_policy="warn")
    row = next(s for s in db.sharepoint_sources(conn) if s["id"] == sid)
    assert row["business_areas"] == ["A"] and row["over_budget_policy"] == "warn"
    cfg = sharepoint.cfg_from_row(row, {})
    assert cfg.areas == ["A"] and cfg.over_budget_policy == "warn"


def test_area_usage_history_and_unattributed(conn):
    areas.create_area(conn, "A", budget_tokens=1000)
    _tagged_doc(conn, "d1", ["A"])
    conn.execute(
        "INSERT INTO pro_documents(id, sha256, title, doc_type) VALUES ('d2','sha-d2','T','article')")
    conn.execute(
        "INSERT INTO pro_doc_usage(doc_id, step, total_tokens) VALUES ('d2','extract',777)")
    conn.commit()
    areas.record_spend(conn, "d1", 100)
    data = areas.area_usage(conn, periods=3)
    a = data["areas"][0]
    assert len(a["history"]) == 3
    assert a["history"][0]["tokens"] == 100               # current period first
    assert data["unattributed_tokens_30d"] == 777


@pytest.fixture
def rbac_settings(settings):
    return replace(settings, dashboard_password="bootpw")


@pytest.fixture
def app(rbac_settings, monkeypatch):
    from docgraph_pro import api

    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    return api.create_app(rbac_settings)


def test_areas_api_gating_and_gate(app, conn, tmp_path):
    from fastapi.testclient import TestClient

    with TestClient(app) as admin:
        assert admin.post("/login", json={"username": "admin",
                                          "password": "bootpw"}).status_code == 200
        for name, role in (("onto", "ontologist"), ("eng", "data_engineer"),
                           ("mgr", "management")):
            admin.post("/admin/users", json={"username": name, "password": "pw12345",
                                             "role": role})
        assert admin.post("/admin/areas", json={"name": "A", "budget_tokens": 100}).status_code == 200
        for name in ("onto", "eng", "mgr"):
            with TestClient(app) as c:
                c.post("/login", json={"username": name, "password": "pw12345"})
                assert c.get("/areas").status_code == 200
                assert c.get("/areas/usage").status_code == 200
                assert c.post("/admin/areas", json={"name": "B"}).status_code == 403
        # unknown area -> 400; over-budget stop -> 409; warn -> proceeds
        doc = tmp_path / "x.md"
        doc.write_text("Title: T\nBody.\n", encoding="utf-8")
        r = admin.post("/enqueue", json={"paths": [str(doc)], "areas": ["nope"]})
        assert r.status_code == 400
        _tagged_doc(conn, "d1", ["A"])
        conn.commit()
        areas.record_spend(conn, "d1", 150)
        conn.commit()
        r = admin.post("/ingest", json={"paths": [str(doc)], "areas": ["A"]})
        assert r.status_code == 409 and "over budget" in r.json()["detail"]
