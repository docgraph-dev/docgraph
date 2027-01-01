# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fast unit tests — no database, no network."""

import pytest

from docgraph_pro.confidence import score_relation
from docgraph_pro.config import Settings
from docgraph_pro.embeddings import text_sha
from docgraph_pro.pipeline import collect_paths
from docgraph_pro.resolve import norm_name
from docgraph_pro.search import rrf_fuse


def test_norm_name_casefold_punct_ws():
    assert norm_name("  Human   Resources!! ") == "human resources"
    assert norm_name("HR-POL-014") == "hr pol 014"
    assert norm_name("CAFÉ") == "café"


def test_rrf_fuse_orders_by_combined_rank():
    scores = rrf_fuse([[1, 2, 3], [3, 4, 1]], k=60)
    assert scores[1] == pytest.approx(1 / 61 + 1 / 63)
    assert scores[3] == pytest.approx(1 / 63 + 1 / 61)
    assert scores[1] == scores[3]
    assert scores[2] == pytest.approx(1 / 62)
    assert scores[4] == pytest.approx(1 / 62)


def test_rrf_empty():
    assert rrf_fuse([]) == {}
    assert rrf_fuse([[], []]) == {}


def test_text_sha_stable_and_distinct():
    assert text_sha("abc") == text_sha("abc")
    assert text_sha("abc") != text_sha("abd")
    assert len(text_sha("abc")) == 64


def test_confidence_bounds_and_signals():
    base = score_relation("Staff", "entitled_to", "25 days", "short")
    assert 0.0 <= base <= 1.0
    rich = score_relation(
        "Staff", "entitled_to", "25 days annual leave",
        "All permanent staff are entitled to 25 days of annual leave per leave year.",
        known_predicates=frozenset({"entitled_to"}),
        subject_known=True,
        has_valid_from=True,
    )
    assert rich > base
    assert rich <= 1.0


def test_collect_paths_rejects_unknown_suffix(tmp_path):
    f = tmp_path / "x.exe"
    f.write_bytes(b"nope")
    with pytest.raises(SystemExit):
        collect_paths([str(f)], recursive=False)


def test_collect_paths_recursive(tmp_path):
    (tmp_path / "a.md").write_text("a", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "b.txt").write_text("b", encoding="utf-8")
    (sub / "c.exe").write_bytes(b"x")
    found = collect_paths([str(tmp_path)], recursive=True)
    assert {p.name for p in found} == {"a.md", "b.txt"}


def test_collect_paths_dir_requires_recursive(tmp_path):
    with pytest.raises(SystemExit):
        collect_paths([str(tmp_path)], recursive=False)


def test_settings_env(monkeypatch):
    monkeypatch.setenv("DOCGRAPH_PRO_DSN", "postgresql://x/y")
    monkeypatch.setenv("DOCGRAPH_PRO_CONCURRENCY", "3")
    monkeypatch.setenv("DOCGRAPH_PRO_EMBED_PROVIDER", "endpoint")
    s = Settings.from_env()
    assert s.dsn == "postgresql://x/y"
    assert s.concurrency == 3
    assert s.embed_provider == "endpoint"


def test_complexity_buckets():
    from docgraph_pro.queue import complexity_of

    assert complexity_of(1_000) == "simple"
    assert complexity_of(50_000) == "standard"
    assert complexity_of(500_000) == "dense"


def test_map_path():
    from docgraph_pro.queue import map_path

    s = Settings(path_map="benchmarks/corpus=/data/corpus")
    assert map_path("benchmarks\\corpus\\medical\\a.md", s) == "/data/corpus/medical/a.md"
    assert map_path("benchmarks/corpus/medical/a.md", s) == "/data/corpus/medical/a.md"
    assert map_path("/other/a.md", s) == "/other/a.md"
    assert map_path("x.md", Settings()) == "x.md"


def test_jats_clean():
    from docgraph_pro.corpus import jats_clean

    xml = (
        b"<article><front><article-meta>"
        b"<title-group><article-title>Test Paper</article-title></title-group>"
        b"<article-id pub-id-type='doi'>10.1/x</article-id>"
        b"</article-meta></front>"
        b"<body><sec><title>Methods</title><p>We did things.</p></sec></body></article>"
    )
    md = jats_clean(xml, {"pmcid": "PMC1", "pubYear": "2024"})
    assert "# Test Paper" in md
    assert "## Methods" in md
    assert "We did things." in md
    assert "10.1/x" in md and "PMC1" in md


