# SPDX-License-Identifier: AGPL-3.0-or-later
"""Numeric quality: bare values are data, not graph entities.

Table-tier guards (placeholder cells, numeric row labels), the bare-number
subject gate, spreadsheet float-artifact normalization, and the graph rule
that keeps values out of the node set.
"""

from docgraph_pro import evidence, tiered
from docgraph_pro.pipeline import _round_float_tails

from conftest import requires_pg


def test_table_skips_placeholders_and_numeric_labels():
    md = (
        "| station | ts_oc | q_m3s |\n| --- | --- | --- |\n"
        "| 81.31 | 26.2 | 386.87 |\n"          # numeric row label: no entity
        "| France | - | 42 |\n"                # dash placeholder skipped
        "| Germany | NA | (4) |\n"             # NA + footnote marker skipped
        "| Spain | 26.2 | 33 |\n"
    )
    x, proposed = tiered.table_extract(md)
    assert proposed == 3  # France 42, Spain 26.2, Spain 33
    assert {r.subject for r in x.relations} == {"France", "Spain"}
    assert all(r.object not in {"-", "NA", "(4)"} for r in x.relations)


def test_gate_rejects_bare_number_subjects():
    row = "| 56 | reports | finding |"
    nch = evidence.norm(row)
    for subj in ("56", "22%", "0.01", "-", "1990"):
        assert not evidence.passes_gate(subj, "finding", row, nch), subj
    # letter-bearing subjects still pass, including ones with digits
    assert evidence.passes_gate("IL-6", "2.41", "| IL-6 | 2.41 |",
                                evidence.norm("| IL-6 | 2.41 |"))
    assert evidence.passes_gate("France", "42", "| France | 42 |",
                                evidence.norm("| France | 42 |"))


def test_round_float_tails():
    md = "| a | 0.010000000000000009 | 26.299999 | -0.020000000000000018 | 1990 | 50.05% |"
    out = _round_float_tails(md)
    assert "0.010000000000000009" not in out and "0.01" in out
    assert "26.3" in out and "-0.02" in out
    assert "1990" in out and "50.05%" in out  # integers/short decimals untouched


@requires_pg
def test_graph_bare_values_are_not_nodes(conn):
    from docgraph_pro import analytics

    conn.execute(
        "INSERT INTO pro_documents(id, sha256, path, title, doc_type) "
        "VALUES ('doc:numtest','sha-numtest','x','numeric test','article')"
    )
    rows = [
        ("France", "year", "2020"),                    # value object -> literal
        ("81.31", "ts_oc", "26.2"),                    # value-to-value -> absent
        ("22%", "proportion_of", "HIV/AIDS"),          # value subject -> attribute
        ("56", "reports", "cohort study"),             # citation subject -> attribute
        ("HIV/AIDS", "associated_with", "diabetes"),   # real edge
    ]
    for s, p, o in rows:
        conn.execute(
            "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence, status) "
            "VALUES ('doc:numtest',%s,%s,%s,'| ev |','candidate')", (s, p, o)
        )
    conn.commit()
    g = analytics.build_graph(conn)
    assert set(g.nodes()) == {"France", "HIV/AIDS", "diabetes", "cohort study"}
    assert g.nodes["France"]["literals"][0]["object"] == "2020"
    assert any(lit["object"] == "22%" for lit in g.nodes["HIV/AIDS"]["literals"])
    assert any(lit["object"] == "56" for lit in g.nodes["cohort study"]["literals"])
    assert g.has_edge("HIV/AIDS", "diabetes")
    assert not g.has_edge("81.31", "26.2")
