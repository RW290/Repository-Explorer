# Repository-Explorer

A web app that analyzes a public GitHub repository and presents it as an
interactive map: files and folders, import dependencies between them,
model-written summaries, architectural groupings, and rationale extracted
from merged pull requests.

**Live**: [repository-explorer.replit.app](https://repository-explorer.replit.app)

## Features

- File and folder graph with resolved import edges
- Per-file summaries and a project overview
- Architecture map: 8–20 key files and folders in 2–6 groups, with flows between them
- PR history per file, with stated and inferred rationale kept separate
- Function-level explainers for Python, JavaScript and TypeScript
- Questions about a code range, a file, the project overview, or the architecture map
- Progressive loading: the graph appears within seconds and fills in as analysis runs
- Prioritized analysis: the most important files are summarized first and the
  architecture map is built from them, so a large repository is usable in a
  minute or two while the rest is summarized in the background
- Tests, fixtures and docs are shown but not summarized, and a file that has
  not changed since the last analysis keeps its summary instead of being
  summarized again

## Repository layout

```
backend/
  app/            FastAPI application and analysis pipeline
  fixtures/       Demo graph served without network access
  tests/          Unit tests
frontend/
  src/            React + TypeScript viewer
start.sh          Starts backend and frontend together (development)
main.py           Replit workspace placeholder
.env.example      Environment variable template
replit.md         Replit workspace setup
```

### Backend — `backend/app/`

| Module | Responsibility |
|---|---|
| `main.py` | HTTP API and static frontend serving |
| `pipeline.py` | Orchestrates an analysis and caches the result |
| `jobs.py` | In-memory background job tracking |
| `limits.py` | Daily caps on new analyses and new questions |
| `progress.py` | Stage and event reporting for running jobs |
| `github_client.py` | GitHub REST/GraphQL access and cloning |
| `imports.py` | Static import resolution across languages |
| `parser.py` | Cloning, file discovery, graph nodes and the project overview |
| `priority.py` | Scores files by importance, picks the core set, and names the files that are never summarized |
| `summaries.py` | File summaries, how long each one is, the hash that remembers one, and the queue that workers pull batches from |
| `miner.py` | Pull request fetching and rationale extraction |
| `merge.py` | Attaches PR annotations to file nodes |
| `architecture.py` | Architecture map generation and validation |
| `symbols.py` | Function and class explainers |
| `explain.py` | On-demand questions about code, files, the project and the map |
| `rationale_store.py` | Persistent storage of answers and explainers |
| `audience.py` | Shared prompt framing for reader-facing text |
| `llm.py` | Model client (Claude API), prompt-size guard and usage metering |
| `errors.py` | User-facing error types |
| `models.py` | Pydantic data model |

### Analysis pipeline

```
clone → resolve imports → score files → reuse remembered summaries
  phase 1 (core):       ┬ summarize the core files ┐
                        └ write overview           ┴→ map architecture → cache (complete: false)
  phase 2 (background): ┬ summarize the other files, in score order ┐
                        └ mine pull requests                        ┴→ merge → cache (complete: true)
```

**Scoring** (`priority.py`). Every file gets a score: 3 points for each file
that imports it, 1 for each file it imports, 6 for an entry-point name
(`main`, `app`, `index`, `server`, `cli`, `__main__`, `routes`), 10 if a
README, `package.json` or `pyproject.toml` points at it, 4 for being source
code, and 2 for sitting in a main folder such as `src` or `backend`.
Examples, generated code, migrations and vendored files lose 1000 points,
which puts them at the end of the list.

**What is never summarized.** Tests, test fixtures and docs pages are shown
in the tree and can be opened, but they are never sent to the model. Each
carries a fixed one-line label instead. The rule goes by path
(`skip_reason` in `priority.py`): a folder named `test`, `tests`,
`__tests__`, `spec`, `specs` or `e2e`, or a file name like `test_x.py`,
`x_test.go`, `x.test.ts`, `x.spec.ts` or `conftest.py`; a folder named
`fixtures`, `mocks`, `__mocks__`, `snapshots`, `__snapshots__` or `testdata`,
or a `.snap` file; a folder named `docs` or `doc`. They are also left out of
the file listing the architecture map is built from. In a large repository
this is the biggest saving: tests are 2,166 of RW290/VoiceStudio's 4,706
files.

**How much is written.** A source file gets a one-paragraph summary. A file
that is not source code (configuration, data, a README), a source file of at
most 1,200 characters, and anything in the low-priority list above gets one
or two sentences. A license, a `.gitignore` or an empty file gets a fixed
line with no model call.

**The core set.** The highest-scoring files, capped at `CORE_MAX_FILES` (40)
or `CORE_MAX_SHARE` (25%) of the repository, whichever is smaller, and never
fewer than `CORE_MIN_FILES` (12). No single top-level folder takes more than
half of the set while other folders still have files worth reading.

**The queue** (`summaries.py`). All files wait in one queue, core files
first, then the rest in score order. `LLM_CONCURRENCY` workers pull batches
from the front. When the core files are done the map is built from their
summaries, the job's `phase` becomes `core_ready`, and the graph is cached
with `complete: false`. Pull request mining starts at that point, so the
core phase has every model slot to itself. The background phase republishes
the graph as batches land and rewrites the cache about once a minute.

**Bumping.** Opening a file whose summary is not written yet moves it to the
front of the queue (`POST /api/analyze/{job_id}/prioritize`).

**Resuming.** A cache with `complete: false` is not treated as finished.
Opening that repository again shows what is there straight away and starts a
job that summarizes only the files still missing (and mines pull requests if
that had not finished). A second request for a repository that is already
being analyzed joins the running job instead of starting another.

If background work fails after the core is ready, the job still ends with
the graph it has, the cache stays `complete: false`, and the next open picks
up where it stopped. The usage line is logged once, when the whole run ends.

**Remembering.** Each summary is also kept in
`backend/.cache/<owner>__<name>.summaries.json`, under a hash of the exact
prompt the file would be sent in on its own (its path, tier, imports and the
part of its text the model is shown). A later analysis of the same
repository, a forced refresh included, reuses every summary whose hash still
matches and sends only the other files to the model. The file is written
about once a minute and when a run ends, successful or not, so a run that
fails keeps what it already paid for. A summary the model failed to give is
not remembered and is asked for again.

Graphs are cached in `backend/.cache/` (gitignored).

### Model

All model output comes from Claude Haiku 5.5 (`claude-haiku-5-5`) through the
Claude API, using the official `anthropic` Python SDK. Every call is billed
per token.

- Each call streams its response, with a stall timeout on the connection and
  a deadline on the whole call.
- Each call sets `max_tokens`, sized by the caller to the answer it expects.
  It counts thinking and answer together, and a call that reaches it is cut
  off, so it is set well above what an answer was measured to need.
- Thinking is adaptive. Callers choose a reasoning effort, sent as
  `output_config.effort`; every caller uses `low`.
- File summaries turn thinking off (`thinking: {"type": "disabled"}`).
  Measured on seven batches from RW290/VoiceStudio on Dec 6, 2026: with
  thinking on, three of the seven hit `max_tokens` and lost a file's summary,
  which then cost a second call; with it off, none did, the model wrote 28%
  fewer tokens and the calls took 25% less time, and the summaries were as
  detailed, with the names and numbers checked in them correct. The map, the overview, pull request explanations and answers keep
  thinking on.
- A whole analysis, measured on RW290/VoiceStudio (4,706 files) on Dec 6,
  2026 with four calls at a time: 1,297 seconds and about $0.75 in 364 model
  calls, with the map ready after 75 seconds and no reply cut off. Before
  tests, fixtures and docs were skipped and thinking was turned off for
  summaries, the same repository took 4,217 seconds and about $2.29 in 1,067
  calls. Analysing it again unchanged took 35 seconds and 2 calls.
- At most `LLM_CONCURRENCY` calls are in flight at once, process-wide.
- Rate-limited, overloaded and dropped calls are retried, waiting at least
  the `retry-after` the API gives. A rejected key, an unknown model and an
  account with no credit are reported without retrying.
- Haiku 5.5 bills a request whose prompt exceeds 100,000 tokens at five
  times the normal rate. Prompt size is estimated before sending; a batch
  that would cross the threshold is split, and a single prompt that still
  would is refused.
- Prompt caching is not used: the shared framing in `audience.py` is shorter
  than the model's 512-token minimum cacheable prefix.

Each analysis logs one line when it ends, with the repository, input tokens,
output tokens, estimated cost, number of model calls and duration:

```
INFO:     repo_explorer.analysis: analysis repo=owner/name input_tokens=… output_tokens=… estimated_cost=$… model_calls=… seconds=… model=claude-haiku-5-5 outcome=done
```

### Daily caps

Requests that cost money are counted against two daily limits. Both reset at
midnight US Eastern time.

| Cap | Counts | Does not count |
|---|---|---|
| `DAILY_ANALYSIS_CAP` (default 20) | A full pipeline run: a repository with no cached graph, or a forced refresh | Opening a cached repository; resuming a partly analyzed one; joining an analysis that is already running; the edges-only refresh; the fixture demo |
| `DAILY_QUESTION_CAP` (default 300) | A new answer to a question; function explainers for a file that has none stored; an architecture map built on request | Reading stored answers, explainers or a stored map |

At a cap the API answers `429` with a plain message, and the frontend shows
it as a notice. An analysis that fails before making any model call (for
example, a repository that does not exist) gives its slot back.

The counts are stored in `backend/.cache/usage_counters.json`. Each update is
one locked read-modify-write (a thread lock and an advisory file lock), and
the file is replaced atomically, so two simultaneous requests cannot both
take the last slot.

### Import resolution

| Language | Resolved |
|---|---|
| Python | Relative imports, packages, inferred import roots |
| JS / TS / Vue / Svelte | `import`, `export … from`, `require`, dynamic `import()`, tsconfig `paths`/`baseUrl`, workspace packages, `#subpath` imports, `@/` alias |
| Go | `go.mod` module path to package files |
| Rust | `mod` declarations, `crate::`/`super::`/`self::` paths, workspace crates |
| Java / Kotlin / Scala / Groovy | Fully-qualified, static and wildcard imports |
| C / C++ / Objective-C | `#include` |
| Ruby, PHP, Dart | `require`/`require_relative`, PSR-4 `use`, relative and `package:` imports |
| CSS / SCSS / Less, HTML | `@import`/`@use`/`@forward`, `<script>`/`<link>` |

Only imports that resolve to a file in the repository become edges.

### Frontend — `frontend/src/`

| File | Responsibility |
|---|---|
| `App.tsx` | Landing page and analysis lifecycle |
| `Viewer.tsx`, `layout.ts` | Folder/file graph view; grids sized to the space left beside the docked overview |
| `ArchitectureView.tsx`, `mermaid.ts` | Architecture map (Mermaid + ELK) |
| `ArchitectureAsk.tsx` | Question panel for the map |
| `SourceViewer.tsx`, `highlight.ts` | Source view with explainers, overview and questions |
| `DetailPanel.tsx` | Details for folders and external systems |
| `ProjectOverview.tsx` | Project overview, shown in a panel docked on the left |
| `AnalysisProgress.tsx` | Stage tracker for running analyses; a small pill once the core phase is done |
| `Skeleton.tsx`, `Spinner.tsx` | Loading states |
| `languages.ts` | File-kind colors |
| `api.ts`, `types.ts` | API client and shared types |

## Data model

One `Graph` per repository (`backend/app/models.py`, mirrored in
`frontend/src/types.ts`):

```jsonc
{
  "repo_url": "https://github.com/owner/name",
  "overview": "…",
  "resolver_version": 2,
  "complete": true,                              // false while background summaries are still missing
  "nodes": [{
    "id": "src/auth/session.py",
    "type": "file",                              // or "folder"
    "parent": "src/auth",
    "summary": "…",
    "dependencies": ["src/auth/tokens.py"],
    "annotations": ["ann_001"]
  }],
  "annotations": [{
    "id": "ann_001", "node_id": "src/auth/session.py",
    "source": "pr", "source_ref": "PR #142", "date": "2024-03-11",
    "rationale_stated": "…",
    "rationale_inferred": null,
    "confidence": "high",                        // high | medium | low
    "diff_summary": "…"
  }],
  "architecture": {
    "groups": [{ "id": "core", "label": "Core HTTP", "description": "…" }],
    "nodes":  [{ "id": "src/auth/session.py", "group": "core" },
               { "id": "ext:redis", "group": null, "external": true,
                 "label": "Redis", "description": "…" }],
    "edges":  [{ "source": "…", "target": "…", "label": "reads cache",
                 "backed": true }]
  }
}
```

## API

| Endpoint | Purpose |
|---|---|
| `GET /health` | Liveness check |
| `GET /api/graph` | Fixture demo graph |
| `GET /api/graph?repo_url=…` | Synchronous analysis; counts against the analysis cap when the repository is not cached |
| `POST /api/analyze` `{repo_url, force_refresh?}` | Returns a cached graph, joins a running job, resumes a partly analyzed repository, or starts a job; `force_refresh` clones and analyzes again, reusing the summaries of unchanged files; `429` at the daily analysis cap |
| `GET /api/analyze/{job_id}?have=N` | Job status, `phase` (`core`, `core_ready`, `done`), progress and (partial) graph |
| `POST /api/analyze/{job_id}/prioritize` `{path}` | Summarize this file next |
| `POST /api/repos/{owner}/{name}/architecture` | Build the map for a cached graph |
| `POST /api/repos/{owner}/{name}/symbol-explainers` `{path}` | Function explainers for a file |
| `GET /api/repos/{owner}/{name}/file?path=…` | File source from GitHub |
| `GET`/`POST …/rationales`, `…/file-rationales`, `…/project-rationales`, `…/architecture-rationales` | Read or ask questions |

## Running locally

Backend:

```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

Frontend:

```bash
cd frontend
npm install
npm run dev
```

The Vite dev server proxies `/api` to port 8000. `start.sh` runs both.

Tests:

```bash
cd backend && python -m unittest discover -s tests
```

## Configuration

Read from the environment, or from `.env` at the repo root (see `.env.example`).

| Variable | Required | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | Yes | Claude API key |
| `ANTHROPIC_MODEL` | No | Model override; default `claude-haiku-5-5` |
| `LLM_CONCURRENCY` | No | Concurrent model calls; default `4` |
| `DAILY_ANALYSIS_CAP` | No | New analyses allowed per day; default `20` |
| `DAILY_QUESTION_CAP` | No | New questions and explanations allowed per day; default `300` |
| `GITHUB_TOKEN` | When deployed | GitHub token with public-repo read access; locally the `gh` CLI login is used |
| `CORS_ORIGINS` | When cross-origin | Allowed origins; default `http://localhost:5173` |
| `VITE_API_BASE` | When cross-origin | Backend URL, set in `frontend/.env` at build time |

## Deployment

Replit Autoscale service. One FastAPI process serves the API and the built
frontend on port 5000.

- Build: `cd frontend && npm ci && npm run build`
- Run: uvicorn on port 5000

Job state is held in memory. The cache and the daily counters are on the
instance's local disk. There is no authentication on `/api/analyze`; the
daily caps are what bound its cost.

## Limitations

- Import edges are static; C# and Swift have none, and runtime-resolved imports are not detected.
- Architecture groupings, external systems and dashed (inferred) flows are model output.
- Function explainers cover Python, JavaScript and TypeScript only.
- PR history covers the 40 most recently updated merged PRs.
- The folder view is two levels deep.
- The architecture map is built from the core files' summaries and is not
  rebuilt when the background phase ends.
- Tests, fixtures and docs have no summaries, and the rule goes by folder and
  file name only. Real source code in a folder named `docs` or `test` is
  skipped too.
- Remembered summaries live in `backend/.cache/`, so on the hosted
  deployment they are lost on a cold start like the graphs are (below).
- Public GitHub repositories only.
- The daily caps do not hold across cold starts or instances on the hosted
  deployment. A published Replit app's filesystem is not persistent, and
  Autoscale stops idle instances and adds instances under load. The counters
  in `backend/.cache/` survive a process restart on the same disk, but each
  cold start begins from zero and each running instance counts separately.
  The effective daily ceiling is therefore the cap multiplied by the number
  of cold starts and instances in a day. A spend limit set in the Claude
  Console is the hard ceiling.
- For the same reason, graphs and answers cached on the deployment after
  publishing are lost on a cold start, and analyzing those repositories again
  is a new, counted analysis.
- The prompt-size guard estimates tokens from byte length instead of counting
  them with the API.
- The estimated cost in the usage log uses prices written into `llm.py` and
  covers Claude Haiku 5.5 only.
