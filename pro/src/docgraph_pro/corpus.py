# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fetch real open-access medical research papers from Europe PMC into markdown.

Reproducible benchmark corpus: JATS full-text XML -> markdown, mixed
high-complexity fields. Stdlib only; polite rate limiting.

    docgraph pro corpus --count 300 --out benchmarks/corpus/medical
"""

import argparse
import json
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

REST = "https://www.ebi.ac.uk/europepmc/webservices/rest"
FIELDS = {
    "oncogenomics": '(CRISPR OR "gene editing") AND (cancer OR tumor OR oncology)',
    "cardiology": '("myocardial infarction" OR "heart failure") AND ("randomized controlled trial" OR cohort)',
    "neurology": '(Alzheimer OR Parkinson OR neurodegeneration) AND (biomarker OR "cerebrospinal fluid")',
    "immunology": '(sepsis OR "immune checkpoint" OR cytokine) AND (immunotherapy OR "T cell")',
    "pharmacology": '("monoclonal antibody" OR pharmacokinetics) AND ("clinical trial" OR dosing)',
}
BASE_FILTER = "OPEN_ACCESS:Y AND IN_EPMC:Y AND SRC:PMC"
MIN_CHARS = 15_000     # full research paper, not an abstract-only record
MAX_CHARS = 500_000    # benchmark sanity cap (~125 chunks per paper)


def get(url: str, timeout: int = 45) -> bytes:
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "docgraph-pro-benchmark/0.1"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception:
            if attempt == 2:
                raise
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("unreachable")


def fetch_fulltext(pmcid: str) -> bytes:
    """NCBI efetch first (reliable); Europe PMC fallback."""
    num = pmcid.replace("PMC", "")
    try:
        return get(
            f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pmc&id={num}&rettype=xml",
            timeout=30,
        )
    except Exception:
        return get(f"{REST}/{pmcid}/fullTextXML", timeout=30)


def search(query: str, page_size: int) -> list[dict]:
    q = urllib.parse.quote(f"({query}) AND {BASE_FILTER}")
    url = f"{REST}/search?query={q}&format=json&pageSize={page_size}&sort=CITED%20desc&resultType=lite"
    data = json.loads(get(url))
    return data.get("resultList", {}).get("result", [])


def text_of(el) -> str:
    if el is None:
        return ""
    return "".join(el.itertext()).strip()


def jats_clean(xml_bytes: bytes, rec: dict) -> str:
    root = ET.fromstring(xml_bytes)
    title = text_of(root.find(".//article-title")) or rec.get("title", "Untitled")
    out = [f"# {title}\n"]
    journal = text_of(root.find(".//journal-title"))
    doi = text_of(root.find('.//article-id[@pub-id-type="doi"]')) or rec.get("doi", "")
    if journal:
        out.append(f"Journal: {journal} · {rec.get('pubYear', '')}")
    if doi:
        out.append(f"DOI: {doi}")
    authors = [text_of(n) for n in root.findall(".//contrib/name")][:12]
    if authors:
        out.append("Authors: " + ", ".join(a for a in authors if a))
    if rec.get("pmcid"):
        out.append(f"PMCID: {rec['pmcid']}")
    for ab in root.findall(".//abstract"):
        out.append("\n## Abstract\n")
        for p in ab.findall(".//p"):
            out.append(text_of(p) + "\n")
    body = root.find(".//body")
    if body is not None:
        for el in body.iter():
            if el.tag == "sec":
                t = el.find("title")
                if t is not None:
                    out.append(f"\n## {text_of(t)}\n")
            elif el.tag == "p":
                txt = text_of(el)
                if txt:
                    out.append(txt + "\n")
            elif el.tag in ("table-wrap", "fig"):
                cap = text_of(el.find(".//caption"))
                if cap:
                    out.append(f"\n{'Table' if el.tag == 'table-wrap' else 'Figure'}: {cap}\n")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=300)
    ap.add_argument("--out", default="benchmarks/corpus/medical")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    per_field = max(args.count // len(FIELDS), 1)
    manifest = []
    seen: set[str] = set()
    for field, query in FIELDS.items():
        if len(manifest) >= args.count:
            break
        print(f"[{field}] searching…", flush=True)
        try:
            results = search(query, 250)
        except Exception as e:
            print(f"[{field}] search failed: {e}", flush=True)
            continue
        got = 0
        for rec in results:
            if got >= per_field or len(manifest) >= args.count:
                break
            pmcid = rec.get("pmcid")
            if not pmcid or pmcid in seen:
                continue
            seen.add(pmcid)
            fname = f"{field}_{pmcid}.md"
            entry = {"pmcid": pmcid, "field": field, "file": fname,
                     "title": rec.get("title", "")[:200],
                     "doi": rec.get("doi", ""), "year": rec.get("pubYear", "")}
            existing = out / fname
            if existing.exists():
                n = existing.stat().st_size
                if MIN_CHARS <= n <= MAX_CHARS:
                    entry["chars"] = len(existing.read_text(encoding="utf-8"))
                    manifest.append(entry)
                    got += 1
                    print(f"[{field}] {pmcid} cached", flush=True)
                    continue
                existing.unlink()  # abstract-only or oversized: not a benchmark paper
            try:
                xml_bytes = fetch_fulltext(pmcid)
                if len(xml_bytes) > 15_000_000:
                    print(f"[{field}] {pmcid} skipped: xml too large", flush=True)
                    continue
                md = jats_clean(xml_bytes, rec)
                if len(md) < MIN_CHARS:  # abstract-only record, not a full paper
                    print(f"[{field}] {pmcid} skipped: text too short", flush=True)
                    continue
                if len(md) > MAX_CHARS:  # benchmark sanity cap (~125 chunks)
                    print(f"[{field}] {pmcid} skipped: text too large", flush=True)
                    continue
                existing.write_text(md, encoding="utf-8")
                entry["chars"] = len(md)
                manifest.append(entry)
                got += 1
                print(f"[{field}] {pmcid} {len(md)//1000}k chars", flush=True)
            except Exception as e:
                print(f"[{field}] {pmcid} failed: {e}", flush=True)
            time.sleep(0.4)  # stay under NCBI's 3 req/s without an API key
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    total_chars = sum(m["chars"] for m in manifest)
    print(f"DONE: {len(manifest)} papers, {total_chars/1e6:.1f}M chars -> {out}", flush=True)


if __name__ == "__main__":
    main()
