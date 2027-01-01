# SPDX-License-Identifier: AGPL-3.0-or-later
"""Daily rollups, Reports API, export, and dashboard auth.

Integration tests use the isolated test store (DOCGRAPH_PRO_TEST_DSN ->
docgraph_test, never the live fleet database).
"""

from dataclasses import replace
from datetime import timedelta

import pytest

from docgraph_pro import daily
from docgraph_pro.pipeline import ingest_paths

from conftest import FakeEmbedder, requires_pg

pytestmark = requires_pg


@pytest.fixture
def docs(tmp_path):
    p = tmp_path / "leave.md"
    p.write_text(
        "Title: Annual Leave Policy 2025\nEffective from: 2025-04-01\n"
        "All permanent staff are entitled to 25 days of annual leave per leave year.\n",
        encoding="utf-8",
    )
    return (p,)


def _seed_day(conn, day, done=2, dead=1, skipped=1, facts=5, tokens=300):
    conn.execute(
        "INSERT INTO pro_documents(id, sha256, path, title, doc_type) "
        "VALUES (%s,%s,'x','t','article')", (f"doc:{day}", f"sha:{day}")
    )
    for i in range(done):
        conn.execute(
            "INSERT INTO pro_events(run_id, doc_id, stage, at) VALUES ('r',%s,'done',%s)",
            (f"doc:{day}-{i}", f"{day} 12:00:00+00"),
        )
    for i in range(dead):
        conn.execute(
            "INSERT INTO pro_events(run_id, doc_id, stage, at) VALUES ('r',%s,'failed',%s)",
            (f"docf:{day}-{i}", f"{day} 13:00:00+00"),
        )
    for i in range(skipped):
        conn.execute(
            "INSERT INTO pro_events(run_id, doc_id, stage, at) VALUES ('r',%s,'skipped',%s)",
            (f"doc:{day}", f"{day} 12:30:00+00"),
        )
    conn.execute(
        "INSERT INTO pro_events(run_id, stage, at, detail) "
        "VALUES ('r','run_end',%s,%s::jsonb)",
        (f"{day} 14:00:00+00", '{"seconds": 12.5}'),
    )
    conn.execute(
        "INSERT INTO pro_doc_metrics(doc_id, kind, proposed, kept, facts_final, "
        "gate_rate, mean_conf, verified_rate, extraction_tier, escalated, at) "
        "VALUES (%s,'ingest',10,%s,%s,0.8,0.7,0.9,'llm',TRUE,%s)",
        (f"doc:{day}", facts, facts, f"{day} 12:10:00+00"),
    )
    conn.execute(
        "INSERT INTO pro_doc_usage(doc_id, step, model, prompt_tokens, completion_tokens, "
        "total_tokens, calls, at) VALUES (%s,'extract','m',%s,%s,%s,2,%s)",
        (f"doc:{day}", tokens - 60, 60, tokens, f"{day} 12:05:00+00"),
    )
    conn.execute(
        "INSERT INTO pro_stage_times(doc_id, stage, seconds, at) VALUES (%s,'extract',1.5,%s)",
        (f"doc:{day}", f"{day} 12:06:00+00"),
    )
    conn.commit()


def test_refresh_day_aggregates(conn):
    today = conn.execute("SELECT current_date").fetchone()[0]
    _seed_day(conn, today)
    row = daily.refresh_day(conn, today)
    assert row["docs_done"] == 2 and row["docs_failed"] == 1 and row["docs_skipped"] == 1
    assert row["facts"] == 5 and row["runs"] == 1
    assert row["avg_run_seconds"] == pytest.approx(12.5)
    assert row["tokens_total"] == 300 and row["tokens_prompt"] == 240
    assert row["tokens_completion"] == 60 and row["llm_calls"] == 2
    assert row["tokens_by_step"] == {"extract": 300}
    assert row["tier_mix"] == {"llm": 1} and row["escalated"] == 1
    assert row["gate_rate"] == pytest.approx(0.8)
    assert row["verified_rate"] == pytest.approx(0.9)
    assert row["stage_p95"]["extract"] == pytest.approx(1.5)
    # idempotent upsert
    again = daily.refresh_day(conn, today)
    assert again["docs_done"] == 2
    assert conn.execute("SELECT count(*) FROM pro_daily_metrics").fetchone()[0] == 1


def test_daily_series_range_and_finalize(conn):
    today = conn.execute("SELECT current_date").fetchone()[0]
    past = today - timedelta(days=3)
    _seed_day(conn, today)
    _seed_day(conn, past, done=4, dead=0, skipped=0, facts=9, tokens=500)
    rows = daily.daily_series(conn, days=7)
    assert len(rows) == 7
    assert [r["day"] for r in rows] == sorted(r["day"] for r in rows)
    by_day = {r["day"]: r for r in rows}
    assert by_day[today.isoformat()]["docs_done"] == 2
    assert by_day[past.isoformat()]["docs_done"] == 4
    assert by_day[past.isoformat()]["tokens_total"] == 500
    # empty days are zero-filled
    assert by_day[(today - timedelta(days=1)).isoformat()]["docs_done"] == 0
    # past day finalized: a second read does not rewrite it
    upd = conn.execute(
        "SELECT updated_at FROM pro_daily_metrics WHERE day = %s", (past,)
    ).fetchone()[0]
    daily.daily_series(conn, days=7)
    upd2 = conn.execute(
        "SELECT updated_at FROM pro_daily_metrics WHERE day = %s", (past,)
    ).fetchone()[0]
    assert upd == upd2


