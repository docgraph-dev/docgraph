# SPDX-License-Identifier: AGPL-3.0-or-later
"""Phase 2 self-learning: learned aliases, few-shot bank, fine-tuning export."""

import json

from docgraph_pro import db, learning
from docgraph_pro.ontology import Ontology
from docgraph_pro.pipeline import ingest_paths

from conftest import requires_pg

pytestmark = requires_pg

EV = "The committee reviewed the proposal and recorded attendance."


def _feedback(conn, raw, canonical, n):
    for _ in range(n):
        db.record_feedback(conn, "d1", None, "judge", "x", raw, "y", EV,
                           "corrected", corrected_predicate=canonical)


def test_learn_aliases_promotes_repeated_corrections(conn):
    _feedback(conn, "requires approval", "approved_by", 3)
    _feedback(conn, "rare_fix", "references", 1)  # below threshold
    promoted = learning.learn_aliases(conn, min_count=3)
    assert any(a["raw"] == "requires approval" and a["canonical"] == "approved_by" for a in promoted)
    amap = learning.learned_alias_map(conn)
    assert amap.get("requires approval") == "approved_by"
    assert "rare_fix" not in amap
    ont = Ontology.load()
    assert ont.normalize_predicate("requires approval", amap) == "approved_by"


def test_mine_examples_and_few_shot(conn):
    conn.execute("INSERT INTO pro_documents(id, sha256, title, doc_type) VALUES ('d1','s1','T','policy')")
    conn.execute(
        "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence, status, confidence) "
        "VALUES ('d1','Staff','entitled_to','25 days','ev','accepted',0.95),"
        "('d1','Staff','entitled_to','5 days','ev2','accepted',0.5)"
    )
    conn.commit()
    n = learning.mine_examples(conn, min_conf=0.8)
    assert n == 1  # only the high-confidence fact
    ex = learning.few_shot_examples(conn, "policy", k=3)
    assert ex and ex[0]["object"] == "25 days"
    prompt = learning.build_prompt("policy", ex)
    assert "Learned examples" in prompt and "25 days" in prompt


def test_few_shot_prefers_predicate_diversity(conn):
    conn.execute("INSERT INTO pro_documents(id, sha256, title, doc_type) VALUES ('d1','s1','T','policy')")
    conn.execute(
        "INSERT INTO pro_examples(doc_type, subject, predicate, object, evidence, confidence) VALUES "
        "('policy','Staff','entitled_to','25 days','ev1',0.95),"
        "('policy','Staff','entitled_to','26 days','ev2',0.94),"
        "('policy','Staff','entitled_to','27 days','ev3',0.93),"
        "('policy','Leave','approved_by','manager','ev4',0.85)"
    )
    conn.commit()
    ex = learning.few_shot_examples(conn, "policy", k=3)
    preds = [e["predicate"] for e in ex]
    assert len(ex) == 3
    assert "approved_by" in preds            # diverse despite lower confidence
    assert preds.count("entitled_to") <= 2   # not three copies of one predicate


def test_export_training(conn, tmp_path):
    conn.execute("INSERT INTO pro_documents(id, sha256, title, doc_type) VALUES ('d1','s1','T','policy')")
    conn.execute(
        "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence, status, confidence) "
        "VALUES ('d1','Staff','entitled_to','25 days','ev','accepted',0.95)"
    )
    conn.commit()
    out = tmp_path / "train.jsonl"
    n = learning.export_training(conn, str(out), min_conf=0.8)
    assert n == 1
    line = json.loads(out.read_text(encoding="utf-8").strip())
    assert line["messages"][1]["content"] == "ev"
    assert "entitled_to" in line["messages"][2]["content"]


def test_learn_summary(conn):
    _feedback(conn, "needs signoff", "approved_by", 4)
    summary = learning.learn(conn, min_count=3)
    assert summary["aliases_promoted"]
    assert "examples_mined" in summary


def test_pipeline_applies_learned_alias(conn, settings, tmp_path, embedder):
    from docgraph.models import ChunkExtraction, DocMeta, Entity, Relation

    conn.execute(
        "INSERT INTO pro_learned_aliases(raw, canonical, count) VALUES ('requires','approved_by',5)"
    )
    conn.commit()
    doc = tmp_path / "p.md"
    doc.write_text("Title: P\n" + EV + "\n", encoding="utf-8")

    def llm(text, schema, system):
        if schema is DocMeta:
            return DocMeta(title="P", doc_type="other")
        return ChunkExtraction(
            entities=[Entity(name="committee", type="Organisation")],
            relations=[Relation(subject="committee", predicate="requires",
                                object="proposal", evidence=EV)],
        )

    reports = ingest_paths([str(doc)], settings, embedder=embedder, llm=llm)
    row = conn.execute(
        "SELECT predicate FROM pro_facts WHERE doc_id=%s", (reports[0].doc_id,)
    ).fetchone()
    assert row[0] == "approved_by"  # learned alias applied during extraction
