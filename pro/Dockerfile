# Build context = repo root:  docker build -f pro/Dockerfile -t docgraph-pro .
FROM python:3.12-slim

WORKDIR /app

# core (docgraph-kg) first, then the pro plugin
COPY pyproject.toml README.md ./core/
COPY src ./core/src
COPY pro/pyproject.toml pro/README.md ./pro/
COPY pro/src ./pro/src

RUN pip install --no-cache-dir ./core ./pro

EXPOSE 8000

# dashboard/API by default; workers override the command in compose
CMD ["docgraph-pro", "serve-api", "--host", "0.0.0.0", "--port", "8000"]