def test_chunks_small_doc_single():
    from docgraph_pro.chunking import chunks

    assert chunks("short text") == ["short text"]


def test_chunks_table_atomic():
    from docgraph_pro.chunking import chunks

    table = "| A | B |\n|---|---|\n" + "\n".join(f"| r{i} | v{i} |" for i in range(40))
    md = "intro paragraph\n\n" + table + "\n\noutro paragraph"
    cs = chunks(md, size=600, overlap=50)
    table_chunks = [c for c in cs if "| r0 |" in c]
    assert len(table_chunks) == 1
    assert "| r39 |" in table_chunks[0]  # whole table in one chunk


def test_chunks_heading_not_stranded():
    from docgraph_pro.chunking import chunks

    md = ("# Section One\n" + "word " * 900 + "\n# Section Two\n" + "more " * 100)
    cs = chunks(md, size=3000, overlap=100)
    assert all(not c.strip().endswith("# Section Two") for c in cs)
    assert any(c.startswith("# Section Two") for c in cs)


def test_chunks_long_paragraph_sentence_split():
    from docgraph_pro.chunking import chunks

    para = "This is a sentence. " * 400
    cs = chunks(para, size=1000, overlap=0)
    assert len(cs) > 1
    assert all(c.endswith(".") for c in cs[:-1])


def test_gate_dehyphenation():
    from docgraph_pro.evidence import norm, passes_gate

    assert norm("entitle-\nment") == "entitlement"
    chunk_raw = "All staff have an entitle-\nment of 25 days of annual leave per year."
    ev = "All staff have an entitlement of 25 days of annual leave per year."
    assert passes_gate("Staff", "25 days of annual leave", ev, norm(chunk_raw))
    good = "All permanent staff are entitled to 25 days of annual leave per leave year."
    assert passes_gate("Staff", "25 days annual leave", good, norm(good))


def test_gate_rejects_weak_anchors():
    from docgraph_pro.evidence import norm, passes_gate

    ev = "Journal: Oncology Research"
    assert not passes_gate("Oncology Research", "Journal", ev, norm(ev))  # too short
    long_weak = "Journal: Oncology Research is the journal of the article."
    assert not passes_gate("Article 56", "Journal: Oncology Research", long_weak, norm(long_weak))
    good = "All permanent staff are entitled to 25 days of annual leave per leave year."
    assert not passes_gate("Contractors", "25 days annual leave", good, norm(good))
    assert not passes_gate("Staff", "99 weeks sabbatical", good, norm(good))


def test_ontology_normalization_and_schema():
    from docgraph_pro.ontology import Ontology

    o = Ontology()
    assert o.normalize_predicate("entitled to") == "entitled_to"
    assert o.normalize_predicate("is issued by") == "issued_by"
    assert o.normalize_predicate("entitled_to") == "entitled_to"
    schema = o.chunk_schema()
    json_schema = schema.model_json_schema()
    rel = json_schema["$defs"]["ProRelation"]["properties"]["predicate"]
    assert "entitled_to" in rel["enum"]
    assert o.chunk_schema() is schema  # cached


def test_mergeable_version_digits():
    from docgraph_pro.resolve import mergeable

    assert not mergeable("annual leave policy 2025", "annual leave policy 2026")
    assert mergeable("human resources", "human resourses")
    assert mergeable("policy v2", "policy v2")
    assert mergeable("staff", "staff members")


def test_metrics_precision_recall_f1():
    from types import SimpleNamespace

    from docgraph_pro.metrics import evaluate

    gold = [
        {"subject": "Staff", "predicate": "entitled_to", "object": "25 days annual leave"},
        {"subject": "Annual leave", "predicate": "approved_by", "object": "line manager"},
    ]
    extracted = [
        SimpleNamespace(subject="Staff", predicate="entitled to", object="25 days annual leave"),
        SimpleNamespace(subject="Staff", predicate="entitled_to", object="99 weeks sabbatical"),
    ]
    rep = evaluate(extracted, gold)
    assert (rep.tp, rep.fp, rep.fn) == (1, 1, 1)
    assert rep.precision == 0.5 and rep.recall == 0.5 and rep.f1 == 0.5
    assert rep.missed and rep.false_positives


