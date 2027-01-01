# SPDX-License-Identifier: AGPL-3.0-or-later
"""Annotated gold corpus for accuracy evaluation.

The same content is rendered into DOCX / PPTX / XLSX / PDF (and markdown), with
hand-annotated gold relations and metadata noise bait. Used by the test harness
(deterministic gate evaluation) and `pro evaluate --live` (real LLM extraction).
"""

from pathlib import Path

from docgraph.models import ChunkExtraction, DocMeta, Entity, Relation

SENTENCES = [
    "All permanent staff are entitled to 25 days of annual leave per leave year.",
    "Annual leave must be approved by the employee's line manager before booking.",
    "Up to 5 days of unused annual leave may be carried into the following leave year.",
]
NOISE_LINES = ["DOI: 10.1234/example", "Article ID: 56", "Journal: Example Research"]

GOLD = [
    {"subject": "Staff", "predicate": "entitled_to", "object": "25 days annual leave",
     "evidence": SENTENCES[0]},
    {"subject": "Annual leave", "predicate": "approved_by", "object": "employee's line manager",
     "evidence": SENTENCES[1]},
    {"subject": "unused annual leave", "predicate": "carried_into", "object": "following leave year",
     "evidence": SENTENCES[2]},
]

TABLE_ROWS = [("Entitlement", "Days"), ("Annual leave", "25"), ("Carry-over", "5")]


def markdown() -> str:
    lines = ["# Title: Gold Policy", ""]
    lines += [s + "\n" for s in SENTENCES]
    lines += NOISE_LINES + [""]
    lines += ["| " + " | ".join(TABLE_ROWS[0]) + " |", "|---|---|"]
    lines += ["| " + " | ".join(r) + " |" for r in TABLE_ROWS[1:]]
    return "\n".join(lines)


def build(out: Path) -> dict[str, Path]:
    """Render the gold content into every supported office format."""
    from docx import Document
    from fpdf import FPDF
    from openpyxl import Workbook
    from pptx import Presentation

    out.mkdir(parents=True, exist_ok=True)
    files: dict[str, Path] = {}

    md = out / "gold.md"
    md.write_text(markdown(), encoding="utf-8")
    files["md"] = md

    d = Document()
    d.add_heading("Title: Gold Policy", 0)
    for s in SENTENCES:
        d.add_paragraph(s)
    for line in NOISE_LINES:
        d.add_paragraph(line)
    t = d.add_table(rows=len(TABLE_ROWS), cols=2)
    for i, row in enumerate(TABLE_ROWS):
        for j, val in enumerate(row):
            t.cell(i, j).text = val
    p = out / "gold.docx"
    d.save(p)
    files["docx"] = p

    pr = Presentation()
    for i, s in enumerate(SENTENCES):
        slide = pr.slides.add_slide(pr.slide_layouts[1])
        slide.shapes.title.text = f"Title: Gold Policy {i + 1}" if i == 0 else f"Section {i + 1}"
        slide.placeholders[1].text = s
    slide = pr.slides.add_slide(pr.slide_layouts[1])
    slide.shapes.title.text = "Metadata"
    slide.placeholders[1].text = "\n".join(NOISE_LINES)
    p = out / "gold.pptx"
    pr.save(p)
    files["pptx"] = p

    wb = Workbook()
    ws = wb.active
    ws.title = "Policy"
    ws["A1"] = "Title: Gold Policy"
    for i, s in enumerate(SENTENCES, start=2):
        ws[f"A{i}"] = s
    for i, line in enumerate(NOISE_LINES, start=6):
        ws[f"A{i}"] = line
    for i, row in enumerate(TABLE_ROWS, start=10):
        ws[f"A{i}"], ws[f"B{i}"] = row
    p = out / "gold.xlsx"
    wb.save(p)
    files["xlsx"] = p

    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=11)
    pdf.multi_cell(w=180, h=6, text="Title: Gold Policy", new_x="LMARGIN", new_y="NEXT")
    for s in SENTENCES + NOISE_LINES:
        pdf.multi_cell(w=180, h=6, text=s, new_x="LMARGIN", new_y="NEXT")
    p = out / "gold.pdf"
    pdf.output(p)
    files["pdf"] = p

    return files


def noisy_proposals() -> ChunkExtraction:
    """Deterministic extractor stand-in: all gold relations plus plausible noise
    the gate must reject (metadata bait, unanchored object/subject/numbers)."""
    relations = [Relation(**g) for g in GOLD]
    relations += [
        Relation(subject="Article", predicate="references", object="DOI 10.1234/example",
                 evidence="DOI: 10.1234/example"),
        Relation(subject="Staff", predicate="entitled_to", object="99 weeks sabbatical",
                 evidence=SENTENCES[0]),
        Relation(subject="Contractors", predicate="entitled_to", object="25 days annual leave",
                 evidence=SENTENCES[0]),
        Relation(subject="Article 56", predicate="published_in", object="Example Research",
                 evidence="Journal: Example Research is the journal of the article."),
    ]
    return ChunkExtraction(
        entities=[Entity(name="Staff", type="Concept")], relations=relations
    )


def gold_meta() -> DocMeta:
    return DocMeta(title="Title: Gold Policy", doc_type="policy")


def gate_filter(proposals: ChunkExtraction, md: str, ontology) -> list:
    """Run proposals through the production gate + predicate normalization."""
    from . import evidence

    nch = evidence.norm(md)
    kept = []
    for r in proposals.relations:
        if evidence.passes_gate(r.subject, r.object, r.evidence, nch):
            r.predicate = ontology.normalize_predicate(r.predicate)
            kept.append(r)
    return kept
