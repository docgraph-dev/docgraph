# SPDX-License-Identifier: AGPL-3.0-or-later
"""End-to-end ingestion of PDF / DOCX / PPTX / XLSX via docling.

Skipped when docling (the [pdf] extra) or the fixture generators are absent.
First run downloads docling's layout models; later runs use the cache.
"""

import importlib.util

import pytest

from docgraph_pro.pipeline import ingest_paths

from conftest import FakeEmbedder, requires_pg

DOCLING = importlib.util.find_spec("docling") is not None
pytestmark = [requires_pg, pytest.mark.skipif(not DOCLING, reason="docling not installed")]

SENTENCE = "All permanent staff are entitled to 25 days of annual leave per leave year."


@pytest.fixture(scope="module")
def office_files(tmp_path_factory):
    docx = pytest.importorskip("docx")
    pptx = pytest.importorskip("pptx")
    openpyxl = pytest.importorskip("openpyxl")
    fpdf = pytest.importorskip("fpdf")

    out = tmp_path_factory.mktemp("office")
    files = {}

    d = docx.Document()
    d.add_heading("Title: Office Policy DOCX", 0)
    d.add_paragraph(SENTENCE)
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "Entitlement"
    t.cell(0, 1).text = "Days"
    t.cell(1, 0).text = "Annual leave"
    t.cell(1, 1).text = "25"
    p = out / "policy.docx"
    d.save(p)
    files["docx"] = p

    pr = pptx.Presentation()
    slide = pr.slides.add_slide(pr.slide_layouts[1])
    slide.shapes.title.text = "Title: Office Policy PPTX"
    slide.placeholders[1].text = SENTENCE
    p = out / "policy.pptx"
    pr.save(p)
    files["pptx"] = p

    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"] = "Title: Office Policy XLSX"
    ws["A2"] = "Entitlement"
    ws["B2"] = SENTENCE
    ws["A3"] = "Days"
    ws["B3"] = 25
    p = out / "policy.xlsx"
    wb.save(p)
    files["xlsx"] = p

    pdf = fpdf.FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=11)
    pdf.multi_cell(w=180, h=6, text="Title: Office Policy PDF\n" + SENTENCE)
    p = out / "policy.pdf"
    pdf.output(p)
    files["pdf"] = p

    return files


@pytest.mark.parametrize("fmt", ["docx", "pptx", "xlsx", "pdf"])
def test_office_format_ingests(conn, settings, office_files, fake_llm, fmt):
    path = office_files[fmt]
    reports = ingest_paths([str(path)], settings, embedder=FakeEmbedder())
    assert len(reports) == 1
    r = reports[0]
    assert r.status == "ingested", f"{fmt}: {r.reason}"
    assert r.facts == 1  # evidence sentence survived parsing + gate
    row = conn.execute(
        "SELECT object, evidence FROM pro_facts WHERE doc_id = %s", (r.doc_id,)
    ).fetchone()
    assert row[0] == "25 days annual leave"
    assert "25 days of annual leave" in row[1]


@pytest.mark.parametrize("fmt", ["docx", "pptx", "xlsx", "pdf"])
def test_office_gold_vs_noise(conn, settings, office_files, fmt):
    """Gold-standard harness: a noisy extractor proposes 4 relations; the gate
    must keep exactly the gold one (precision 1.0, recall 1.0 on this fixture)."""
    from docgraph.models import ChunkExtraction, DocMeta, Entity, Relation

    def noisy_llm(text, schema, system):
        if schema is DocMeta:
            return DocMeta(title="Title: Office Policy", doc_type="policy")
        return ChunkExtraction(
            entities=[Entity(name="Staff", type="Concept")],
            relations=[
                # gold: verbatim clause mentioning subject and object
                Relation(subject="Staff", predicate="entitled_to",
                         object="25 days annual leave", evidence=SENTENCE),
                # noise: bibliographic metadata with a short anchor
                Relation(subject="Article", predicate="references",
                         object="DOI 10.1/x", evidence="DOI: 10.1/x"),
                # noise: object not mentioned in the evidence
                Relation(subject="Staff", predicate="entitled_to",
                         object="99 weeks sabbatical", evidence=SENTENCE),
                # noise: subject not mentioned in the evidence
                Relation(subject="Contractors", predicate="entitled_to",
                         object="25 days annual leave", evidence=SENTENCE),
            ],
        )

    path = office_files[fmt]
    reports = ingest_paths([str(path)], settings, embedder=FakeEmbedder(), llm=noisy_llm)
    r = reports[0]
    assert r.status == "ingested", f"{fmt}: {r.reason}"
    assert r.facts == 1, f"{fmt}: gate kept {r.facts}, expected only the gold relation"
    row = conn.execute(
        "SELECT subject, object FROM pro_facts WHERE doc_id = %s", (r.doc_id,)
    ).fetchone()
    assert row == ("Staff", "25 days annual leave")


@pytest.mark.parametrize("fmt", ["md", "docx", "pptx", "xlsx", "pdf"])
def test_gold_corpus_accuracy_metrics(fmt, tmp_path):
    """Deterministic accuracy evaluation: noisy proposals through the production
    gate must yield precision = recall = F1 = 1.0 against the annotated gold."""
    from docgraph_pro import goldcorpus, metrics
    from docgraph_pro.ontology import Ontology
    from docgraph_pro.pipeline import pro_parse

    files = goldcorpus.build(tmp_path)
    md, _ = pro_parse(str(files[fmt]))
    ont = Ontology.load()
    kept = goldcorpus.gate_filter(goldcorpus.noisy_proposals(), md, ont)
    rep = metrics.evaluate(kept, goldcorpus.GOLD, ont)
    assert (rep.tp, rep.fp, rep.fn) == (3, 0, 0), (
        f"{fmt}: P={rep.precision} R={rep.recall} "
        f"fp={rep.false_positives} missed={rep.missed}"
    )
    assert rep.precision == rep.recall == rep.f1 == 1.0
