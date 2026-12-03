<!-- CODEGRAPH_START -->
## CodeGraph

This repo is indexed by CodeGraph (`.codegraph/` at the repo root). Prefer it **before** Grep, Glob, find, or reading files when you need to understand or locate code — it returns verbatim line-numbered source plus call paths in one shot, and uses far fewer tokens than a search/read loop.

- **MCP tool** (when available): `codegraph_explore` — natural-language question or symbol/file names. Treat returned source as already Read; do not re-open those files. If the tool is listed but deferred, load it by name via tool search.
- **Shell** (always works, use when MCP is missing): `codegraph explore "<symbol names or question>"`

If `.codegraph/` is missing, skip CodeGraph — indexing is the user's decision.
<!-- CODEGRAPH_END -->

Do **not** delegate codebase exploration to a file-reading subagent when CodeGraph can
answer. Fall back to Grep/Read only for configs/docs or a detail CodeGraph did not cover.

<!-- The two lines above sit BELOW the marker on purpose: `codegraph install` rewrites
     everything between CODEGRAPH_START and CODEGRAPH_END and preserves everything
     outside it, so anything hand-written inside the block is lost on the next upgrade. -->

# Conduence — working rules for agents

Conventions for writing code in this repo. All paths are relative to the repo root.

- `docs/content/thesis.md` is a market-thesis library for the *product's* agents — not about
  writing code.
- `docs/TESTING.md` holds the reasoning behind the test rules below, the Tier-0 path list, and
  the test-file mapping table.
- Before touching architecture-sensitive code, read the relevant docs in `docs/Arch/`
  (`Clients.md`, `Control_plane.md`, `EventDispatcherService.md`, `Harness.md`, `sandbox.md`).
  They describe the system architecture and are authoritative for design questions.

## `docs/` is read-only

Nothing under `docs/` is ever written by an agent. Read from it freely — never create, edit,
rename, or delete a file there. If another rule in this file appears to require writing to
`docs/` (for example, adding a row to the mapping table in `docs/TESTING.md`), that rule loses:
mention the change in your reply instead, and leave `docs/` to the human.

## Performance

Every change keeps the optimisations below in place and introduces none of the anti-patterns.

**Keep — never remove, bypass, or regress:**

| Area | Practice |
| --- | --- |
| Backend | Cache API responses and expensive queries |
| Backend | Database connection pooling — reuse the shared pool in `app/core/http_pool.py`, never open a per-request client |
| Backend | Index the database — a new filtered or joined column gets an index in the same migration |
| Backend | Paginate large lists — no unbounded list endpoint or query |
| Backend | Compress API payloads — `GZipMiddleware` in `app/api/deps.py` stays on |
| Infra | Load balancer and CDN in front of the app |
| Frontend | Split code into chunks; lazy-load heavy components and below-the-fold content |
| Frontend | Defer non-critical scripts |
| Frontend | Minify JS and CSS (production build) |
| Frontend | Compress images |
| Frontend | Loading skeletons for async content |
| Frontend | Debounce input handlers that trigger fetches or heavy work |

**Never introduce:**

- **N+1 database queries.** Fetch related rows in one batched query, not one query per row in a loop.
- **Unnecessary re-renders.** Stable props and callbacks, memoise expensive children, no state that
  could be derived.
- **Unused dependencies.** Remove a package when you remove its last import; don't add one you
  don't call.

## Tests: which ones are required

A tier is defined by what a test may **touch**:

| Tier | Lives in | May not touch | In the gate |
| --- | --- | --- | --- |
| **0** Invariants | `tests/unit/domain/` | Fakes, `async`, `monkeypatch` of business logic. Asserts a **literal**, not a recomputation | yes |
| **1** Units | `tests/unit/<subject>/` | Fakes, I/O, the FastAPI app | yes |
| **2** Contracts | `tests/contract/` | Route bodies, business outcomes, a populated DB | yes |
| **3** Control flow | `tests/unit/<subject>/` | The network, the clock, real credentials, model output text | yes |
| **M** Module | `tests/integration/orchestrator_agent/`, `tests/integration/order_flow/` | Anything past the service's edges (those are faked) | yes, except `live` |
| **4** Probes | other `tests/integration/` | — | **no** |

