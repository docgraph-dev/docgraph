# SPDX-License-Identifier: AGPL-3.0-or-later
"""Download native llama-server (Windows CUDA) + Qwen2.5-3B GGUF into .docgraph/engine."""

import json
import urllib.request
import zipfile
from pathlib import Path

OUT = Path(".docgraph/engine")
OUT.mkdir(parents=True, exist_ok=True)


def get(url, timeout=120):
    req = urllib.request.Request(url, headers={"User-Agent": "docgraph-pro"})
    return urllib.request.urlopen(req, timeout=timeout)


def find_asset():
    releases = json.load(get("https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=10"))
    for rel in releases:
        for a in rel.get("assets", []):
            n = a["name"]
            if n.startswith("llama-") and "bin-win-cuda" in n and n.endswith(".zip"):
                return rel["tag_name"], a["browser_download_url"], n
    raise SystemExit("no llama win-cuda binary asset found in recent releases")


def download(url, dest, label):
    if dest.exists() and dest.stat().st_size > 1_000_000:
        print(f"{label}: cached ({dest.stat().st_size // 1_000_000} MB)", flush=True)
        return
    print(f"{label}: downloading {url}", flush=True)
    with get(url) as r, open(dest, "wb") as f:
        total = 0
        while True:
            buf = r.read(1 << 20)
            if not buf:
                break
            f.write(buf)
            total += len(buf)
            if total % (200 << 20) < (1 << 20):
                print(f"  {label}: {total // 1_000_000} MB", flush=True)
    print(f"{label}: done ({dest.stat().st_size // 1_000_000} MB)", flush=True)


tag, url, name = find_asset()
print("release:", tag, name, flush=True)
zip_path = OUT / name
download(url, zip_path, "llama-server")
with zipfile.ZipFile(zip_path) as z:
    z.extractall(OUT)
print("extracted:", [p.name for p in OUT.glob("*.exe")][:6], flush=True)

gguf = OUT / "qwen2.5-3b-instruct-q4_k_m.gguf"
download(
    "https://huggingface.co/Qwen/Qwen2.5-3B-Instruct-GGUF/resolve/main/qwen2.5-3b-instruct-q4_k_m.gguf",
    gguf,
    "gguf",
)
print("ENGINE READY", flush=True)
