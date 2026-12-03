# Per-agent orchestrator sandbox template (wake worker)
#
# Build context is the REPO ROOT: `bl deploy -d blaxel/orchestrator-worker`
# packages the repo (minus .blaxelignore) and hoists this Dockerfile to the
# context root, so every COPY path below is repo-root-relative.
#
# Explicit allowlist — not `COPY app`. Wake loop lives in
# services/orchestrator-worker/src; shared DTOs and readers come from
# packages/contracts; remaining app/ copies are core/graph slices the loop still
# imports. The sandbox books nothing, so no trading code is copied. Never copy
# signers, Privy, TradingService, or SandboxManager.
# Docker Hub rate-limits Blaxel's shared builders (429 on the manifest HEAD,
# 2026-11-15). Same official image, same digest, via the AWS ECR Public mirror.
FROM public.ecr.aws/docker/library/python:3.13-slim

WORKDIR /blaxel
ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/blaxel/src:/blaxel/app:/blaxel/packages/formatting/src:/blaxel/packages/contracts/src \
    HOST=0.0.0.0 \
    PORT=3000 \
    WAKE_PORT=3000 \
    SANDBOX_DISABLE_PROCESS_LOGGING=true

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    netcat-openbsd \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/blaxel-ai/sandbox:latest /sandbox-api /usr/local/bin/sandbox-api

COPY blaxel/orchestrator-worker/requirements.txt /blaxel/requirements.txt
RUN pip install --no-cache-dir -r /blaxel/requirements.txt

COPY packages/formatting                 /blaxel/packages/formatting
COPY packages/contracts                  /blaxel/packages/contracts
COPY services/orchestrator-worker/src    /blaxel/src
COPY services/unified-mcp/src/unified_mcp /blaxel/app/unified_mcp
COPY app/core                            /blaxel/app/core
COPY app/graph/__init__.py               /blaxel/app/graph/__init__.py
COPY app/graph/identity.py               /blaxel/app/graph/identity.py
COPY app/graph/zep_client.py             /blaxel/app/graph/zep_client.py
COPY app/graph/graph_retrieval.py        /blaxel/app/graph/graph_retrieval.py

# Inline entrypoint (Blaxel build context often drops standalone .sh files).
# entrypoint.sh beside this Dockerfile is the readable copy; THIS block is what
# actually runs. Change both together.
RUN printf '%s\n' \
  '#!/bin/sh' \
  'set -e' \
  '/usr/local/bin/sandbox-api &' \
  'i=0' \
  'while [ "$i" -lt 50 ]; do' \
  '  if nc -z 127.0.0.1 8080 2>/dev/null; then break; fi' \
  '  i=$((i + 1))' \
  '  sleep 0.1' \
  'done' \
  'echo "Sandbox API ready"' \
  'exec python -m worker' \
  > /entrypoint.sh && chmod +x /entrypoint.sh

EXPOSE 3000
ENTRYPOINT ["/entrypoint.sh"]
