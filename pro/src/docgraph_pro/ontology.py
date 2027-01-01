# SPDX-License-Identifier: AGPL-3.0-or-later
"""Ontology-constrained extraction: predicate/entity-type vocabulary in the
JSON schema (guided decoding enforces it), plus predicate normalization so
'entitled to' and 'entitled_to' link supersession chains consistently.
"""

import difflib
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, create_model

DEFAULT_PREDICATES = (
    "requires", "applies_to", "issued_by", "supersedes", "references",
    "entitled_to", "treats", "causes", "associated_with", "measured_in",
    "approved_by", "carried_into", "increases_to", "decreases_to", "part_of",
    "located_in", "authored_by", "published_in", "effective_from", "reports",
)
DEFAULT_ENTITY_TYPES = (
    "Person", "Organisation", "Policy", "Requirement", "Location", "Concept",
    "Disease", "Treatment", "Drug", "Gene", "Biomarker", "Procedure", "Outcome",
)

ALIASES = {
    "entitled to": "entitled_to",
    "has entitlement": "entitled_to",
    "entitlement": "entitled_to",
    "increases to": "increases_to",
    "increased to": "increases_to",
    "decreases to": "decreases_to",
    "applies to": "applies_to",
    "issued by": "issued_by",
    "approved by": "approved_by",
    "carried into": "carried_into",
    "may be carried into": "carried_into",
    "part of": "part_of",
    "located in": "located_in",
    "authored by": "authored_by",
    "published in": "published_in",
    "associated with": "associated_with",
    "measured in": "measured_in",
    "effective from": "effective_from",
    "is issued by": "issued_by",
    "is an author of": "authored_by",
    "is the journal of": "published_in",
}


# Predicate -> (subject_type, object_type): infer entity types from relation
# context so the graph is consistently typed even when extraction says "Concept".
PREDICATE_TYPES = {
    "requires": ("Concept", "Requirement"),
    "applies_to": ("Policy", "Concept"),
    "issued_by": ("Policy", "Organisation"),
    "supersedes": ("Policy", "Policy"),
    "references": ("Concept", "Concept"),
    "entitled_to": ("Person", "Requirement"),
    "treats": ("Treatment", "Disease"),
    "causes": ("Concept", "Outcome"),
    "associated_with": ("Concept", "Concept"),
    "measured_in": ("Concept", "Concept"),
    "approved_by": ("Concept", "Person"),
    "carried_into": ("Concept", "Concept"),
    "increases_to": ("Concept", "Concept"),
    "decreases_to": ("Concept", "Concept"),
    "part_of": ("Concept", "Concept"),
    "located_in": ("Concept", "Location"),
    "authored_by": ("Concept", "Person"),
    "published_in": ("Concept", "Organisation"),
    "effective_from": ("Policy", "Concept"),
    "reports": ("Concept", "Outcome"),
}


def predicate_type(predicate: str, role: str = "subject", ont: "Ontology | None" = None) -> str:
    pair = (ont.pred_types if ont is not None else PREDICATE_TYPES).get(predicate)
    if not pair:
        return "Concept"
    return pair[0] if role == "subject" else pair[1]


# Reasoning rules over the predicate vocabulary.
TRANSITIVE = frozenset({"part_of"})
SYMMETRIC = frozenset({"associated_with"})
INVERSE = {"part_of": "has_part"}


def _yaml_list(text: str, key: str) -> tuple[str, ...]:
    m = re.search(rf"{key}:\s*\[([^\]]*)\]", text)
    if not m:
        return ()
    return tuple(x.strip().strip("'\"") for x in m.group(1).split(",") if x.strip())


@dataclass(frozen=True)
class Ontology:
    predicates: tuple[str, ...] = DEFAULT_PREDICATES
    entity_types: tuple[str, ...] = DEFAULT_ENTITY_TYPES
    # vocabulary-merged extensions; excluded from eq/hash so chunk_schema's
    # lru_cache keeps working (dict fields are unhashable)
    aliases: dict = field(default_factory=lambda: dict(ALIASES), compare=False, hash=False)
    pred_types: dict = field(default_factory=lambda: dict(PREDICATE_TYPES), compare=False, hash=False)
    transitive: frozenset = field(default=TRANSITIVE, compare=False, hash=False)
    symmetric: frozenset = field(default=SYMMETRIC, compare=False, hash=False)
    inverse: dict = field(default_factory=lambda: dict(INVERSE), compare=False, hash=False)

    @classmethod
    def load(cls, path: str = ".docgraph/ontology.yaml") -> "Ontology":
        p = Path(path)
        if not p.exists():
            return cls()
        text = p.read_text(encoding="utf-8")
        preds = _yaml_list(text, "predicates")
        types = _yaml_list(text, "entity_types")
        return cls(
            predicates=tuple(dict.fromkeys(preds + DEFAULT_PREDICATES)),
            entity_types=tuple(dict.fromkeys(types + DEFAULT_ENTITY_TYPES)),
        )

    def normalize_predicate(self, raw: str, learned: dict | None = None) -> str:
        p = re.sub(r"\s+", "_", raw.strip().lower())
        if learned:
            if raw.strip().lower() in learned:
                return learned[raw.strip().lower()]
            if p in learned:
                return learned[p]
        if p in self.predicates:
            return p
        alias = self.aliases.get(raw.strip().lower()) or self.aliases.get(p)
        if alias and alias in self.predicates:
            return alias
        close = difflib.get_close_matches(p, self.predicates, n=1, cutoff=0.8)
        return close[0] if close else p

    @lru_cache(maxsize=8)
    def chunk_schema(self):
        pred_literal = Literal[self.predicates]  # type: ignore[valid-type]
        type_literal = Literal[self.entity_types]  # type: ignore[valid-type]
        pro_entity = create_model(
            "ProEntity", name=(str, ...), type=(type_literal, "Concept")
        )
        pro_relation = create_model(
            "ProRelation",
            subject=(str, ...),
            predicate=(pred_literal, ...),
            object=(str, ...),
            evidence=(str, ...),
        )
        return create_model(
            "ProChunkExtraction",
            entities=(list[pro_entity], Field(default_factory=list)),
            relations=(list[pro_relation], Field(default_factory=list)),
        )


SYSTEM_PROMPT = (
    "Extract entities and relations from this {doc_type} document. "
    "Every relation must carry a verbatim evidence quote: a complete clause copied "
    "from the text that mentions both the subject and the object. "
    "Do NOT extract bibliographic metadata (DOIs, article IDs, journal names, "
    "author lists, page numbers) as entities or relations — that is document metadata. "
    "Subjects and objects must be complete named entities or noun phrases — never "
    "pronouns (it, which, they), sentence fragments, or phrases truncated mid-clause; "
    "resolve a pronoun to the entity it refers to, or skip the relation. "
    "For bullet lists or slide content, quote the bullet verbatim as evidence and "
    "extract only claims fully asserted in it — skip questions, agenda items, and "
    "footer/handle/copyright lines. "
    "Use the provided predicate vocabulary. "
    'Example: "All permanent staff are entitled to 25 days of annual leave." -> '
    '{{"subject": "Staff", "predicate": "entitled_to", '
    '"object": "25 days of annual leave", '
    '"evidence": "All permanent staff are entitled to 25 days of annual leave."}}'
)
