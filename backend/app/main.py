"""API server for the repo breakdown viewer.

GET /api/graph with no query params serves the fixture demo: a hand-written
graph that needs no network, credentials or model calls.

Analyzing a real repo is async: POST /api/analyze starts the pipeline in a
background job (or returns the cached result immediately if there is one)
and GET /api/analyze/{job_id} polls for its status. This exists because the
full pipeline takes minutes — a hosting platform's request/proxy timeout
would kill a synchronous call long before it finished.
"""

import logging
import os
import time
import uuid
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# Local dev reads secrets from the repo-root .env; a no-op if the file
# doesn't exist (a deployed instance gets its secrets injected directly
# into the process environment instead, e.g. Replit Secrets). Loaded before
# the app modules are imported, because some read their settings on import.
# backend/.env is read too, and the repo-root file wins where both set a name.
load_dotenv(Path(__file__).resolve().parent.parent.parent / ".env")
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from app import github_client, limits, rationale_store  # noqa: E402
from app.errors import PipelineError  # noqa: E402
from app.explain import (
    DEFAULT_FILE_QUESTION,
    DEFAULT_PROJECT_QUESTION,
    DEFAULT_QUESTION,
    explain_architecture,
    explain_file,
    explain_project,
    explain_selection,
)
from app.jobs import active_job, get_job, start_job
from app.llm import track_usage
from app.models import Architecture, ArchitectureRationale, FileRationale, Graph, LineRationale, ProjectRationale, SymbolExplainer
from app.pipeline import edges_are_stale, ensure_architecture, is_complete, load_cached, parse_repo_url, run_pipeline
from app.symbols import explain_symbols, extract_symbols

# Generous cap on what gets sent to the browser for one file — this is about
# rendering cost in the viewer, not the GitHub API limit (github_client
# already can't fetch past ~1MB via the raw contents API).
MAX_FILE_CHARS_FOR_VIEWER = 200_000

# The per-analysis usage line (see pipeline.py) is logged at INFO, which the
# root logger drops unless something configures it.
logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s: %(message)s")
# The HTTP client logs every request at INFO, which would bury that line.
logging.getLogger("httpx2").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"
FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"

app = FastAPI(title="repo-explorer backend")

_default_origins = "http://localhost:5173"
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.environ.get("CORS_ORIGINS", _default_origins).split(","),
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


class AnalyzeRequest(BaseModel):
    repo_url: str
    force_refresh: bool = False


class AnalysisStatus(BaseModel):
    job_id: str | None = None
    status: str
    stage: str = ""
    # "core" while the most important files are being summarized,
    # "core_ready" once they and the architecture map are in the graph and
    # the remaining files are filling in behind, "done" at the end.
    phase: str = ""
    # While status is "running" this is the *partial* graph — structure first,
    # summaries filling in — and `partial` says so. Omitted from a poll when
    # the client already has the current version (see `have` below).
    graph: Graph | None = None
    partial: bool = False
    # Stage tracker, event feed and the partial graph's version.
    progress: dict | None = None
    error: str | None = None


class PrioritizeRequest(BaseModel):
    path: str


class PrioritizeResponse(BaseModel):
    # True when the file was still waiting and is now next in line.
    queued: bool


class FileContentResponse(BaseModel):
    path: str
    content: str
    truncated: bool


class ExplainRequest(BaseModel):
    path: str
    start_line: int
    end_line: int
    question: str | None = None
    # The exact substring highlighted in the viewer. Optional: a caller that
    # only knows a line range still works, it just asks about whole lines.
    selected_text: str | None = None


class FileExplainRequest(BaseModel):
    path: str
    question: str | None = None


class ProjectExplainRequest(BaseModel):
    question: str | None = None


class ArchitectureExplainRequest(BaseModel):
    question: str | None = None
    # What the reader has selected on the map, so "explain this section" has
    # a referent. Omitted for a question about the map as a whole.
    focus_kind: Literal["group", "node"] | None = None
    focus_id: str | None = None


class SymbolExplainRequest(BaseModel):
    path: str
    force_refresh: bool = False


class ArchitectureRequest(BaseModel):
    force_refresh: bool = False


class ArchitectureResponse(BaseModel):
    architecture: Architecture | None


