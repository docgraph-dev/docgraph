import os
import re
from functools import lru_cache

from openai import OpenAI

from .models import ChunkExtraction, DocMeta


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


@lru_cache(maxsize=1)
def _client() -> OpenAI:
    return OpenAI(
        base_url=os.getenv("DOCGRAPH_BASE_URL", "http://localhost:11434/v1"),
        api_key=os.getenv("DOCGRAPH_API_KEY", "ollama"),
    )


def _llm(text: str, schema, system: str):
    r = _client().chat.completions.parse(
        model=os.getenv("DOCGRAPH_MODEL", "qwen3:14b"),
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": text},
        ],
        response_format=schema,
    )
    return r.choices[0].message.parsed


def extract_meta(md: str) -> DocMeta:
    return _llm(
        md[:4000] + "\n[...]\n" + md[-2000:],
        DocMeta,
        "Extract document metadata. Use null when absent. Never guess dates.",
    )


def chunks(md: str, size=6000, overlap=400):
    for i in range(0, len(md), size - overlap):
        yield md[i : i + size]


def extract_facts(md: str, meta: DocMeta) -> list[ChunkExtraction]:
    out = []
    for ch in chunks(md):
        x = _llm(
            ch,
            ChunkExtraction,
            f"Extract entities and relations from this {meta.doc_type} document. "
            "Every relation must carry a verbatim evidence quote from the text.",
        )
        # evidence gate: no anchor, no fact
        x.relations = [r for r in x.relations if norm(r.evidence) in norm(ch)]
        out.append(x)
    return out