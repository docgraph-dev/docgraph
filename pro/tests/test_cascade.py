# SPDX-License-Identifier: AGPL-3.0-or-later
"""Cascade extraction: deterministic -> ML -> small LLM -> big LLM (gated)."""

import importlib.util
from dataclasses import replace

import pytest

from docgraph_pro import cascade
from docgraph_pro.config import Settings
from docgraph_pro.ontology import Ontology

from conftest import requires_pg

POLICY = (
    "All permanent staff are entitled to 25 days of annual leave per leave year. "
    "Annual leave must be approved by the employee's line manager before booking. "
    "Up to 5 days of unused annual leave may be carried into the following leave year."
)
PROSE = "The committee reviewed the proposal and recorded attendance."


def test_score_extraction_bounds():
    from docgraph.models import ChunkExtraction, Relation

    x = ChunkExtraction(relations=[
        Relation(subject="Staff", predicate="entitled_to", object="25 days annual leave",
                 evidence=POLICY.split(". ")[0] + "."),
    ])
    s = cascade.score_extraction(x, 1, POLICY)
    assert 0.0 <= s <= 1.0 and s > 0.5
    empty = cascade.score_extraction(ChunkExtraction(), 0, POLICY)
    assert empty == 0.0


def test_cheap_tiers_regex_accepts_policy():
    ont = Ontology.load()
    s = Settings(cascade=True, cascade_ml=False)
    out = cascade.cheap_tiers(POLICY, "policy", s, ont)
    assert out is not None and out.tier == "regex" and out.accepted
    assert len(out.extraction.relations) >= 3


def test_cheap_tiers_prose_escalates():
    ont = Ontology.load()
    s = Settings(cascade=True, cascade_ml=False)
    assert cascade.cheap_tiers(PROSE, "other", s, ont) is None


def test_judge_gate_escalates_on_low_verified():
    from docgraph.models import ChunkExtraction, Relation

    ont = Ontology.load()
    x = ChunkExtraction(relations=[
        Relation(subject="Staff", predicate="entitled_to", object="25 days annual leave",
                 evidence=POLICY.split(". ")[0] + "."),
    ])

    def judge_llm(text, schema, system):
        assert schema.__name__ == "Verdicts"
        n = text.count("\n") + 1
        return schema(verdicts=[
            {"index": i, "entailed": False, "corrected_predicate": None, "reason": "no"}
            for i in range(n)
        ])

    rate, esc = cascade.judge_gate(x, judge_llm, ont, sample=6, threshold=0.7)
    assert rate == 0.0 and esc is True

    def good_llm(text, schema, system):
        n = text.count("\n") + 1
        return schema(verdicts=[
            {"index": i, "entailed": True, "corrected_predicate": None, "reason": "ok"}
            for i in range(n)
        ])

    rate2, esc2 = cascade.judge_gate(x, good_llm, ont, sample=6, threshold=0.7)
    assert rate2 == 1.0 and esc2 is False


def _gliner_works() -> bool:
    if not importlib.util.find_spec("gliner"):
        return False
    try:
        from gliner import GLiNER  # noqa: F401
        return True
    except Exception:
        # e.g. a torch build without torch.jit.script (some +cpu wheels); the
        # cascade degrades to the LLM tier in that case
        return False


@pytest.mark.skipif(not _gliner_works(), reason="gliner unavailable/incompatible torch")
def test_gliner_extract_entities():
    ont = Ontology.load()
    try:
        x, proposed = cascade.gliner_extract(POLICY, ont, Settings().gliner_model)
    except Exception as e:  # model download may be unavailable offline
        pytest.skip(f"gliner model unavailable: {e}")
    assert x.entities  # zero-shot NER finds entities
    assert proposed >= 0


@requires_pg
def test_pipeline_cascade_regex_skips_llm(conn, settings, embedder, tmp_path):
    from docgraph.models import DocMeta
    from docgraph_pro import db
    from docgraph_pro.pipeline import ingest_paths

    doc = tmp_path / "policy.md"
    doc.write_text("Title: Cascade Policy\n" + POLICY, encoding="utf-8")

    def meta_only(text, schema, system):
        if schema is DocMeta:
            return DocMeta(title="Cascade Policy", doc_type="policy")
        raise AssertionError("LLM must not run when regex tier accepts")

    s = replace(settings, cascade=True, cascade_ml=False)
    reports = ingest_paths([str(doc)], s, embedder=embedder, llm=meta_only)
    assert reports[0].status == "ingested" and reports[0].facts >= 3
    m = db.doc_metrics(conn, reports[0].doc_id)[0]
    assert m["extraction_tier"] == "regex" and m["escalated"] is False


@requires_pg
def test_pipeline_cascade_big_model_gate(conn, settings, embedder, tmp_path, monkeypatch):
    from docgraph.models import ChunkExtraction, DocMeta, Entity, Relation
    from docgraph_pro import db
    from docgraph_pro.pipeline import ingest_paths

    doc = tmp_path / "prose.md"
    doc.write_text(
        "Title: Prose\nThe committee reviewed the proposal and recorded attendance. "
        "The committee approved the budget for the project.",
        encoding="utf-8",
    )
    ev1 = "The committee reviewed the proposal and recorded attendance."
    ev2 = "The committee approved the budget for the project."

    def small_llm(text, schema, system):
        if schema is DocMeta:
            return DocMeta(title="Prose", doc_type="other")
        if getattr(schema, "__name__", "") == "Verdicts":
            n = text.count("\n") + 1
            return schema(verdicts=[
                {"index": i, "entailed": False, "corrected_predicate": None, "reason": "no"}
                for i in range(n)
            ])
        return ChunkExtraction(entities=[Entity(name="committee", type="Organisation")],
                               relations=[Relation(subject="committee", predicate="references",
                                                   object="proposal", evidence=ev1)])

    def big_llm(text, schema, system):
        if schema is DocMeta:
            return DocMeta(title="Prose", doc_type="other")
        if getattr(schema, "__name__", "") == "Verdicts":
            n = text.count("\n") + 1
            return schema(verdicts=[
                {"index": i, "entailed": True, "corrected_predicate": None, "reason": "ok"}
                for i in range(n)
            ])
        return ChunkExtraction(entities=[Entity(name="committee", type="Organisation")],
                               relations=[
                                   Relation(subject="committee", predicate="references",
                                            object="proposal", evidence=ev1),
                                   Relation(subject="committee", predicate="approved_by",
                                            object="budget", evidence=ev2),
                               ])

    monkeypatch.setattr("docgraph_pro.pipeline._make_llm",
                        lambda settings, model=None, **kw: big_llm)
    s = replace(settings, cascade=True, cascade_ml=False, big_model="big-test",
                big_threshold=0.7, judge_sample=6)
    reports = ingest_paths([str(doc)], s, embedder=embedder, llm=small_llm)
    assert reports[0].status == "ingested"
    m = db.doc_metrics(conn, reports[0].doc_id)[0]
    assert m["extraction_tier"] == "big_llm"
    assert m["verified_rate"] == 0.0  # small-LLM judge gate failed -> escalated
    assert reports[0].facts == 2  # big model found the extra relation