def _reserve(kind: str) -> None:
    """Take a slot from a daily cap, or answer 429 with its message."""
    try:
        limits.reserve(kind)
    except PipelineError as e:
        raise HTTPException(status_code=e.http_status, detail=str(e))


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/")
def serve_frontend() -> FileResponse:
    index = FRONTEND_DIST / "index.html"
    if not index.is_file():
        raise HTTPException(status_code=404, detail="Frontend build not found")
    return FileResponse(index)


@app.get("/api/graph", response_model=Graph)
def get_graph(repo_url: str | None = Query(default=None)) -> Graph:
    if repo_url is None:
        data = (FIXTURES_DIR / "sample_graph.json").read_text()
        return Graph.model_validate_json(data)
    try:
        cached = load_cached(repo_url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if cached is not None:
        return Graph.model_validate(cached)
    # No cached graph: this runs the full pipeline, so it takes an analysis
    # slot exactly as POST /api/analyze does.
    _reserve(limits.ANALYSIS)
    with track_usage() as meter:
        try:
            graph = run_pipeline(repo_url)
        except PipelineError as e:
            if meter.calls == 0:
                limits.release(limits.ANALYSIS)
            raise HTTPException(status_code=e.http_status, detail=str(e))
        except Exception:
            if meter.calls == 0:
                limits.release(limits.ANALYSIS)
            raise
    return Graph.model_validate(graph)


@app.post("/api/analyze", response_model=AnalysisStatus)
def start_analysis(payload: AnalyzeRequest) -> AnalysisStatus:
    try:
        parse_repo_url(payload.repo_url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    running = active_job(payload.repo_url)
    if running is not None:
        return AnalysisStatus(job_id=running.id, status=running.status, stage=running.stage)

    if not payload.force_refresh:
        cached = load_cached(payload.repo_url)
        if cached is not None and edges_are_stale(cached):
            # Analyzed under an older import resolver (e.g. Python-only):
            # re-resolve edges in the background — no LLM, a few seconds —
            # rather than serving a graph that's missing arrows it could have.
            job = start_job(payload.repo_url, refresh_edges_only=True)
            return AnalysisStatus(job_id=job.id, status=job.status, stage="updating dependency edges")
        if cached is not None and not is_complete(cached):
            # An earlier run stopped part way (a restart, a model error). The
            # job opens on what was cached and summarizes the files still
            # missing. It finishes an analysis that was already counted.
            job = start_job(payload.repo_url)
            return AnalysisStatus(job_id=job.id, status=job.status, stage=job.stage)
        if cached is not None:
            return AnalysisStatus(status="done", graph=Graph.model_validate(cached))

    # From here the full pipeline runs, with model calls: a repo with no
    # cached graph, or a forced refresh. The returns above start no new
    # analysis and are not counted.
    _reserve(limits.ANALYSIS)
    job = start_job(payload.repo_url, force_refresh=payload.force_refresh, counted=True)
    return AnalysisStatus(job_id=job.id, status=job.status, stage=job.stage)


@app.get("/api/analyze/{job_id}", response_model=AnalysisStatus)
def get_analysis(job_id: str, have: int = Query(default=0)) -> AnalysisStatus:
    job = get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="No job with that id")
    progress = job.reporter.snapshot()
    if job.result is not None:
        return AnalysisStatus(
            job_id=job.id,
            status=job.status,
            stage=job.stage,
            phase=progress["phase"],
            graph=Graph.model_validate(job.result),
            progress=progress,
            error=job.error,
        )
    partial = job.reporter.partial() if progress["partial_version"] != have else None
    return AnalysisStatus(
        job_id=job.id,
        status=job.status,
        stage=job.stage,
        phase=progress["phase"],
        graph=Graph.model_validate(partial) if partial is not None else None,
        partial=partial is not None,
        progress=progress,
        error=job.error,
    )


@app.post("/api/analyze/{job_id}/prioritize", response_model=PrioritizeResponse)
def prioritize_file(job_id: str, payload: PrioritizeRequest) -> PrioritizeResponse:
    """The reader opened a file that has no summary yet: summarize it next."""
    job = get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="No job with that id")
    queue = job.reporter.queue
    return PrioritizeResponse(queued=queue.prioritize(payload.path) if queue is not None else False)


@app.get("/api/repos/{owner}/{name}/file", response_model=FileContentResponse)
def get_file_content(owner: str, name: str, path: str = Query(...)) -> FileContentResponse:
    try:
        content = github_client.file_contents(owner, name, path)
    except PipelineError as e:
        raise HTTPException(status_code=e.http_status, detail=str(e))
    truncated = len(content) > MAX_FILE_CHARS_FOR_VIEWER
    return FileContentResponse(path=path, content=content[:MAX_FILE_CHARS_FOR_VIEWER], truncated=truncated)