Write a test **only** when your diff hits a row below. Nothing else earns a new test.

| Your diff | Required |
| --- | --- |
| Touches a **Tier-0 path** (list in `docs/TESTING.md`) | A Tier-0 test, same commit |
| Commit type is `fix:` | One regression test whose name states the *wrong* behavior |
| Adds or changes a route (`@router.*` in `app/api/routers/`, or `@app.*`) | One row in `tests/contract/test_api_contract.py` |
| Adds or changes a manifest tool or its provider | Extend `tests/contract/test_tool_catalog.py` |
| Adds a field crossing a process boundary (`to_dict`/`from_dict`) | One round-trip assertion, existing file |
| Deletes a code path | Delete its tests in the same commit; count and reason in the message |
| Anything else — refactors, renames, prompt text, `frontend/` | **Zero new tests.** A refactor that changes the count changed behavior |

- **One test per invariant.** If you cannot state it in one sentence without "correctly,"
  "properly," "as expected," or "works," don't write it.
- **Where it goes:** the file the mapping table in `docs/TESTING.md` names for that source module,
  else the one for a sibling module. If neither exists, name it `test_<package>_<layer>.py` and
  tell the human the table row to add.

## Never write these

- **No network.** No `httpx`, `requests`, `aiohttp`, or `socket` at module scope; `tests/conftest.py`
  blocks sockets.
- **No `pytest.importorskip`, `spec_from_file_location`, or `Path(__file__).parents[n]`** reaching
  outside `tests/` or `app/`. A path regression must be a loud collection error.
- **No assertions on model prose, log text, or warning strings.** No golden files or snapshots.
- **No tests of whether the agent traded well.** Tests verify machinery, not judgement.
- **No second file for an area that already has one**, and no file named after a feature, ticket,
  or plan — name it after the source package.
- **No probes in `tests/`** (`smoke_*`, `check_*`, `verify_*`, `probe_*`, `bench_*`, `report_*`, …).
  They go in `.agents/ops/`.
- **No captured API output** (`.log`, `.har`, scraped `.json` over 20 KB). Build fixtures in Python.
- **No wall clock.** No `time.sleep`, bare `datetime.now()`, or `time.time()`; use the
  `frozen_clock` fixture from `tests/conftest.py`.
- **No `skip`, `xfail`, or try/except around an assertion.** Any skip not marked
  `@pytest.mark.optional` fails the run.
- **No "it didn't raise" tests.** Assert the return value.
- **No frontend test runner.** Typecheck and lint cover `frontend/`.
- **No re-creating a deleted test file** without `git log --diff-filter=D -- tests/<name>` first.
- **No test over 1 s, no suite over 30 s.**
- **No silent test deletion.** If your diff deletes anything under `tests/`, that deletion is the
  headline of the commit message, with count and reason.

## Done means

The git `pre-commit` hook (`.githooks/pre-commit` → `.github/scripts/run_fast_tier.py`) runs
collect → fast tier → hygiene. Never bypass it with `--no-verify`. Run these from the repo root
and paste the results:

```bash
python -m pytest --collect-only -q | tail -1     # "N tests collected", no "error"
python -m pytest tests/unit tests/contract tests/integration/orchestrator_agent tests/integration/order_flow -q --durations=5
python -m pytest -q <each test file you touched>  # alone — catches import-order coupling
python .agents/ops/check_repo_hygiene.py
git status --short tests/ && git diff --stat -- tests/
```

- Fast tier ends `N passed` with zero failed, errored, or skipped, and `N` not below the previous
  count — if it is, say why.
- One line per new test: `<file>::<test_name> — <invariant>`.

## Two things that aren't about tests

- **Run pytest from the repo root.** `pytest.ini` supplies the `pythonpath`.
- **Probes and ops tooling live in `.agents/ops/`.** Idempotent, `--dry-run`, listed in that
  directory's README.
