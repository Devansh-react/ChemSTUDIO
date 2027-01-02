# Backend API image for Chem Process Studio.
# Build context contains application code only; secrets and local env files
# are excluded by .dockerignore and are never passed as build arguments.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CHEMSTUDIO_HOST=0.0.0.0 \
    CHEMSTUDIO_PORT=8000 \
    CHEMSTUDIO_UPLOAD_DIRECTORY=/app/database/uploads \
    UPLOAD_DIRECTORY=/app/database/uploads

WORKDIR /app

# libgomp1 is required by scientific wheels (faiss-cpu, onnxruntime, RDKit).
RUN apt-get update \
    && apt-get install --no-install-recommends -y libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
# Install CPU-only PyTorch first so the Linux image does not pull unused
# multi-GB CUDA runtime wheels; the API's embedding/inference path runs on CPU.
RUN python -m pip install --no-cache-dir --upgrade pip \
    && python -m pip install --no-cache-dir \
        --index-url https://download.pytorch.org/whl/cpu torch \
    && python -m pip install --no-cache-dir -r requirements.txt \
    && python -m pip check

# Copy only the backend runtime code. .dockerignore excludes tests, local
# environments, generated data, secrets, and other repository-only assets.
COPY Config ./Config
COPY agents ./agents
COPY alembic ./alembic
COPY alembic.ini ./
COPY api ./api
COPY database ./database
COPY graph ./graph
COPY middleware ./middleware
COPY prompts ./prompts
COPY schemas ./schemas
COPY scripts ./scripts
COPY services ./services
COPY tools ./tools
COPY utils ./utils

RUN groupadd --system --gid 1001 chemstudio \
    && useradd --system --uid 1001 --gid chemstudio \
        --create-home --home-dir /home/chemstudio chemstudio \
    && mkdir -p /app/database/uploads \
    && chown -R chemstudio:chemstudio /app

USER chemstudio

EXPOSE 8000

# Liveness probe (API process only): /health/live never checks PostgreSQL or
# ReactionT5v2. Configure the deployment platform's readiness probe to
# GET /health instead; see docs/CI_CD_SETUP.md.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import json, os, urllib.request; port = os.getenv('CHEMSTUDIO_PORT', '8000'); response = urllib.request.urlopen(f'http://127.0.0.1:{port}/health/live', timeout=4); payload = json.load(response); raise SystemExit(0 if response.status == 200 and payload.get('status') == 'ok' else 1)"

CMD ["python", "scripts/docker_entrypoint.py"]