@app.post("/api/repos/{owner}/{name}/architecture", response_model=ArchitectureResponse)
def build_architecture(owner: str, name: str, payload: ArchitectureRequest) -> ArchitectureResponse:
    cached = load_cached(f"https://github.com/{owner}/{name}")
    if cached is None:
        raise HTTPException(status_code=404, detail="This repository hasn't been analyzed yet.")
    # A stored map is returned as it is. Building one is a model call.
    if payload.force_refresh or not cached.get("architecture"):
        _reserve(limits.QUESTION)
    try:
        architecture = ensure_architecture(owner, name, force=payload.force_refresh)
    except PipelineError as e:
        raise HTTPException(status_code=e.http_status, detail=str(e))
    return ArchitectureResponse(architecture=architecture)


@app.get("/api/repos/{owner}/{name}/rationales", response_model=list[LineRationale])
def get_rationales(owner: str, name: str, path: str = Query(...)) -> list[dict]:
    return rationale_store.load_rationales(owner, name, path)


@app.post("/api/repos/{owner}/{name}/rationales", response_model=LineRationale)
def create_rationale(owner: str, name: str, payload: ExplainRequest) -> dict:
    if payload.start_line < 1 or payload.end_line < payload.start_line:
        raise HTTPException(status_code=400, detail="Invalid line range.")

    try:
        content = github_client.file_contents(owner, name, payload.path)
    except PipelineError as e:
        raise HTTPException(status_code=e.http_status, detail=str(e))

    lines = content.splitlines()
    if payload.end_line > len(lines):
        raise HTTPException(
            status_code=400, detail=f"{payload.path} only has {len(lines)} lines, not {payload.end_line}."
        )

    file_summary = None
    file_dependencies = None
    cached = load_cached(f"https://github.com/{owner}/{name}")
    if cached is not None:
        node = next((n for n in cached["nodes"] if n["id"] == payload.path), None)
        file_summary = node.get("summary") if node else None
        file_dependencies = node.get("dependencies") if node else None

    _reserve(limits.QUESTION)
    try:
        answer = explain_selection(
            payload.path,
            content,
            payload.start_line,
            payload.end_line,
            payload.question,
            file_summary,
            file_dependencies,
            payload.selected_text,
        )
    except PipelineError as e:
        raise HTTPException(status_code=e.http_status, detail=str(e))

    entry = {
        "id": str(uuid.uuid4()),
        "path": payload.path,
        "start_line": payload.start_line,
        "end_line": payload.end_line,
        "selected_text": payload.selected_text
        or "\n".join(lines[payload.start_line - 1 : payload.end_line]),
        "question": payload.question or DEFAULT_QUESTION,
        "answer": answer,
        "created_at": time.time(),
    }
    rationale_store.add_rationale(owner, name, entry)
    return entry


@app.get("/api/repos/{owner}/{name}/architecture-rationales", response_model=list[ArchitectureRationale])
def get_architecture_rationales(owner: str, name: str) -> list[dict]:
    return rationale_store.load_architecture_rationales(owner, name)


@app.post("/api/repos/{owner}/{name}/architecture-rationales", response_model=ArchitectureRationale)
def create_architecture_rationale(owner: str, name: str, payload: ArchitectureExplainRequest) -> dict:
    cached = load_cached(f"https://github.com/{owner}/{name}")
    if cached is None:
        raise HTTPException(status_code=404, detail="This repository hasn't been analyzed yet.")
    if not cached.get("architecture"):
        raise HTTPException(status_code=409, detail="This repository has no architecture map yet, so there's nothing to ask about.")

    _reserve(limits.QUESTION)
    try:
        question, answer, focus_label = explain_architecture(
            owner, name, cached, payload.question, payload.focus_kind, payload.focus_id
        )
    except PipelineError as e:
        raise HTTPException(status_code=e.http_status, detail=str(e))

    entry = {
        "id": str(uuid.uuid4()),
        "question": question,
        "answer": answer,
        "focus_kind": payload.focus_kind if focus_label else None,
        "focus_id": payload.focus_id if focus_label else None,
        "focus_label": focus_label,
        "created_at": time.time(),
    }
    rationale_store.add_architecture_rationale(owner, name, entry)
    return entry


