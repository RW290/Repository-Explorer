"""Orchestrates parser -> summaries -> miner -> merge for a repo URL, on demand.

An analysis runs in two phases. The core phase summarizes the most important
files (see priority.py) and builds the architecture map from them, so a big
repository is usable in a minute or two. The background phase then
summarizes every other file, most important first.

Caches the merged graph to disk per repo. Re-running the full pipeline
costs real LLM and GitHub API calls, billed per token, so repeat requests
for the same repo should hit the cache, not re-mine. A run is long
end-to-end (clone + many batched LLM calls) — callers that expose this over
HTTP should run it as a background job (see jobs.py) rather than blocking
a request on it, since most hosting platforms time out long-lived requests.

The cache is written when the core phase ends, marked `complete: false`,
again about once a minute while the background phase runs, and a last time
when everything is done. A run that stops part way (a restart, a model
error) leaves that partial cache behind, and the next open resumes it.

Summaries are also remembered per file, next to the cache, under a hash of
the prompt that produced them. A later analysis of the same repository, a
forced refresh included, reuses every summary whose file has not changed and
asks the model only about the rest. That memory is saved as a run goes, so a
run that fails keeps what it already paid for.

Every run that reaches the model logs one line when it ends, successful or
not: the repo, the tokens it sent and received, and what that cost.
"""

import json
import logging
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable
from pathlib import Path

from app.architecture import generate_architecture, recompute_backing
from app.imports import RESOLVER_VERSION, build_dependency_graph
from app.errors import PipelineError
from app.llm import DEFAULT_MODEL, LLM_CONCURRENCY, UsageMeter, carry_context, track_usage
from app.merge import merge
from app.miner import run_miner
from app.parser import ParsedNode, clone_repo, discover_files, folder_summary_lines, generate_overview, parse_structure
from app.priority import entry_points, pick_core, rank, score_files, skip_reason
from app.progress import Reporter
from app.summaries import SUMMARY_UNAVAILABLE, SummaryQueue, entry_key, read_entries, summarize_batch

CACHE_DIR = Path(__file__).resolve().parent.parent / ".cache"
CHECKPOINT_SECONDS = 60

logger = logging.getLogger("repo_explorer.analysis")


def _log_usage(repo: str, meter: UsageMeter, seconds: float, outcome: str) -> None:
    logger.info(
        "analysis repo=%s input_tokens=%d output_tokens=%d estimated_cost=%s model_calls=%d seconds=%.0f model=%s outcome=%s",
        repo, meter.input_tokens, meter.output_tokens, meter.cost_text(), meter.calls, seconds, DEFAULT_MODEL, outcome,
    )


def parse_repo_url(repo_url: str) -> tuple[str, str]:
    match = re.search(r"github\.com[:/]([^/]+)/([^/.]+?)(?:\.git)?/?$", repo_url.strip())
    if not match:
        raise ValueError(
            f"{repo_url.strip()!r} doesn't look like a GitHub repository address. Use the "
            "form https://github.com/owner/repository — a link to a specific file, branch, "
            "or pull request won't work, and only GitHub is supported."
        )
    return match.group(1), match.group(2)


def cache_path_for(owner: str, name: str) -> Path:
    return CACHE_DIR / f"{owner}__{name}.json"


def load_cached(repo_url: str) -> dict | None:
    owner, name = parse_repo_url(repo_url)
    path = cache_path_for(owner, name)
    return json.loads(path.read_text()) if path.exists() else None


def is_complete(graph: dict) -> bool:
    return bool(graph.get("complete", True))


def _write_json(path: Path, data: dict) -> None:
    CACHE_DIR.mkdir(exist_ok=True)
    unfinished = path.with_name(path.name + ".tmp")
    unfinished.write_text(json.dumps(data, indent=2))
    unfinished.replace(path)


def _write_cache(cache_path: Path, graph: dict) -> None:
    _write_json(cache_path, graph)


def memo_path_for(owner: str, name: str) -> Path:
    return CACHE_DIR / f"{owner}__{name}.summaries.json"


