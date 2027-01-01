# SPDX-License-Identifier: AGPL-3.0-or-later
"""Cascading extraction: deterministic -> ML (GLiNER) -> small LLM -> big LLM.

Cheap tiers run first and handle most documents. A transparent quality score
(yield + evidence-gate rate + predicate diversity + confidence) decides whether a
tier's output is good enough; otherwise the document escalates. The small->big
LLM step is additionally gated by an entailment judge: the bigger model is used
only when the sampled verified-rate is below threshold ("only when accuracy
justifies"). The winning tier is recorded per document for the dashboard.

The pipeline keeps global chunk parallelism: cheap tiers decide per-doc up front,
LLM-needing docs flow through the shared chunk pool, and the big-model gate runs
afterwards on the small-LLM output.
"""

import re
from dataclasses import dataclass, field

from docgraph.models import ChunkExtraction, Entity, Relation

from . import chunking, evidence, tiered
from .ontology import Ontology

# relation cue phrases -> ontology predicate (ML tier forms relations from
# GLiNER entities co-occurring with a cue in the same sentence)
CUES = {
    "entitled to": "entitled_to",
    "approved by": "approved_by",
    "must be approved by": "approved_by",
    "carried into": "carried_into",
    "carried over to": "carried_into",
    "supersedes": "supersedes",
    "issued by": "issued_by",
    "references": "references",
    "treats": "treats",
    "is used to treat": "treats",
    "causes": "causes",
    "leads to": "causes",
    "associated with": "associated_with",
    "measured in": "measured_in",
}

_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+")

_LABELS = {
    "Person": "person", "Organisation": "organization", "Policy": "policy",
    "Requirement": "requirement", "Location": "location", "Concept": "concept",
    "Disease": "disease", "Treatment": "treatment", "Drug": "drug",
    "Gene": "gene", "Biomarker": "biomarker", "Procedure": "procedure",
    "Outcome": "outcome",
}


@dataclass
class TierOutput:
    tier: str
    extraction: ChunkExtraction
    proposed: int
    score: float
    accepted: bool


@dataclass
class CascadeResult:
    extraction: ChunkExtraction
    proposed: int
    tier: str
    score: float
    tiers_tried: list = field(default_factory=list)
    verified_rate: float | None = None
    escalated_big: bool = False


def score_extraction(extraction: ChunkExtraction, proposed: int, md: str,
                     confs: list[float] | None = None) -> float:
    """Unified quality score in [0,1]: yield + gate rate + diversity + confidence."""
    nch = evidence.norm(md)
    kept = [r for r in extraction.relations
            if evidence.passes_gate(r.subject, r.object, r.evidence, nch)]
    n = len(kept)
    gate_rate = n / proposed if proposed else 0.0
    yield_score = min(1.0, n / 3.0)
    diversity = min(1.0, len({r.predicate for r in kept}) / 3.0)
    conf = sum(confs) / len(confs) if confs else (0.9 if n else 0.0)
    return round(0.35 * yield_score + 0.3 * gate_rate + 0.15 * diversity + 0.2 * conf, 4)


_gliner_model = None


def _get_gliner(model_name: str):
    global _gliner_model
    if _gliner_model is None:
        from gliner import GLiNER
        _gliner_model = GLiNER.from_pretrained(model_name)
    return _gliner_model


def gliner_available() -> bool:
    import importlib.util
    return importlib.util.find_spec("gliner") is not None


def gliner_extract(md: str, ontology: Ontology, model_name: str) -> tuple[ChunkExtraction, int]:
    """GLiNER zero-shot entities + cue-based relations, verbatim sentence evidence."""
    model = _get_gliner(model_name)
    labels = [_LABELS.get(t, t.lower()) for t in ontology.entity_types]
    entities: dict[str, Entity] = {}
    relations: list[Relation] = []
    proposed = 0
    type_by_label = {v: k for k, v in _LABELS.items()}
    for ch in chunking.chunks(md):
        preds = model.predict_entities(ch, labels, threshold=0.4)
        spans = [(p["text"].strip(), type_by_label.get(p["label"], "Concept"))
                 for p in preds if len(p["text"].strip()) >= 3]
        for name, typ in spans:
            entities.setdefault(name, Entity(name=name, type=typ))
        for sent in _SENT_SPLIT.split(ch):
            sent = sent.strip()
            if len(sent) < 15:
                continue
            present = [name for name, _ in spans if name.lower() in sent.lower()]
            if len(present) < 2:
                continue
            low = sent.lower()
            for cue, pred in CUES.items():
                if cue in low:
                    proposed += 1
                    subj, obj = present[0], present[1]
                    if subj == obj:
                        continue
                    ev = sent if sent.endswith((".", "!", "?")) else sent + "."
                    relations.append(Relation(subject=subj, predicate=pred, object=obj, evidence=ev))
                    break
    return ChunkExtraction(entities=list(entities.values()), relations=relations), proposed


def cheap_tiers(md: str, doc_type: str, settings, ontology: Ontology,
                skip_ml: bool = False) -> TierOutput | None:
    """Run regex then GLiNER; return the first accepted tier, else None.

    skip_ml bypasses the costly GLiNER step (learned routing: it rarely wins for
    this doc_type); regex still runs because it is cheap."""
    t1 = tiered.extract_tier1(md, settings.tier_threshold)
    if t1.accepted:
        return TierOutput("regex", t1.extraction, t1.proposed, t1.score, True)
    if settings.cascade_ml and not skip_ml and gliner_available():
        try:
            x, proposed = gliner_extract(md, ontology, settings.gliner_model)
            score = score_extraction(x, proposed, md)
            if score >= settings.cascade_threshold and x.relations:
                return TierOutput("gliner", x, proposed, score, True)
        except Exception:
            pass  # ML tier failure escalates to LLM, never breaks ingestion
    return None


def judge_gate(extraction: ChunkExtraction, llm, ontology: Ontology,
               sample: int, threshold: float) -> tuple[float | None, bool]:
    """Sample facts through the entailment judge; escalate if verified-rate low."""
    from .refine import _judge

    rels = extraction.relations[:sample]
    if not rels:
        return None, False
    items = [{"idx": i, "subject": r.subject, "predicate": r.predicate,
              "object": r.object, "evidence": r.evidence} for i, r in enumerate(rels)]
    try:
        verdicts = _judge(llm, ontology, items)
    except Exception:
        return None, False
    judged = len(verdicts)
    if not judged:
        return None, False
    entailed = sum(1 for v in verdicts.values() if v["entailed"])
    rate = entailed / judged
    return rate, rate < threshold