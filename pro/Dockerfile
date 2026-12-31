# Build context = repo root:  docker build -f pro/Dockerfile -t docgraph-pro .
FROM python:3.12-slim

WORKDIR /app

# docling (PDF/Office parsing) needs these system libs
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 libglib2.0-0 && rm -rf /var/lib/apt/lists/*

# CPU-only torch first: avoids multi-GB CUDA libraries in the image
RUN pip install --no-cache-dir torch torchvision --index-url https://download.pytorch.org/whl/cpu

# core (docgraph-kg) first, then the pro plugin with the pdf/office extra
COPY pyproject.toml README.md ./core/
COPY src ./core/src
COPY pro/pyproject.toml pro/README.md ./pro/
COPY pro/src ./pro/src

RUN pip install --no-cache-dir ./core "./pro[pdf,ml,sharepoint,vocab]"

EXPOSE 8000

# dashboard/API by default; workers override the command in compose
CMD ["docgraph-pro", "serve-api", "--host", "0.0.0.0", "--port", "8000"]
