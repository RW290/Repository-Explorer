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

## How it works

```
clone → resolve imports → score files → reuse remembered summaries
  phase 1 (core):       ┬ summarize the core files ┐
                        └ write overview           ┴→ map architecture → cache (complete: false)
  phase 2 (background): ┬ summarize the other files, in score order ┐
                        └ mine pull requests                        ┴→ merge → cache (complete: true)
```

- **Imports** are resolved statically for Python, JavaScript and TypeScript
  (Vue and Svelte too), Go, Rust, Java, Kotlin, Scala, Groovy, C, C++,
  Objective-C, Ruby, PHP, Dart, CSS and HTML. Only an import that lands on a
  file in the repository becomes an edge.
- **The important files go first.** Every file gets a score from which files
  import it, what it imports and whether it looks like an entry point. The
  top files (40 at most) are summarized first and the architecture map is
  built from them. The rest follow in score order in the background, and
  opening a file moves it to the front of the queue.
- **Less is sent to the model.** Tests, fixtures and docs are never
  summarized, a simple file gets one or two sentences, and a file that has
  not changed since the last analysis keeps its summary.
- **The model** is Claude Haiku 5.5 through the Claude API. For the
  architecture map it returns a structure made of file paths; code checks
  every path against the real files and then draws the diagram.
- **Cost is bounded** by two daily caps, one on new analyses and one on new
  questions. Both reset at midnight US Eastern time.
- **Measured** on RW290/VoiceStudio (4,706 files) on Dec 6, 2026: a whole
  analysis took 1,297 seconds and about $0.75, with the map ready after 75
  seconds. Analysing it again unchanged took 35 seconds. Pull request mining
  could not reach GitHub from the test machine, so it is not in these
  numbers.

The design notes (what each module and file does, how files are scored, what
is remembered, the model settings and measurements, the daily caps, the
import rules per language and the data model) are kept in my project log,
outside this repository.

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
- Public GitHub repositories only.
- On the hosted deployment the cached graphs, the remembered summaries and
  the daily counters live on the instance's local disk. A cold start loses
  them, and each running instance counts on its own, so the daily caps do not
  hold across cold starts or instances. A spend limit set in the Claude
  Console is the hard ceiling.
