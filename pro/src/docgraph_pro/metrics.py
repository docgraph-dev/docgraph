# SPDX-License-Identifier: AGPL-3.0-or-later
"""Extraction accuracy metrics: precision / recall / F1 over relation triples.

Matching is on the normalized (subject, predicate, object) triple — predicate
normalization uses the ontology so phrasing variants ('entitled to' vs
'entitled_to') count as the same claim. Multiset semantics: duplicate proposals
beyond the gold count are false positives.
"""

from collections import Counter
from dataclasses import dataclass, field

from .ontology import Ontology
from .resolve import norm_name


def triple_key(subject: str, predicate: str, object_: str, ontology: Ontology) -> tuple:
    return (
        norm_name(subject),
        ontology.normalize_predicate(predicate),
        norm_name(object_),
    )


RELAXED_CONTAINMENT = 0.6


def _containment(a: str, b: str) -> float:
    """Overlap coefficient: |A∩B| / min(|A|,|B|). Tolerates elaboration
    ('25 days annual leave' ⊂ '25 days of annual leave per leave year')."""
    ta, tb = set(norm_name(a).split()), set(norm_name(b).split())
    if not ta and not tb:
        return 1.0
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / min(len(ta), len(tb))


@dataclass
class AccuracyReport:
    tp: int = 0
    fp: int = 0
    fn: int = 0
    matched: list = field(default_factory=list)
    false_positives: list = field(default_factory=list)
    missed: list = field(default_factory=list)
    relaxed_tp: int = 0
    relaxed_fp: int = 0
    relaxed_fn: int = 0

    @property
    def precision(self) -> float:
        return self.tp / (self.tp + self.fp) if (self.tp + self.fp) else 0.0

    @property
    def recall(self) -> float:
        return self.tp / (self.tp + self.fn) if (self.tp + self.fn) else 0.0

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return 2 * p * r / (p + r) if (p + r) else 0.0

    @property
    def relaxed_precision(self) -> float:
        t = self.relaxed_tp + self.relaxed_fp
        return self.relaxed_tp / t if t else 0.0

    @property
    def relaxed_recall(self) -> float:
        t = self.relaxed_tp + self.relaxed_fn
        return self.relaxed_tp / t if t else 0.0

    @property
    def relaxed_f1(self) -> float:
        p, r = self.relaxed_precision, self.relaxed_recall
        return 2 * p * r / (p + r) if (p + r) else 0.0

    def as_dict(self) -> dict:
        return {
            "tp": self.tp, "fp": self.fp, "fn": self.fn,
            "precision": round(self.precision, 4),
            "recall": round(self.recall, 4),
            "f1": round(self.f1, 4),
            "relaxed": {
                "tp": self.relaxed_tp, "fp": self.relaxed_fp, "fn": self.relaxed_fn,
                "precision": round(self.relaxed_precision, 4),
                "recall": round(self.relaxed_recall, 4),
                "f1": round(self.relaxed_f1, 4),
            },
            "matched": self.matched,
            "false_positives": self.false_positives,
            "missed": self.missed,
        }


def evaluate(extracted, gold, ontology: Ontology | None = None) -> AccuracyReport:
    """extracted: iterable of objects with .subject/.predicate/.object.
    gold: iterable of dicts with subject/predicate/object keys."""
    ont = ontology or Ontology()
    ext = Counter(
        triple_key(r.subject, r.predicate, r.object, ont) for r in extracted
    )
    gld = Counter(
        triple_key(g["subject"], g["predicate"], g["object"], ont) for g in gold
    )
    rep = AccuracyReport()
    for key, n in ext.items():
        hit = min(n, gld.get(key, 0))
        rep.tp += hit
        rep.fp += n - hit
        if hit:
            rep.matched.append(list(key))
        if n - hit:
            rep.false_positives.append(list(key))
    for key, n in gld.items():
        miss = n - min(n, ext.get(key, 0))
        rep.fn += miss
        if miss:
            rep.missed.append(list(key))

    # relaxed tier: same normalized predicate + token containment >= threshold
    # on both subject and object; greedy one-to-one matching (best pairs first)
    ext_list = [
        triple_key(r.subject, r.predicate, r.object, ont) for r in extracted
    ]
    gld_list = [
        triple_key(g["subject"], g["predicate"], g["object"], ont) for g in gold
    ]
    candidates = []
    for i, e in enumerate(ext_list):
        for j, g in enumerate(gld_list):
            if e[1] != g[1]:
                continue
            score = min(_containment(e[0], g[0]), _containment(e[2], g[2]))
            if score >= RELAXED_CONTAINMENT:
                candidates.append((score, i, j))
    used_e, used_g = set(), set()
    for score, i, j in sorted(candidates, reverse=True):
        if i in used_e or j in used_g:
            continue
        used_e.add(i)
        used_g.add(j)
    rep.relaxed_tp = len(used_e)
    rep.relaxed_fp = len(ext_list) - rep.relaxed_tp
    rep.relaxed_fn = len(gld_list) - rep.relaxed_tp
    return rep


def combine(reports: list[AccuracyReport]) -> AccuracyReport:
    """Micro-average over per-document/per-format reports."""
    total = AccuracyReport()
    for r in reports:
        total.tp += r.tp
        total.fp += r.fp
        total.fn += r.fn
        total.relaxed_tp += r.relaxed_tp
        total.relaxed_fp += r.relaxed_fp
        total.relaxed_fn += r.relaxed_fn
        total.matched.extend(r.matched)
        total.false_positives.extend(r.false_positives)
        total.missed.extend(r.missed)
    return total
