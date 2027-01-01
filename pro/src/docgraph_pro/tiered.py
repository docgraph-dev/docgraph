# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tiered extraction: cheap deterministic patterns first, LLM only if needed.

Tier 1 is a regex pattern library over sentences. Every candidate carries its
full sentence as verbatim evidence, so the evidence gate passes by construction.
A deterministic quality score (yield, gate rate, predicate diversity) decides
whether tier 1 is good enough to embed directly; otherwise the document escalates
to LLM extraction. The decision and score are recorded per document so the
dashboard can show which documents were re-processed and why.

An ML NER tier can be inserted between regex and LLM later (same interface).
"""

import re
from dataclasses import dataclass

from docgraph.models import ChunkExtraction, Entity, Relation

from . import evidence
from .ontology import predicate_type

# (predicate, compiled pattern). Subject/object captured; evidence = full sentence.
PATTERNS = [
    ("entitled_to", re.compile(
        r"(?P<subj>[\w\s'-]{3,60}?)\s+(?:are|is|shall be|will be)\s+entitled to\s+(?P<obj>\d[^.]{3,90})", re.I)),
    ("approved_by", re.compile(
        r"(?P<subj>[\w\s'-]{3,60}?)\s+must be approved by\s+(?P<obj>[^.]{3,90})", re.I)),
    ("carried_into", re.compile(
        r"(?P<subj>[\w\s'-]{3,80}?)\s+may be carried (?:into|over to)\s+(?P<obj>[^.]{3,90})", re.I)),
    ("supersedes", re.compile(
        r"(?P<subj>[\w\s'-]{3,80}?)\s+supersedes\s+(?P<obj>[^.]{3,90})", re.I)),
    ("issued_by", re.compile(
        r"issued by[:\s]+(?P<obj>[^\n·]{3,60})", re.I)),
    ("references", re.compile(
        r"(?P<subj>[\w\s'-]{3,60}?)\s+references\s+(?P<obj>[^.]{3,90})", re.I)),
    ("treats", re.compile(
        r"(?P<subj>[\w\s'-]{3,60}?)\s+(?:treats|is used to treat|effective against)\s+(?P<obj>[^.]{3,90})", re.I)),
    ("causes", re.compile(
        r"(?P<subj>[\w\s'-]{3,60}?)\s+(?:causes|leads to|results in)\s+(?P<obj>[^.]{3,90})", re.I)),
    ("associated_with", re.compile(
        r"(?P<subj>[\w\s'-]{3,60}?)\s+(?:is|are)\s+associated with\s+(?P<obj>[^.]{3,90})", re.I)),
    ("measured_in", re.compile(
        r"(?P<subj>[\w\s'-]{3,60}?)\s+(?:is|are)\s+measured in\s+(?P<obj>[^.]{3,90})", re.I)),
    ("effective_from", re.compile(
        r"effective (?:from|date)[:\s]+(?P<obj>[^\n·]{3,40})", re.I)),
    ("requires", re.compile(
        r"(?P<subj>[\w\s'-]{3,60}?)\s+requires\s+(?P<obj>[^.]{3,90})", re.I)),
    ("applies_to", re.compile(
        r"(?P<subj>[\w\s'-]{3,60}?)\s+applies to\s+(?P<obj>[^.]{3,90})", re.I)),
    ("part_of", re.compile(
        r"(?P<subj>[\w\s'-]{3,60}?)\s+(?:is|are)\s+(?:a\s+)?part of\s+(?P<obj>[^.]{3,90})", re.I)),
    ("located_in", re.compile(
        r"(?P<subj>[\w\s'-]{3,60}?)\s+(?:is|are)\s+located in\s+(?P<obj>[^.]{3,90})", re.I)),
    ("increases_to", re.compile(
        r"(?P<subj>[\w\s'-]{3,60}?)\s+increases to\s+(?P<obj>\d[^.]{3,90})", re.I)),
    ("decreases_to", re.compile(
        r"(?P<subj>[\w\s'-]{3,60}?)\s+decreases to\s+(?P<obj>\d[^.]{3,90})", re.I)),
    ("reports", re.compile(
        r"(?P<subj>[\w\s'-]{3,60}?)\s+reports\s+(?P<obj>[^.]{3,90})", re.I)),
]

_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+")
_TABLE_ROW = re.compile(r"^\s*\|.+\|\s*$")
_TABLE_SEP = re.compile(r"^[\s|:-]+$")
# placeholder cells: dashes, NA/null variants, bare footnote markers like "(4)"
_PLACEHOLDER = re.compile(r"^(-{1,3}|–|—|na|n/a|nan|null|none|\(\d+\))$", re.I)


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def table_extract(md: str, max_relations: int = 2000) -> tuple[ChunkExtraction, int]:
    """Deterministic row->relations from markdown tables: subject = row label
    (first cell), predicate = column header, object = cell value; evidence is
    the verbatim row, so the gate passes by construction. Header/separator rows
    and empty cells are skipped."""
    relations: list[Relation] = []
    entities: dict[str, Entity] = {}
    proposed = 0
    headers: list[str] | None = None
    for ln in md.split("\n"):
        if not _TABLE_ROW.match(ln):
            headers = None
            continue
        cells = _cells(ln)
        if all(not c or _TABLE_SEP.match(c) for c in cells):
            continue
        if headers is None:
            headers = cells
            continue
        if len(cells) < 2 or not cells[0]:
            continue
        subj = cells[0][:120]
        # a bare-number row label is a measurement, not an entity (label-less
        # numeric tables like weather logs) — the row has no graph participant
        if not any(c.isalpha() for c in subj):
            continue
        for h, val in zip(headers[1:], cells[1:]):
            if not h or not val or len(val) > 200 or _PLACEHOLDER.match(val):
                continue
            pred = re.sub(r"[^a-z0-9_]", "", re.sub(r"\s+", "_", h.strip().lower()))[:60]
            if not pred:
                continue
            if proposed >= max_relations:
                return ChunkExtraction(entities=list(entities.values()),
                                       relations=relations), proposed
            proposed += 1
            relations.append(Relation(subject=subj, predicate=pred,
                                      object=val, evidence=ln.strip()))
            entities.setdefault(subj, Entity(name=subj, type=predicate_type(pred, "subject")))
    return ChunkExtraction(entities=list(entities.values()), relations=relations), proposed


@dataclass
class TierResult:
    extraction: ChunkExtraction
    proposed: int
    score: float
    accepted: bool
    reason: str


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip(" ,;:")


def regex_extract(md: str) -> tuple[ChunkExtraction, int]:
    """Deterministic relation candidates with verbatim sentence evidence."""
    relations: list[Relation] = []
    entities: dict[str, Entity] = {}
    proposed = 0
    for sent in _SENT_SPLIT.split(md):
        sent = sent.strip()
        if len(sent) < 15:
            continue
        for pred, pat in PATTERNS:
            m = pat.search(sent)
            if not m:
                continue
            proposed += 1
            obj = _clean(m.group("obj"))
            subj = _clean(m.group("subj")) if "subj" in m.groupdict() and m.group("subj") else "This document"
            if len(subj) < 3 or len(obj) < 3:
                continue
            ev = sent if sent.endswith((".", "!", "?")) else sent + "."
            relations.append(Relation(subject=subj, predicate=pred, object=obj, evidence=ev))
            entities.setdefault(subj, Entity(name=subj, type=predicate_type(pred, "subject")))
    tx, tp = table_extract(md)
    relations.extend(tx.relations)
    for e in tx.entities:
        entities.setdefault(e.name, e)
    proposed += tp
    return ChunkExtraction(entities=list(entities.values()), relations=relations), proposed


def assess(extraction: ChunkExtraction, proposed: int, md: str,
           threshold: float = 0.7) -> TierResult:
    """Deterministic quality score: yield + gate rate + predicate diversity."""
    nch = evidence.norm(md)
    kept = [r for r in extraction.relations
            if evidence.passes_gate(r.subject, r.object, r.evidence, nch)]
    gate_rate = len(kept) / proposed if proposed else 0.0
    n = len(kept)
    yield_score = min(1.0, n / 3.0)
    diversity = min(1.0, len({r.predicate for r in kept}) / 3.0)
    score = round(0.5 * yield_score + 0.3 * gate_rate + 0.2 * diversity, 4)
    accepted = n >= 1 and score >= threshold
    if accepted:
        reason = f"tier1 score {score:.2f} >= {threshold:.2f} ({n} relations)"
    elif n == 0:
        reason = "no deterministic relations found"
    else:
        reason = f"tier1 score {score:.2f} < {threshold:.2f} ({n} relations)"
    return TierResult(
        extraction=ChunkExtraction(entities=extraction.entities, relations=kept),
        proposed=proposed, score=score, accepted=accepted, reason=reason,
    )


def extract_tier1(md: str, threshold: float = 0.7) -> TierResult:
    extraction, proposed = regex_extract(md)
    return assess(extraction, proposed, md, threshold)