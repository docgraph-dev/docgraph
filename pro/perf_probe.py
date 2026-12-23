"""Extraction throughput probe: fixed chunk workload, concurrent, measures wall time.

Usage: uv run python pro/perf_probe.py <concurrency> [base_url] [n_chunks]
"""

import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from openai import OpenAI

from docgraph_pro import chunking
from docgraph_pro.ontology import SYSTEM_PROMPT, Ontology

CONC = int(sys.argv[1]) if len(sys.argv) > 1 else 8
BASE = sys.argv[2] if len(sys.argv) > 2 else "http://localhost:8002/v1"
N = int(sys.argv[3]) if len(sys.argv) > 3 else 24
MODEL = sys.argv[4] if len(sys.argv) > 4 else "qwen2.5-3b"

ont = Ontology.load()
schema = ont.chunk_schema()
client = OpenAI(base_url=BASE, api_key="EMPTY", timeout=300, max_retries=0)

corpus = sorted(Path("benchmarks/corpus/medical").glob("cardiology_*.md"))[:6]
chunks = []
for p in corpus:
    md = p.read_text(encoding="utf-8", errors="replace")
    chunks.extend(chunking.chunks(md))
chunks = chunks[:N]
print(f"workload: {len(chunks)} chunks, concurrency {CONC}, engine {BASE}", flush=True)


def work(ch):
    t0 = time.perf_counter()
    try:
        r = client.chat.completions.parse(
            model=MODEL,
            messages=[{"role": "system", "content": SYSTEM_PROMPT.format(doc_type="research article")},
                      {"role": "user", "content": ch}],
            response_format=schema,
            max_tokens=1536,
        )
        u = r.usage
        return time.perf_counter() - t0, u.completion_tokens, u.prompt_tokens, True
    except Exception:
        return time.perf_counter() - t0, 0, 0, False


t0 = time.perf_counter()
with ThreadPoolExecutor(max_workers=CONC) as pool:
    results = list(pool.map(work, chunks))
wall = time.perf_counter() - t0
ok = sum(1 for r in results if r[3])
comp = sum(r[1] for r in results)
prompt = sum(r[2] for r in results)
print(f"wall {wall:.1f}s | {ok}/{len(chunks)} ok | {ok/wall:.2f} chunks/s | "
      f"completion {comp} tok ({comp/wall:.1f} tok/s) | prompt {prompt} tok ({prompt/wall:.1f} tok/s)",
      flush=True)
