# Shared agent workspace

This directory is the repository's portable home for agent-owned material.
It is the single source of truth regardless of which assistant or IDE is in
use.

| Location | Purpose |
| --- | --- |
| [`../AGENTS.md`](../AGENTS.md) | Shared working instructions for every agent. |
| [`skills/`](skills/) | Reusable agent skills. |
| [`hooks/`](hooks/) | Shared hook implementations invoked by IDE adapters. |
| [`ops/`](ops/) | Repeatable, operator-run repository actions. |

## IDE adapters

Some tools require a small configuration file in a platform-named directory.
Those files are intentionally only adapters: they must point to this directory
or `AGENTS.md`, and must not contain duplicated project instructions, skills,
or hook implementations.

| Tool | Required adapter | Shared entry point |
| --- | --- | --- |
| Codex | `.codex/` | `AGENTS.md`, `.agents/skills/` |
| Claude Code | `CLAUDE.md`, `.claude/` | `AGENTS.md`, `.agents/skills/` |
| Cursor | `.cursor/` | `AGENTS.md`, `.agents/hooks/`, `.agents/skills/` |

When adding support for another tool, keep its required discovery file as a
thin pointer and put the project-level content here instead.