def _load_memo(path: Path) -> dict[str, dict]:
    """Remembered summaries: file path -> {"key": prompt hash, "summary": text}."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        file: {"key": item["key"], "summary": item["summary"]}
        for file, item in data.items()
        if isinstance(item, dict) and isinstance(item.get("key"), str) and isinstance(item.get("summary"), str)
    }


def ensure_architecture(owner: str, name: str, force: bool = False) -> dict | None:
    cache_path = cache_path_for(owner, name)
    if not cache_path.exists():
        return None
    graph = json.loads(cache_path.read_text())
    if graph.get("architecture") and not force:
        return graph["architecture"]
    architecture = generate_architecture(owner, name, graph)
    if architecture is not None:
        graph["architecture"] = architecture
        cache_path.write_text(json.dumps(graph, indent=2))
    return architecture


def edges_are_stale(graph: dict) -> bool:
    return int(graph.get("resolver_version", 1)) < RESOLVER_VERSION


def refresh_dependencies(repo_url: str, on_stage: Callable[[str], None] | None = None) -> dict:
    owner, name = parse_repo_url(repo_url)
    cache_path = cache_path_for(owner, name)
    graph = json.loads(cache_path.read_text())
    try:
        with tempfile.TemporaryDirectory() as tmp:
            if on_stage:
                on_stage("updating dependency edges (cloning)")
            repo_root = clone_repo(f"https://github.com/{owner}/{name}.git", Path(tmp))
            if on_stage:
                on_stage("updating dependency edges (resolving imports)")
            dependencies = build_dependency_graph(repo_root, discover_files(repo_root))
    except Exception:  # noqa: BLE001 — see docstring: degrade, never fail the open
        return graph

    node_ids = {n["id"] for n in graph["nodes"]}
    for node in graph["nodes"]:
        if node["type"] == "file" and node["id"] in dependencies:
            node["dependencies"] = [d for d in dependencies[node["id"]] if d in node_ids]
    if graph.get("architecture"):
        recompute_backing(graph["architecture"], graph["nodes"])
    graph["resolver_version"] = RESOLVER_VERSION
    cache_path.write_text(json.dumps(graph, indent=2))
    return graph


def run_pipeline(
    repo_url: str,
    force_refresh: bool = False,
    on_stage: Callable[[str], None] | None = None,
    reporter: Reporter | None = None,
) -> dict:
    owner, name = parse_repo_url(repo_url)
    cache_path = cache_path_for(owner, name)

    cached = json.loads(cache_path.read_text()) if cache_path.exists() and not force_refresh else None
    if cached is not None and is_complete(cached):
        return cached

    started = time.monotonic()
    outcome = "failed"
    with track_usage() as meter:
        try:
            if cached is None:
                graph = _analyze(owner, name, cache_path, reporter or Reporter())
            else:
                graph = _resume(owner, name, cache_path, reporter or Reporter())
            outcome = "done" if is_complete(graph) else "incomplete"
            return graph
        finally:
            _log_usage(f"{owner}/{name}", meter, time.monotonic() - started, outcome)


def _analyze(owner: str, name: str, cache_path: Path, reporter: Reporter) -> dict:
    return _run(owner, name, cache_path, reporter, previous=None)


def _resume(owner: str, name: str, cache_path: Path, reporter: Reporter) -> dict:
    return _run(owner, name, cache_path, reporter, previous=json.loads(cache_path.read_text()))


def _nodes_from(graph: dict) -> list[ParsedNode]:
    return [
        ParsedNode(id=n["id"], type=n["type"], parent=n["parent"], dependencies=n["dependencies"], summary=n["summary"])
        for n in graph["nodes"]
    ]


def _run(owner: str, name: str, cache_path: Path, reporter: Reporter, previous: dict | None) -> dict:
    """One analysis, fresh (`previous` is None) or picking up a partial cache.

    Until the core is ready a failure fails the run, as it always has. After
    that the reader already has a usable graph, so a failure only stops the
    background work: the run ends with what it has, marked incomplete.
    """
    canonical_url = f"https://github.com/{owner}/{name}"
    if reporter.queue is None:
        reporter.queue = SummaryQueue()
    queue = reporter.queue
    lock = threading.Lock()
    # Whatever has landed so far. Summary batches, the overview, the map and
    # PR history each write here and re-publish the partial graph, so the
    # viewer shows every piece without waiting for the others.
    state: dict = {
        "extractions": [],
        "overview": (previous or {}).get("overview", ""),
        "architecture": (previous or {}).get("architecture"),
        "history_complete": bool((previous or {}).get("history_complete")),
        "complete": False,
        "core_ready": False,
        "written_at": 0.0,
        "memo_written_at": time.monotonic(),
    }
    memo_path = memo_path_for(owner, name)
    memo = _load_memo(memo_path)
    keys: dict[str, str] = {}
    # A resumed run that had finished PR mining keeps those annotations as
    # they were cached, instead of paying to mine the same PRs again.
    kept = previous if state["history_complete"] else None

    with tempfile.TemporaryDirectory() as tmp:
        if previous is None:
            repo_root, nodes = parse_structure(f"{canonical_url}.git", Path(tmp), reporter)
        else:
            nodes = _nodes_from(previous)
        file_nodes = [n for n in nodes if n.type == "file"]
        by_id = {n.id: n for n in file_nodes}
        core: set[str] = set()
        counts = {"core": 0, "background": 0}

        def snapshot() -> dict:
            graph = merge(nodes, state["extractions"], state["overview"])
            if kept is not None:
                listed = {n["id"]: n["annotations"] for n in kept["nodes"]}
                graph["annotations"] = kept["annotations"]
                for node in graph["nodes"]:
                    node["annotations"] = listed.get(node["id"], [])
            graph["repo_url"] = canonical_url
            graph["resolver_version"] = RESOLVER_VERSION
            graph["architecture"] = state["architecture"]
            graph["complete"] = state["complete"]
            graph["history_complete"] = state["history_complete"]
            return graph

        def republish() -> None:
            reporter.publish(snapshot())

        def checkpoint(force: bool = False) -> None:
            now = time.monotonic()
            if force or now - state["memo_written_at"] >= CHECKPOINT_SECONDS:
                _write_json(memo_path, memo)
                state["memo_written_at"] = now
            if state["core_ready"] and (force or now - state["written_at"] >= CHECKPOINT_SECONDS):
                _write_cache(cache_path, snapshot())
                state["written_at"] = time.monotonic()

        def apply_summaries(batch: dict[str, str]) -> None:
            with lock:
                for path, summary in batch.items():
                    if path in by_id:
                        by_id[path].summary = summary
                republish()
                checkpoint()

        def work() -> None:
            try:
                while (job := queue.next_batch()) is not None:
                    tier, batch = job
                    result = summarize_batch(tier, batch)
                    with lock:
                        for path, summary in result.items():
                            if summary != SUMMARY_UNAVAILABLE:
                                memo[path] = {"key": keys[path], "summary": summary}
                    apply_summaries(result)
                    with lock:
                        counts["core"] += len(core & result.keys())
                        counts["background"] += len(result.keys() - core)
                        reporter.advance("core", counts["core"])
                        reporter.advance("background", counts["background"])
                    names = [Path(path).name for path in result][:4]
                    more = len(result) - len(names)
                    reporter.event("summarized " + ", ".join(names) + (f" +{more} more" if more > 0 else ""), kind="summary")
                    queue.finished(result)
            except Exception as e:  # noqa: BLE001 — handed to the main thread through the queue
                queue.stop(e)

        def overview_stage() -> None:
            text = generate_overview(repo_root, owner, name, folder_summary_lines(nodes), reporter)
            with lock:
                state["overview"] = text
                republish()

        def history_stage() -> None:
            found = run_miner(owner, name, set(by_id), reporter)
            with lock:
                state["extractions"] = found
                state["history_complete"] = True
                republish()
                checkpoint(force=True)

        republish()
        pool = ThreadPoolExecutor(max_workers=LLM_CONCURRENCY + 2)
        history = None
        files_done = False
        try:
            if previous is not None:
                # A partial cache is only ever written once the core is ready.
                state["core_ready"] = True
                reporter.set_phase("core_ready")
                reporter.start("clone")
                repo_root = clone_repo(f"{canonical_url}.git", Path(tmp))
                reporter.finish("clone")
                reporter.finish("imports", "kept from the earlier run")

            templated, entries = read_entries(repo_root, [n for n in file_nodes if not n.summary])
            keys.update({path: entry_key(tier, entry) for path, (tier, entry) in entries.items()})
            remembered = {path: memo[path]["summary"] for path in entries if memo.get(path, {}).get("key") == keys[path]}
            for path in remembered:
                del entries[path]
            scores = score_files(file_nodes, entry_points(repo_root, set(by_id)))
            ranked = [path for path in rank(scores) if path in entries]
            if previous is None:
                core.update(pick_core(ranked, scores, {n.id: n.parent for n in file_nodes}))
            ordered = [path for path in ranked if path in core] + [path for path in ranked if path not in core]
            if templated:
                apply_summaries(templated)
                skipped = sum(1 for path in templated if skip_reason(path) is not None)
                if skipped:
                    reporter.event(f"{skipped} test, fixture and docs files are shown but not summarized")
                if len(templated) > skipped:
                    reporter.event(f"{len(templated) - skipped} boilerplate/empty files summarized without the model")
            if remembered:
                apply_summaries(remembered)
                reporter.event(f"{len(remembered)} unchanged files kept their summaries from the last analysis")

            if previous is None:
                reporter.start("core", total=len(core))
            else:
                reporter.finish("core", "kept from the earlier run")
            queue.load([entries[path] for path in ordered], core)
            if state["overview"]:
                reporter.finish("overview", "kept from the earlier run")
                overview_ready = None
            else:
                overview_ready = pool.submit(carry_context(overview_stage))
            workers = [pool.submit(carry_context(work)) for _ in range(LLM_CONCURRENCY)]

            queue.core_done.wait()
            if queue.error is not None:
                raise queue.error
            if overview_ready is not None:
                overview_ready.result()
            if previous is None:
                reporter.finish("core", f"{len(core)} files")
            if state["architecture"] is None:
                # Built from the core summaries, without waiting for PR mining
                # or the background files. Best-effort (None on failure).
                with lock:
                    so_far = snapshot()
                reporter.start("map")
                architecture = generate_architecture(owner, name, so_far, on_stage=reporter.note)
                reporter.finish("map", None if architecture else "skipped (no usable map)")
            else:
                architecture = state["architecture"]
                reporter.finish("map", "kept from the earlier run")
            with lock:
                state["architecture"] = architecture
                state["core_ready"] = True
                reporter.set_phase("core_ready")
                reporter.start("background", total=len(entries) - len(core))
                reporter.advance("background", counts["background"])
                republish()
                checkpoint(force=True)
            reporter.event("core files and the map are ready; the rest fills in behind")

            # PR mining starts only now, so the core phase has every model
            # slot to itself. Its annotations are merged in when they land.
            if state["history_complete"]:
                reporter.finish("history", "kept from the earlier run")
                history = None
            else:
                history = pool.submit(carry_context(history_stage))
            for worker in workers:
                worker.result()
            if queue.error is not None:
                raise queue.error
            reporter.finish("background", f"{len(entries) - len(core)} files")
            files_done = True
            if history is not None:
                history.result()
            state["complete"] = True
        except Exception as e:
            queue.stop(e)
            if not state["core_ready"]:
                raise
            logger.warning("background work for %s/%s stopped early: %s", owner, name, e.__class__.__name__)
            reason = str(e) if isinstance(e, PipelineError) else "an unexpected error"
            if files_done:
                # Every file is summarized; only the pull request history is missing.
                reporter.finish("history", "could not be read", status="skipped")
                reporter.event(f"pull request history could not be read ({reason}); open the repository again to retry", kind="error")
            else:
                reporter.finish("background", "stopped early", status="skipped")
                reporter.event(f"background work stopped early ({reason}); open the repository again to resume", kind="error")
        finally:
            pool.shutdown(wait=True)
            _write_json(memo_path, {path: item for path, item in memo.items() if path in by_id})

    graph = snapshot()
    reporter.publish(graph)
    _write_cache(cache_path, graph)
    reporter.set_phase("done")
    return graph