def test_regex_extract_policy_relations():
    from docgraph_pro.tiered import regex_extract

    md = (
        "All permanent staff are entitled to 25 days of annual leave per leave year. "
        "Annual leave must be approved by the employee's line manager before booking. "
        "Up to 5 days of unused annual leave may be carried into the following leave year."
    )
    x, proposed = regex_extract(md)
    preds = {r.predicate for r in x.relations}
    assert {"entitled_to", "approved_by", "carried_into"} <= preds
    assert proposed >= 3
    for r in x.relations:
        assert r.evidence in md or r.evidence.rstrip(".") in md


def test_regex_extract_expanded_relations():
    from docgraph_pro import evidence
    from docgraph_pro.tiered import regex_extract

    md = (
        "The treatment requires regular blood monitoring. "
        "This policy applies to all permanent staff. "
        "The biomarker is part of the diagnostic pathway. "
        "The clinic is located in central London. "
        "The dose increases to 40 mg daily. "
        "The dose decreases to 10 mg daily. "
        "The study reports improved overall survival."
    )
    x, _ = regex_extract(md)
    preds = {r.predicate for r in x.relations}
    assert {"requires", "applies_to", "part_of", "located_in",
            "increases_to", "decreases_to", "reports"} <= preds
    nch = evidence.norm(md)
    for r in x.relations:
        assert evidence.passes_gate(r.subject, r.object, r.evidence, nch)


def test_predicate_type_inference():
    from docgraph_pro.ontology import predicate_type
    from docgraph_pro.tiered import regex_extract

    assert predicate_type("treats", "subject") == "Treatment"
    assert predicate_type("treats", "object") == "Disease"
    assert predicate_type("located_in", "object") == "Location"
    assert predicate_type("unknown_pred") == "Concept"
    x, _ = regex_extract("Aspirin treats headache.")
    types = {e.name: e.type for e in x.entities}
    assert types.get("Aspirin") == "Treatment"


def test_corroborated_confidence_boost():
    from docgraph_pro.confidence import corroborated_confidence

    assert corroborated_confidence(0.7, 0) == 0.7
    assert corroborated_confidence(0.7, 1) > 0.7
    assert corroborated_confidence(0.7, 4) > corroborated_confidence(0.7, 1)
    assert corroborated_confidence(0.99, 100) <= 1.0


def test_tier_assess_accept_and_escalate():
    from docgraph_pro.tiered import extract_tier1

    good = (
        "All permanent staff are entitled to 25 days of annual leave per leave year. "
        "Annual leave must be approved by the employee's line manager before booking. "
        "Up to 5 days of unused annual leave may be carried into the following leave year."
    )
    t = extract_tier1(good)
    assert t.accepted and t.score >= 0.7 and len(t.extraction.relations) >= 3
    poor = "The committee reviewed the proposal. Attendance was recorded."
    t2 = extract_tier1(poor)
    assert not t2.accepted and t2.score < 0.7


def test_metrics_relaxed_tier():
    from types import SimpleNamespace

    from docgraph_pro.metrics import evaluate

    gold = [{"subject": "Staff", "predicate": "entitled_to", "object": "25 days annual leave"}]
    extracted = [
        # same claim, longer surface form -> strict miss, relaxed hit
        SimpleNamespace(subject="Staff", predicate="entitled_to",
                        object="25 days of annual leave per leave year"),
    ]
    rep = evaluate(extracted, gold)
    assert (rep.tp, rep.fp, rep.fn) == (0, 1, 1)
    assert rep.relaxed_tp == 1 and rep.relaxed_fp == 0 and rep.relaxed_fn == 0
    assert rep.relaxed_f1 == 1.0
    # different predicate never matches even relaxed
    other = [SimpleNamespace(subject="Staff", predicate="requires", object="25 days annual leave")]
    rep2 = evaluate(other, gold)
    assert rep2.relaxed_tp == 0


