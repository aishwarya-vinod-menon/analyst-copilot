# Analyst Copilot API image.
#   docker compose up --build        (preferred: starts the database too)
#
# Python 3.12 slim base. Dependencies come from uv.lock, so the image runs exactly the versions
# you develop with. Two size/speed choices:
#   - PyTorch is installed as the CPU-only build. The default Linux build bundles ~3 GB of NVIDIA
#     GPU libraries that a CPU server never uses.
#   - The embedding model is downloaded at build time, so a container starts in seconds instead of
#     fetching 130 MB on every start.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    HF_HOME=/opt/hf \
    HF_HUB_DISABLE_TELEMETRY=1

WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# 1. Dependencies first: this layer is cached and only rebuilds when pyproject.toml / uv.lock change.
COPY pyproject.toml uv.lock ./
RUN uv export --frozen --no-dev --no-hashes --no-emit-project -o /tmp/requirements.txt \
 && grep -v -E '^(nvidia-|triton)' /tmp/requirements.txt > /tmp/requirements-cpu.txt \
 && TORCH_VERSION=$(grep -E '^torch==' /tmp/requirements.txt | sed -E 's/^torch==([^ ;]+).*/\1/') \
 && (uv pip install --system --no-cache "torch==${TORCH_VERSION}" --index-url https://download.pytorch.org/whl/cpu \
     || { echo "CPU-only torch ${TORCH_VERSION} not found; installing the default build (larger image)"; \
          cp /tmp/requirements.txt /tmp/requirements-cpu.txt; }) \
 && uv pip install --system --no-cache -r /tmp/requirements-cpu.txt

# 2. Embedding model, baked into the image.
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('BAAI/bge-small-en-v1.5')"

# 3. Application code last: editing code rebuilds only this small layer.
COPY app/ app/
COPY ingest/ ingest/

# Run as a non-root user (good practice: a compromised process can't modify the image's files).
RUN useradd --create-home appuser && chown -R appuser /app /opt/hf
USER appuser

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=8)"

CMD ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8000"]