def test_export_csv(conn):
    today = conn.execute("SELECT current_date").fetchone()[0]
    _seed_day(conn, today)
    rows = daily.daily_series(conn, days=7)
    text = daily.export_csv(rows)
    lines = text.strip().split("\n")
    assert lines[0].startswith("day,docs_done,docs_failed")
    assert len(lines) == 8
    assert f"{today.isoformat()},2,1,1,5,1" in text


def test_reports_api_and_export(conn, settings, docs, embedder, fake_llm, monkeypatch):
    from fastapi.testclient import TestClient

    from docgraph_pro import api
    from docgraph_pro.events import EventEmitter

    ingest_paths([str(docs[0])], settings, embedder=embedder, events=EventEmitter(settings))
    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    app = api.create_app(settings)
    with TestClient(app) as client:
        data = client.get("/metrics/daily?days=7").json()
        assert len(data["days"]) == 7
        today = data["days"][-1]
        assert today["docs_done"] >= 1 and today["facts"] >= 1
        csv_r = client.get("/metrics/daily/export?days=7&format=csv")
        assert csv_r.status_code == 200
        assert "attachment" in csv_r.headers["content-disposition"]
        assert csv_r.text.startswith("day,docs_done")
        json_r = client.get("/metrics/daily/export?days=7&format=json")
        assert json_r.status_code == 200 and len(json_r.json()) == 7
        cov = client.get("/metrics/coverage").json()
        assert "corroboration_links" in cov and "pagerank_top" in cov


def test_worker_refreshes_daily(conn, settings, docs, embedder, fake_llm, monkeypatch):
    from docgraph_pro import queue
    from docgraph_pro.worker import run_worker

    monkeypatch.setattr("docgraph_pro.worker.get_embedder", lambda s, c=None: embedder)
    monkeypatch.setattr("docgraph_pro.worker._make_llm", lambda s, **kw: fake_llm)
    queue.enqueue([str(docs[0])], settings)
    run_worker(settings, worker_id="w-daily", batch=10, once=True)
    today = conn.execute("SELECT current_date").fetchone()[0]
    row = conn.execute(
        "SELECT docs_done FROM pro_daily_metrics WHERE day = %s", (today,)
    ).fetchone()
    assert row is not None and row[0] >= 1


def test_auth_flow(conn, settings, docs, embedder, fake_llm, monkeypatch):
    from fastapi.testclient import TestClient

    from docgraph_pro import api

    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    secured = replace(settings, dashboard_password="s3cret")
    app = api.create_app(secured)
    with TestClient(app) as client:
        # unauthenticated: HTML redirects to login, API gets 401, health open
        r = client.get("/dashboard", follow_redirects=False)
        assert r.status_code in (302, 307) and r.headers["location"] == "/login"
        assert client.get("/metrics/daily").status_code == 401
        assert client.get("/health").status_code == 200
        s = client.get("/session").json()
        assert s["auth_enabled"] is True and s["authenticated"] is False
        assert client.get("/login").status_code == 200
        # wrong password rejected (env password bootstrapped the admin account)
        assert client.post("/login", json={"username": "admin", "password": "nope"}).status_code == 401
        # correct credentials set the session cookie and unlock the app
        ok = client.post("/login", json={"username": "admin", "password": "s3cret"})
        assert ok.status_code == 200 and api.SESSION_COOKIE in ok.cookies
        s = client.get("/session").json()
        assert s["authenticated"] is True and s["username"] == "admin" and s["role"] == "admin"
        assert client.get("/dashboard").status_code == 200
        assert client.get("/metrics/daily?days=7").status_code == 200
        # form login redirects back to the dashboard
        client.cookies.clear()
        form = client.post("/login", data={"username": "admin", "password": "s3cret"},
                           follow_redirects=False)
        assert form.status_code == 303 and form.headers["location"] == "/dashboard"
        # logout clears the session
        client.post("/logout")
        assert client.get("/metrics/daily").status_code == 401


def test_auth_disabled_is_open(conn, settings, monkeypatch):
    from fastapi.testclient import TestClient

    from docgraph_pro import api

    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    app = api.create_app(settings)  # dashboard_password empty
    with TestClient(app) as client:
        assert client.get("/dashboard").status_code == 200
        assert client.get("/metrics/daily?days=7").status_code == 200
        assert client.get("/session").json() == {"auth_enabled": False, "authenticated": True,
                                                 "username": None, "role": None}
