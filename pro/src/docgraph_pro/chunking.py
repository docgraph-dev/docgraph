# SPDX-License-Identifier: AGPL-3.0-or-later
"""Structure-aware chunking: headings, paragraphs and whole tables.

Fixed-size character splits cut relations' evidence in half (the gate then
drops the fact). This chunker keeps markdown tables atomic, starts sections at
headings, never strands a heading at a chunk's end, splits over-long paragraphs
at sentence boundaries, and carries a sentence-snapped overlap between chunks.
"""

import re

_HEADING = re.compile(r"^#{1,6}\s")
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_SENT_END = re.compile(r"[.!?][\"')\]]?(?:\s|$)")


def _blocks(md: str) -> list[tuple[str, str]]:
    """(text, kind) blocks: heading | table | para."""
    out: list[tuple[str, str]] = []
    para: list[str] = []
    table: list[str] = []

    def flush_para():
        nonlocal para
        text = "\n".join(para).strip()
        if text:
            for part in re.split(r"\n\s*\n", text):
                if part.strip():
                    out.append((part.strip(), "para"))
        para = []

    def flush_table():
        nonlocal table
        if table:
            out.append(("\n".join(table).strip(), "table"))
            table = []

    for ln in md.split("\n"):
        if _TABLE_ROW.match(ln):
            flush_para()
            table.append(ln)
            continue
        flush_table()
        if _HEADING.match(ln):
            flush_para()
            out.append((ln.strip(), "heading"))
            continue
        para.append(ln)
    flush_table()
    flush_para()
    return out


def _split_long(text: str, size: int) -> list[str]:
    """Split an over-long block at sentence boundaries near the size limit."""
    pieces = []
    rest = text
    while len(rest) > size:
        window = rest[: size + 500]
        cuts = [m.end() for m in _SENT_END.finditer(window) if m.end() >= size - 500]
        cut = cuts[0] if cuts else size
        pieces.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    if rest:
        pieces.append(rest)
    return pieces


def _overlap_tail(chunk: str, overlap: int) -> str:
    if overlap <= 0 or len(chunk) <= overlap:
        return ""
    tail = chunk[-overlap:]
    m = _SENT_END.search(tail)
    if m:
        tail = tail[m.end():]
    return tail.strip()


def chunks(md: str, size: int = 12000, overlap: int = 200) -> list[str]:
    out: list[str] = []
    cur = ""

    def flush():
        nonlocal cur
        text = cur.strip()
        if not text:
            cur = ""
            return
        lines = text.split("\n")
        if _HEADING.match(lines[-1]):
            heading = lines[-1]
            body = "\n".join(lines[:-1]).strip()
            if body:
                out.append(body)
            else:
                out.append(heading)
                cur = ""
                return
            cur = heading
            return
        out.append(text)
        cur = _overlap_tail(text, overlap)

    for text, kind in _blocks(md):
        if kind == "heading":
            if cur.strip():
                flush()
            cur = text  # sections start fresh; no overlap bleed across headings
            continue
        if kind == "table" and len(text) > size:
            flush()
            rows = text.split("\n")
            header = rows[:2] if len(rows) > 2 and set(rows[1]) <= set("|-: ") else rows[:1]
            body = rows[len(header):]
            piece = "\n".join(header)
            for row in body:
                if len(piece) + len(row) + 1 > size and len(piece) > len("\n".join(header)):
                    out.append(piece)
                    piece = "\n".join(header) + "\n" + row
                else:
                    piece += "\n" + row
            if piece.strip():
                out.append(piece)
            continue
        if len(text) > size:
            combined = f"{cur}\n{text}" if cur.strip() else text
            cur = ""
            pieces = _split_long(combined, size)
            out.extend(pieces[:-1])
            cur = pieces[-1]
            continue
        if cur and len(cur) + len(text) + 1 > size:
            flush()
        cur = f"{cur}\n{text}" if cur else text
    flush()
    return [c for c in out if c.strip()]
