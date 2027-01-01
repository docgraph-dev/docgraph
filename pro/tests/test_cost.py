# SPDX-License-Identifier: AGPL-3.0-or-later
"""Per-document token cost attribution: accumulator semantics + pipeline wiring.

Pure tests run anywhere; integration tests need the isolated test store
(DOCGRAPH_PRO_TEST_DSN -> docgraph_test, never the live fleet database).
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from docgraph_pro import cost
from docgraph_pro.config import Settings
from docgraph_pro.pipeline import _make_llm, ingest_paths

from conftest import requires_pg

MODEL = "test-model"


def _usage(prompt, completion, total=None):
    return SimpleNamespace(
        prompt_tokens=prompt, completion_tokens=completion,
        total_tokens=prompt + completion if total is None else total,
    )


class FakeConn:
    """Captures flush INSERTs without a database."""

    def __init__(self):
        self.rows = []

    def executemany(self, sql, seq):
        self.rows.extend(tuple(r) for r in seq)

    def execute(self, sql, params=None):
        # area-ledger lookups find no document/queue rows -> unattributed no-op
        return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])


def test_record_without_binding_is_noop():
    cost.record(MODEL, _usage(10, 5))
    fc = FakeConn()
    totals = cost.flush(fc, "doc:none")
    assert totals["total_tokens"] == 0 and fc.rows == []


def test_attribute_accumulates_and_flush_clears():
    with cost.attribute("doc:acc", "extract"):
        cost.record(MODEL, _usage(100, 20))
        cost.record(MODEL, _usage(50, 10))
    fc = FakeConn()
    totals = cost.flush(fc, "doc:acc", run_id="r1")
    assert totals == {"prompt_tokens": 150, "completion_tokens": 30,
                      "total_tokens": 180, "calls": 2, "steps": {"extract": 180}}
    assert fc.rows == [("doc:acc", "r1", "extract", MODEL, 150, 30, 180, 2)]
    assert cost.flush(FakeConn(), "doc:acc")["total_tokens"] == 0


def test_nested_attribute_restores_outer_step():
    with cost.attribute("doc:nest", "extract"):
        cost.record(MODEL, _usage(1, 1))
        with cost.attribute("doc:nest", "verify"):
            cost.record(MODEL, _usage(2, 2))
        cost.record(MODEL, _usage(3, 3))
    fc = FakeConn()
    totals = cost.flush(fc, "doc:nest")
    assert totals["steps"] == {"extract": 8, "verify": 4}


def test_bound_carries_attribution_into_pool_threads():
    def work(doc_id, n):
        for _ in range(n):
            cost.record(MODEL, _usage(10, 2))

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(cost.bound(work, d, "extract"), d, 3)
                for d in ("doc:t1", "doc:t2")]
        for f in futs:
            f.result()
    t1 = cost.flush(FakeConn(), "doc:t1")
    t2 = cost.flush(FakeConn(), "doc:t2")
    assert t1["total_tokens"] == t2["total_tokens"] == 36
    assert t1["calls"] == t2["calls"] == 3


def test_missing_or_zero_usage_is_skipped():
    with cost.attribute("doc:zero", "extract"):
        cost.record(MODEL, None)
        cost.record(MODEL, _usage(0, 0))
        cost.record(MODEL, SimpleNamespace())  # server reported no token fields
    assert cost.flush(FakeConn(), "doc:zero")["total_tokens"] == 0


def test_total_falls_back_to_prompt_plus_completion():
    with cost.attribute("doc:fb", "extract"):
        cost.record(MODEL, SimpleNamespace(prompt_tokens=7, completion_tokens=3))
    assert cost.flush(FakeConn(), "doc:fb")["total_tokens"] == 10


def test_make_llm_records_response_usage(monkeypatch):
    import openai

    class FakeCompletions:
        def parse(self, **kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(parsed="ok"))],
                usage=_usage(7, 3),
            )

    class FakeClient:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr(openai, "OpenAI", FakeClient)
    monkeypatch.delenv("DOCGRAPH_MODEL", raising=False)
    llm = _make_llm(Settings())
    with cost.attribute("doc:client", "metadata"):
        assert llm("text", None, "system") == "ok"
    fc = FakeConn()
    totals = cost.flush(fc, "doc:client")
    assert totals["total_tokens"] == 10
    assert fc.rows[0][2:4] == ("metadata", "qwen3:14b")


# --- integration: real pipeline phases against the isolated test store ---

PROSE_DOC = """Some prose introduction without a structured title line.
All permanent staff are entitled to 25 days of annual leave per leave year.
"""


@pytest.fixture
def prose_doc(tmp_path):
    p = tmp_path / "prose.md"
    p.write_text(PROSE_DOC, encoding="utf-8")
    return p


@pytest.fixture
def metered_llm(fake_llm):
    """fake_llm plus a fixed usage report on every call, like a real server."""

    def llm(text, schema, system):
        cost.record(MODEL, _usage(100, 20))
        if getattr(schema, "__name__", "") == "Verdicts":
            return schema(verdicts=[])  # judge schema: no verdicts
        return fake_llm(text, schema, system)

    return llm


@requires_pg
def test_ingest_attributes_metadata_and_extract(conn, settings, embedder,
                                                prose_doc, metered_llm):
    reports = ingest_paths([str(prose_doc)], settings, embedder=embedder, llm=metered_llm)
    assert reports[0].status == "ingested"
    assert reports[0].facts >= 1 and not reports[0].errors
    doc_id = reports[0].doc_id

    rows = conn.execute(
        "SELECT step, model, prompt_tokens, completion_tokens, total_tokens, calls "
        "FROM pro_doc_usage WHERE doc_id = %s ORDER BY step", (doc_id,)
    ).fetchall()
    steps = {r[0]: r for r in rows}
    # prose head has no Title/Effective cue -> LLM metadata; cascade off -> LLM extract
    assert set(steps) == {"metadata", "extract"}
    assert all(r[1] == MODEL for r in rows)
    assert steps["metadata"][5] == 1
    assert steps["extract"][5] >= 1
    total_calls = sum(r[5] for r in rows)
    assert sum(r[4] for r in rows) == 120 * total_calls
    assert reports[0].tokens == 120 * total_calls

    usage = cost.doc_usage(conn, doc_id)
    assert usage["total_tokens"] == 120 * total_calls
    assert usage["prompt_tokens"] == 100 * total_calls
    assert usage["completion_tokens"] == 20 * total_calls


@requires_pg
def test_verify_step_is_attributed(conn, settings, embedder, prose_doc, metered_llm):
    settings = replace(settings, verify_on_ingest=True)
    reports = ingest_paths([str(prose_doc)], settings, embedder=embedder, llm=metered_llm)
    doc_id = reports[0].doc_id
    steps = {r[0] for r in conn.execute(
        "SELECT DISTINCT step FROM pro_doc_usage WHERE doc_id = %s", (doc_id,)
    ).fetchall()}
    assert "verify" in steps
    verify_calls = conn.execute(
        "SELECT sum(calls) FROM pro_doc_usage WHERE doc_id = %s AND step = 'verify'",
        (doc_id,),
    ).fetchone()[0]
    assert reports[0].tokens >= 120 * int(verify_calls)


@requires_pg
def test_refine_attributes_extract_and_verify(conn, settings, embedder,
                                              prose_doc, metered_llm):
    from docgraph_pro.refine import refine_document

    reports = ingest_paths([str(prose_doc)], settings, embedder=embedder, llm=metered_llm)
    doc_id = reports[0].doc_id
    ingest_tokens = reports[0].tokens

    report = refine_document(conn, settings, doc_id, llm=metered_llm, emb=embedder)
    assert report["usage"]["total_tokens"] > 0
    steps = {r[0] for r in conn.execute(
        "SELECT DISTINCT step FROM pro_doc_usage WHERE doc_id = %s", (doc_id,)
    ).fetchall()}
    assert {"refine_extract", "refine_verify"} <= steps

    usage = cost.doc_usage(conn, doc_id)
    assert usage["total_tokens"] == ingest_tokens + report["usage"]["total_tokens"]
    top = cost.top_usage(conn)
    assert top[0]["doc_id"] == doc_id
    assert top[0]["total_tokens"] == usage["total_tokens"]


@requires_pg
def test_regex_tier_docs_record_no_llm_tokens(conn, settings, embedder, fake_llm, tmp_path):
    structured = tmp_path / "policy.md"
    structured.write_text(
        "Title: Annual Leave Policy 2025\nEffective from: 2025-04-01\n"
        "All permanent staff are entitled to 25 days of annual leave per leave year. "
        "Annual leave must be approved by the employee's line manager before booking. "
        "Up to 5 days of unused annual leave may be carried into the following leave year.\n",
        encoding="utf-8",
    )
    settings = replace(settings, cascade=True, cascade_ml=False)
    reports = ingest_paths([str(structured)], settings, embedder=embedder)
    assert reports[0].status == "ingested"
    assert reports[0].tokens == 0
    assert conn.execute(
        "SELECT count(*) FROM pro_doc_usage WHERE doc_id = %s", (reports[0].doc_id,)
    ).fetchone()[0] == 0
