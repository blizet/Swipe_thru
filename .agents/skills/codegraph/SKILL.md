---
name: codegraph
description: >-
  Search and understand this codebase via CodeGraph instead of Grep/Glob/Read
  loops. Use whenever locating symbols, tracing call flows, surveying an area,
  or gathering context before an edit — reduces token usage vs file search.
---

# CodeGraph

This repo is indexed under `.codegraph/`. Prefer CodeGraph over Grep, Glob, find, or reading many files.

## Primary path

Call MCP tool `codegraph_explore` with either:

- a natural-language question (`"how does wallet provisioning work"`), or
- symbol / file names (`"AppProviders TourProvider"`)

Returned blocks are verbatim, line-numbered source — treat them as already Read. Do not re-open those files.

## Fallback (no MCP)

```bash
codegraph explore "<symbol names or question>"
```

## Do not

- Start with Grep/Glob/Task explore when CodeGraph can answer
- Re-verify CodeGraph output with Grep
- Reconstruct call flows by hand — name the endpoints in one explore call

## When to fall back

Configs, docs, prompts, or anything CodeGraph does not index. If there is no `.codegraph/` directory, skip CodeGraph entirely.