@app.post("/api/repos/{owner}/{name}/symbol-explainers", response_model=list[SymbolExplainer])
def ensure_symbol_explainers(owner: str, name: str, payload: SymbolExplainRequest) -> list[dict]:
    if not payload.force_refresh:
        cached = rationale_store.load_symbol_explainers(owner, name, payload.path)
        if cached:
            return cached

    try:
        content = github_client.file_contents(owner, name, payload.path)
    except PipelineError as e:
        raise HTTPException(status_code=e.http_status, detail=str(e))

    file_summary = None
    graph = load_cached(f"https://github.com/{owner}/{name}")
    if graph is not None:
        node = next((n for n in graph["nodes"] if n["id"] == payload.path), None)
        file_summary = node.get("summary") if node else None

    # A file with nothing to explain (no functions or classes, or a language
    # without explainers) makes no model call and takes no slot.
    if not extract_symbols(payload.path, content):
        return []
    _reserve(limits.QUESTION)
    try:
        explained = explain_symbols(payload.path, content, file_summary)
    except PipelineError as e:
        raise HTTPException(status_code=e.http_status, detail=str(e))

    now = time.time()
    entries = [{"id": str(uuid.uuid4()), "created_at": now, **item} for item in explained]
    rationale_store.replace_symbol_explainers(owner, name, payload.path, entries)
    return entries


@app.get("/api/repos/{owner}/{name}/file-rationales", response_model=list[FileRationale])
def get_file_rationales(owner: str, name: str, path: str = Query(...)) -> list[dict]:
    return rationale_store.load_file_rationales(owner, name, path)


@app.post("/api/repos/{owner}/{name}/file-rationales", response_model=FileRationale)
def create_file_rationale(owner: str, name: str, payload: FileExplainRequest) -> dict:
    cached = load_cached(f"https://github.com/{owner}/{name}")
    if cached is None:
        raise HTTPException(status_code=404, detail="This repository hasn't been analyzed yet.")

    node = next((n for n in cached["nodes"] if n["id"] == payload.path), None)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No file {payload.path!r} found in this repo's analysis.")

    dependents = [n["id"] for n in cached["nodes"] if payload.path in n.get("dependencies", [])]

    _reserve(limits.QUESTION)
    try:
        answer = explain_file(
            payload.path, node.get("summary", ""), node.get("dependencies", []), dependents, payload.question
        )
    except PipelineError as e:
        raise HTTPException(status_code=e.http_status, detail=str(e))

    entry = {
        "id": str(uuid.uuid4()),
        "path": payload.path,
        "question": payload.question or DEFAULT_FILE_QUESTION,
        "answer": answer,
        "created_at": time.time(),
    }
    rationale_store.add_file_rationale(owner, name, entry)
    return entry


@app.get("/api/repos/{owner}/{name}/project-rationales", response_model=list[ProjectRationale])
def get_project_rationales(owner: str, name: str) -> list[dict]:
    return rationale_store.load_project_rationales(owner, name)


@app.post("/api/repos/{owner}/{name}/project-rationales", response_model=ProjectRationale)
def create_project_rationale(owner: str, name: str, payload: ProjectExplainRequest) -> dict:
    cached = load_cached(f"https://github.com/{owner}/{name}")
    if cached is None:
        raise HTTPException(status_code=404, detail="This repository hasn't been analyzed yet.")

    _reserve(limits.QUESTION)
    try:
        answer = explain_project(owner, name, cached.get("overview") or "", payload.question)
    except PipelineError as e:
        raise HTTPException(status_code=e.http_status, detail=str(e))

    entry = {
        "id": str(uuid.uuid4()),
        "question": payload.question or DEFAULT_PROJECT_QUESTION,
        "answer": answer,
        "created_at": time.time(),
    }
    rationale_store.add_project_rationale(owner, name, entry)
    return entry


@app.get("/{frontend_path:path}")
def serve_frontend_assets(frontend_path: str) -> FileResponse:
    requested = (FRONTEND_DIST / frontend_path).resolve()
    dist_root = FRONTEND_DIST.resolve()
    if requested.is_relative_to(dist_root) and requested.is_file():
        return FileResponse(requested)

    index = FRONTEND_DIST / "index.html"
    if index.is_file():
        return FileResponse(index)
    raise HTTPException(status_code=404, detail="Frontend build not found")