def test_metrics_multiset_and_combine():
    from types import SimpleNamespace

    from docgraph_pro.metrics import combine, evaluate

    gold = [{"subject": "A", "predicate": "references", "object": "B"}]
    extracted = [
        SimpleNamespace(subject="A", predicate="references", object="B"),
        SimpleNamespace(subject="A", predicate="references", object="B"),
    ]
    rep = evaluate(extracted, gold)
    assert (rep.tp, rep.fp, rep.fn) == (1, 1, 0)  # duplicate beyond gold = FP
    empty = evaluate([], [])
    assert empty.precision == 0.0 and empty.f1 == 0.0
    total = combine([rep, rep])
    assert (total.tp, total.fp) == (2, 2)
    assert total.precision == 0.5


def test_regex_meta_policy_head():
    from datetime import date

    from docgraph_pro.pipeline import regex_meta

    md = ("Title: Annual Leave Policy 2026\nEffective from: 2026-04-01\n"
          "Supersedes: Annual Leave Policy 2025\nReference: HR-POL-014\n"
          "All permanent staff are entitled to 27 days of annual leave.\n")
    m = regex_meta(md)
    assert m is not None
    assert m.title == "Annual Leave Policy 2026" and m.doc_type == "policy"
    assert m.effective_from == date(2026, 4, 1)
    assert m.supersedes == ["Annual Leave Policy 2025"]
    assert m.reference == "HR-POL-014"


def test_regex_meta_article_head():
    from docgraph_pro.pipeline import regex_meta

    md = ("# Remnant Cholesterol in Young Adulthood\n\n"
          "Journal: Circulation · 2023\nDOI: 10.1161/CIRCIMAGING.123.015589\n"
          "Authors: XuXinghao, WangZhaoyan\nPMCID: PMC10659242\n\n## Abstract\n"
          "Recent studies have shown things.\n")
    m = regex_meta(md)
    assert m is not None
    assert m.title == "Remnant Cholesterol in Young Adulthood"
    assert m.doc_type == "article" and m.effective_from is None
    assert m.reference == "10.1161/CIRCIMAGING.123.015589"
    assert m.authors == ["XuXinghao", "WangZhaoyan"]


def test_regex_meta_escalates_ambiguous():
    from docgraph_pro.pipeline import regex_meta

    assert regex_meta("Title: Prose\nThe committee reviewed the proposal.\n") is None
    assert regex_meta("No title at all, just prose.\n") is None
    # ISO date without an explicit effective cue -> the LLM decides
    assert regex_meta("Title: Report\nSome date 2026-01-01 in text.\n") is None
    assert regex_meta("Title: Bad\nEffective from: 2026-13-99\n") is None


def test_csv_native_parse(tmp_path):
    from docgraph_pro.pipeline import collect_paths, pro_parse

    csv = tmp_path / "data.csv"
    csv.write_text("country,year,value\nFrance,2020,42\n", encoding="utf-8")
    assert collect_paths([str(csv)], False) == [csv]
    md, sha = pro_parse(str(csv))
    assert "| France | 2020 | 42 |" in md and len(sha) == 64
    assert md.splitlines()[0] == "| country | year | value |"


def test_table_extract_and_gate():
    from docgraph_pro import evidence, tiered

    md = ("| country | year | deaths |\n| --- | --- | --- |\n"
          "| France | 2020 | 42 |\n| Germany | 2020 | 51 |\n"
          "| Spain | 2021 | 33 |\n")
    x, proposed = tiered.table_extract(md)
    assert proposed == 6 and len(x.relations) == 6
    r = x.relations[0]
    assert (r.subject, r.predicate, r.object) == ("France", "year", "2020")
    assert r.evidence == "| France | 2020 | 42 |"
    nch = evidence.norm(md)
    assert all(evidence.passes_gate(r.subject, r.object, r.evidence, nch)
               for r in x.relations)
    # narrow row passes the scoped table-row rule; short prose still fails
    assert evidence.passes_gate("France", "42", "| France | 42 |",
                                evidence.norm("| France | 42 |"))
    assert not evidence.passes_gate("France", "42", "France 42",
                                    evidence.norm("France 42"))
    res = tiered.assess(x, proposed, md)
    assert res.accepted and res.score >= 0.7


def test_table_extract_skips_junk():
    from docgraph_pro import tiered

    md = ("|  | year |\n| --- | --- |\n|  | 2020 |\n"
          "| France |  |\n| Germany | 2021 |\n")
    x, proposed = tiered.table_extract(md)
    assert proposed == 1  # empty subject/cells skipped
    assert x.relations[0].subject == "Germany"
