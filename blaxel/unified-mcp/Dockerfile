# Conduence Unified MCP — Blaxel function image
#
# Build context is the REPO ROOT: `bl deploy -d blaxel/unified-mcp` packages the
# repo (minus .blaxelignore) and hoists this Dockerfile to the context root, so
# every COPY path below is repo-root-relative. Copy an explicit allow-list, not
# the whole app/ tree — this image is the only holder of vendor API keys and
# should carry as little else as possible.
#
# Runtime source lives in services/unified-mcp/src (cleanup.md). This directory
# is deployment-only: Dockerfile, blaxel.toml, requirements.
# Docker Hub rate-limits Blaxel's shared builders (429 on the manifest HEAD,
# 2026-11-15). Same official image, same digest, via the AWS ECR Public mirror.
FROM public.ecr.aws/docker/library/python:3.13-slim

WORKDIR /blaxel
ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/blaxel/app:/blaxel/src:/blaxel/packages/formatting/src:/blaxel/packages/contracts/src:/blaxel/packages/vendors/src \
    HOST=0.0.0.0 \
    PORT=80

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY blaxel/unified-mcp/requirements.txt /blaxel/requirements.txt
RUN pip install --no-cache-dir -r /blaxel/requirements.txt

# Shared modules this service still imports. Verified against the static
# import closure of main — keep in sync if the service grows a new
# cross-package import:
#   packages/formatting                            — formatting.prose (wallet tools)
#   packages/contracts                             — HMAC capability-token verifier
#   packages/vendors                               — Predexon, 6551 and Exa clients
#                                                    (shared with the control plane)
#   app/core                                       — core.telemetry (OTel setup)
#   registry, resource_usage                       — in services/unified-mcp/src
# Notably absent: app/graph, app/chat, the orchestrator loop, agent config,
# persistence and the API.
COPY packages/formatting                  /blaxel/packages/formatting
COPY packages/contracts                   /blaxel/packages/contracts
COPY packages/vendors                     /blaxel/packages/vendors
COPY app/core                              /blaxel/app/core
COPY services/unified-mcp/src /blaxel/src

EXPOSE 80
CMD ["python", "-m", "main"]
