"""Hardened evidence gate: no anchor, no fact — and the anchor must be strong.

A relation survives only when its evidence is a verbatim (dehyphenation-tolerant)
quote of the chunk, long enough to be a clause, and mentions both the subject
and the object. Weak anchors like 'Journal: Oncology Research' are rejected.
"""

import re

MIN_EVIDENCE_CHARS = 20
MIN_EVIDENCE_WORDS = 5
MIN_COVERAGE = 0.5

_HYPHEN_BREAK = re.compile(r"(\w)-\s+(\w)")
_WS = re.compile(r"\s+")
_TOKEN = re.compile(r"[a-z0-9]+")


def norm(text: str) -> str:
    """Whitespace/case normalization, PDF line-break dehyphenation, and
    typographic-apostrophe folding (docling/PDF exports vary)."""
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    text = _HYPHEN_BREAK.sub(r"\1\2", text)
    return _WS.sub(" ", text).strip().lower()


def tokens(text: str) -> set[str]:
    return set(_TOKEN.findall(text.lower()))


def coverage(claim: str, evidence_tokens: set[str]) -> float:
    claim_tokens = tokens(claim)
    if not claim_tokens:
        return 1.0
    return len(claim_tokens & evidence_tokens) / len(claim_tokens)


def locate(md: str, evidence: str) -> tuple[int | None, str | None]:
    """Best-effort source provenance: the char offset of the evidence quote in the
    document and the nearest preceding section heading. None when not found."""
    if not md or not evidence:
        return None, None
    idx = md.find(evidence)
    if idx < 0:
        m = re.search(re.escape(evidence).replace(r"\ ", r"\s+"), md)
        idx = m.start() if m else -1
    if idx < 0:
        return None, None
    section = None
    for m in re.finditer(r"^#{1,6}\s+(.+)$", md[:idx], re.M):
        section = m.group(1).strip()
    return idx, section


def passes_gate(subject: str, object_: str, evidence: str, chunk_norm: str) -> bool:
    # bare numbers (citation markers, percentages, float cells) are values, not
    # entities — a subject must contain at least one letter
    if not any(c.isalpha() for c in subject):
        return False
    ev_norm = norm(evidence)
    # A markdown table row is a complete structured claim even when short
    # ("| France | 2020 | 42 |"); coverage + numeric anchoring stay strict.
    is_row = ev_norm.startswith("|")
    min_chars = 12 if is_row else MIN_EVIDENCE_CHARS
    min_words = 3 if is_row else MIN_EVIDENCE_WORDS
    if len(evidence.strip()) < min_chars:
        return False
    if len(ev_norm.split()) < min_words:
        return False
    if ev_norm not in chunk_norm:
        return False
    ev_tokens = tokens(ev_norm)
    if coverage(subject, ev_tokens) < MIN_COVERAGE:
        return False
    if coverage(object_, ev_tokens) < MIN_COVERAGE:
        return False
    # every numeric token (IDs, doses, years) must be anchored in the evidence
    for claim in (subject, object_):
        nums = set(re.findall(r"\d+", claim.lower()))
        if not nums <= ev_tokens:
            return False
    return True
