# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fragment subjects/objects: pronouns and truncated clauses are not entities.

Uppercase acronyms (WHO, HER, AS) must survive the stopword guard.
"""

from docgraph_pro import evidence


def test_fragment_subjects_rejected():
    for s in ("which", "This", "and neither", "The", "These", "Several",
              "many of which", "For interpretation of the", "Diabetes is one of the",
              "confirming the", "Administration of AVP is safe and",
              "tumor-specific signal that"):
        assert evidence.is_fragment(s), s
        ev = f"The report noted that {s} was associated with the outcome in the cohort."
        assert not evidence.passes_gate(s, "outcome", ev, evidence.norm(ev)), s


def test_acronyms_and_real_entities_pass():
    for s in ("WHO", "HER", "AS", "NO", "IL-6", "Staff", "This document",
              "Timed out", "supravalvular AS", "valvular AS", "France", "23andMe"):
        assert not evidence.is_fragment(s), s
    row = "| WHO | III/IV |"
    assert evidence.passes_gate("WHO", "III/IV", row, evidence.norm(row))
    row = "| supravalvular AS | reoperation rates |"
    assert evidence.passes_gate("supravalvular AS", "reoperation rates", row,
                                evidence.norm(row))


def test_fragment_objects_rejected():
    assert evidence.is_fragment("can be interpreted as")
    ev = "The metric can be interpreted as a probability."
    assert not evidence.passes_gate("metric", "can be interpreted as", ev,
                                    evidence.norm(ev))


def test_values_are_not_fragments():
    for v in ("42", "0.52", "2020", "25 days of annual leave", "1:50",
              "50.05%", "7.9 months OS", "follow-up"):
        assert not evidence.is_fragment(v), v
