"""In-memory background job tracking for pipeline runs.

The pipeline takes minutes (clone + many LLM calls), and
most hosting platforms time out a request well before that — so a deployed
instance must kick the run off in a background thread and let the client
poll for status, rather than blocking one HTTP request on the whole thing.

State is process-local (a plain dict), which is fine for a single instance;
it does not survive a restart or scale past one process. That's an
acceptable tradeoff — the finished result is what gets cached to disk
(see pipeline.py), not the job's in-memory status.
"""

import threading
import time
import uuid
from dataclasses import dataclass, field

from app import limits
from app.errors import PipelineError
from app.llm import track_usage
from app.pipeline import parse_repo_url, refresh_dependencies, run_pipeline
from app.progress import Reporter
from app.summaries import SummaryQueue

Status = str  # "pending" | "running" | "done" | "error"


@dataclass
class Job:
    id: str
    repo_url: str
    status: Status = "pending"
    result: dict | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    # Live stage tracker + partial graph, written by the pipeline thread and
    # read by polls (see progress.py).
    reporter: Reporter = field(default_factory=Reporter)

    @property
    def stage(self) -> str:
        return self.reporter.text


_jobs: dict[str, Job] = {}
_lock = threading.Lock()


def start_job(
    repo_url: str, force_refresh: bool = False, refresh_edges_only: bool = False, counted: bool = False
) -> Job:
    """`counted` says the caller took a daily analysis slot for this job. The
    slot is handed back if the run fails before making a single model call
    (a repository that doesn't exist, a clone that fails), since that run
    cost nothing."""
    job = Job(id=str(uuid.uuid4()), repo_url=repo_url)
    job.reporter.queue = SummaryQueue()
    with _lock:
        _jobs[job.id] = job

    def run() -> None:
        job.status = "running"
        with track_usage() as meter:
            try:
                if refresh_edges_only:
                    job.result = refresh_dependencies(repo_url, on_stage=job.reporter.note)
                else:
                    job.result = run_pipeline(repo_url, force_refresh=force_refresh, reporter=job.reporter)
                job.status = "done"
            except Exception as e:
                if counted and meter.calls == 0:
                    limits.release(limits.ANALYSIS)
                job.error = _friendly_error(e)
                job.status = "error"

    threading.Thread(target=run, daemon=True).start()
    return job


def _friendly_error(e: Exception) -> str:
    if isinstance(e, PipelineError):
        return str(e)
    detail = str(e).splitlines()[0][:200] if str(e) else e.__class__.__name__
    return (
        "Something went wrong inside this tool while analyzing that repository — "
        f"this is a bug, not something you did. Technical detail: {detail}"
    )


def get_job(job_id: str) -> Job | None:
    return _jobs.get(job_id)


def _same_repo(a: str, b: str) -> bool:
    try:
        return [part.lower() for part in parse_repo_url(a)] == [part.lower() for part in parse_repo_url(b)]
    except ValueError:
        return False


def active_job(repo_url: str) -> Job | None:
    """The job already working on this repository, if there is one. A second
    open joins it instead of starting the same analysis again."""
    with _lock:
        jobs = list(_jobs.values())
    return next((job for job in jobs if job.status in ("pending", "running") and _same_repo(job.repo_url, repo_url)), None)
