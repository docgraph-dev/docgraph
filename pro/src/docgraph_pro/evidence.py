# SPDX-License-Identifier: AGPL-3.0-or-later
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
_WORD = re.compile(r"[A-Za-z0-9]+")

# English function words: a subject/object made only of these is a pronoun or
# sentence fragment, not an entity. Uppercase acronyms (WHO, HER, AS) are exempt.
_STOPWORDS = frozenset("""
i me my we us our you your he him his she her it its they them their this that
these those who whom whose which what there here a an the some any each every
either neither all both few many several such of in on at to for with by from as
into onto upon about above below under over between among through during before
after since until against without within along across behind beyond near off out
up down and or but nor so yet because although though if when while whereas unless
whether is are was were be been being am has have had having do does did doing
will would shall should can could may might must not no than then also very just
only own same too
""".split())
_DANGLING = frozenset("""
the a an of in on at to for with by from as and or but nor into onto upon about
above below under over between among through during before after since until
against without within along across behind beyond than that which who whom whose
what where when while because although though if unless whether is are was were
be been being has have had will would shall should can could may might must do
does did
""".split())


def _acronym(tok: str) -> bool:
    return len(tok) >= 2 and tok.isupper()


def is_fragment(text: str) -> bool:
    """True for pronoun/stopword-only phrases and truncated clauses ending in a
    dangling function word ('For interpretation of the', 'which', 'and neither').
    Uppercase acronyms are entities, not function words (WHO, HER, 'valvular AS').
    Bare values without letters are handled by the caller, not here."""
    toks = _WORD.findall(text)
    if not toks:
        return True
    lower = [t.lower() for t in toks]
    if all(t in _STOPWORDS for t in lower) and not any(_acronym(t) for t in toks):
        return True
    return lower[-1] in _DANGLING and not _acronym(toks[-1])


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
    if is_fragment(subject) or is_fragment(object_):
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
