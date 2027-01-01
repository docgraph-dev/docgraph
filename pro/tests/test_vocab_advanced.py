# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stage C — advanced linking: embedding disambiguation with abstention,
reference-context injection, ontology-grounded judge, link auditing.

Integration tests use the isolated test store (DOCGRAPH_PRO_TEST_DSN ->
docgraph_test, never the live fleet database).
"""

import pytest

from docgraph_pro import reference, vocab
from docgraph_pro.ontology import Ontology
from docgraph_pro.pipeline import ingest_paths

from conftest import requires_pg

pytestmark = requires_pg

ASPIRIN = ("term,aliases,type,definition\n"
           "Aspirin,ASA,Drug,Acetylsalicylic acid analgesic\n"
           "Aspirin Low Dose,low dose aspirin,Drug,75-100mg aspirin regimen\n")


@pytest.fixture
def vocab_file(tmp_path):
    def make(content, name="v.csv"):
        p = tmp_path / name
        p.write_text(content, encoding="utf-8")
        return p
    return make


class ScriptedEmbedder:
    """Deterministic vectors per exact text — controls cosine outcomes.
    Distinct model names keep the embedding cache from mixing scenarios."""

    def __init__(self, mapping, model):
        self.mapping = mapping
        self.model = model
        self.dim = 4

    def embed(self, texts):
        return [self.mapping.get(t, [0.0, 0.0, 0.0, 1.0]) for t in texts]


def test_embedding_disambiguation_links_and_abstains(conn, vocab_file):
    r = vocab.load_vocabulary(conn, vocab_file(ASPIRIN), name="med")
    vid = r["id"]
    # 'Aspirine' is a typo: trigram candidates exist but none clears 0.85
    mention = "Aspirine. The patient takes Aspirine daily."
    cand_texts = ["Aspirin. Acetylsalicylic acid analgesic",
                  "Aspirin Low Dose. 75-100mg aspirin regimen"]
    # confident: mention vector identical to the correct candidate
    hi = ScriptedEmbedder({mention: [1, 0, 0, 0], cand_texts[0]: [1, 0, 0, 0],
                           cand_texts[1]: [0, 1, 0, 0]}, model="scripted-hi")
    canonical, ty, matched, via = vocab.link_term(
        conn, vid, "Aspirine", context="The patient takes Aspirine daily.", embedder=hi)
    assert matched and canonical == "Aspirin" and via == "embedding"
    # middling similarity (cosine ~0.71) -> abstain rather than mislink
    mid = ScriptedEmbedder({mention: [0.7, 0.7, 0, 0], cand_texts[0]: [1, 0, 0, 0],
                            cand_texts[1]: [0, 1, 0, 0]}, model="scripted-mid")
    canonical, ty, matched, via = vocab.link_term(
        conn, vid, "Aspirine", context="The patient takes Aspirine daily.", embedder=mid)
    assert not matched and via == "abstain"
    # no embedder -> trigram-only fallback, no crash
    canonical, ty, matched, via = vocab.link_term(conn, vid, "Aspirine")
    assert via in ("fuzzy", "none")


def test_reference_context_injection(conn, vocab_file, tmp_path):
    vocab.load_vocabulary(conn, vocab_file(ASPIRIN), name="med")
    g = tmp_path / "ref.csv"
    g.write_text("subject,predicate,object\nAspirin,treats,Headache\n", encoding="utf-8")
    reference.load_reference_graph(conn, g, name="medkg")
    ctx = vocab.reference_context(conn, "The patient takes Aspirin for pain.")
    assert ctx is not None
    assert "Aspirin (Drug)" in ctx and "Acetylsalicylic acid" in ctx
    assert "Aspirin —treats→ Headache" in ctx
    assert vocab.reference_context(conn, "Nothing relevant here.") is None


def test_judge_sees_ontology(conn):
    from docgraph_pro.refine import _judge

    seen = {}

    def fake_llm(text, schema, system):
        seen["system"] = system
        return schema(verdicts=[])

    ont = Ontology.load()
    _judge(fake_llm, ont, [{"idx": 0, "subject": "A", "predicate": "treats",
                            "object": "B", "evidence": "e"}])
    assert "Predicate vocabulary (domain → range)" in seen["system"]
    assert "treats: Treatment → Disease" in seen["system"]


def test_link_audit_recorded(conn, settings, embedder, fake_llm, vocab_file, tmp_path):
    vocab.load_vocabulary(conn, vocab_file(
        "term,aliases,type\nEmployees,staff|workers,Person\n"), name="hr")
    doc = tmp_path / "policy.md"
    doc.write_text(
        "Title: Leave Policy\nEffective from: 2025-04-01\n"
        "All permanent staff are entitled to 25 days of annual leave per leave year.\n",
        encoding="utf-8",
    )
    r = ingest_paths([str(doc)], settings, embedder=embedder, vocab_name="hr")
    rows = conn.execute(
        "SELECT l.term, l.via FROM pro_vocab_links l JOIN pro_facts f ON f.id = l.fact_id "
        "WHERE f.doc_id = %s", (r[0].doc_id,),
    ).fetchall()
    assert rows == [("Employees", "exact")]
