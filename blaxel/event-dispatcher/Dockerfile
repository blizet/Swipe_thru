# Conduence event dispatcher — Blaxel agent image
#
# Build context is the REPO ROOT: `bl deploy -d blaxel/event-dispatcher`
# packages the repo (minus .blaxelignore) and hoists this Dockerfile to the
# context root, so every COPY path below is repo-root-relative.
#
# Explicit allowlist — not `COPY app`. Process code lives in
# services/event-dispatcher/src. The only app/ files are telemetry.
# Docker Hub rate-limits Blaxel's shared builders (429 on the manifest HEAD,
# 2026-11-15). Same official image, same digest, via the AWS ECR Public mirror.
FROM public.ecr.aws/docker/library/python:3.13-slim

WORKDIR /blaxel
ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/blaxel/src:/blaxel/app:/blaxel/packages/formatting/src:/blaxel/packages/contracts/src \
    HOST=0.0.0.0 \
    PORT=80 \
    ROUTE_RECONCILE_SECONDS=60

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY blaxel/event-dispatcher/requirements.txt /blaxel/requirements.txt
RUN pip install --no-cache-dir -r /blaxel/requirements.txt

COPY packages/formatting                    /blaxel/packages/formatting
COPY packages/contracts                     /blaxel/packages/contracts
COPY services/event-dispatcher/src          /blaxel/src
COPY app/core/__init__.py                   /blaxel/app/core/__init__.py
COPY app/core/telemetry.py                  /blaxel/app/core/telemetry.py

EXPOSE 80
CMD ["python", "-m", "main"]
