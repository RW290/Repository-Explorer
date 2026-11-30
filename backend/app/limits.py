"""Daily caps on the requests that cost money.

Two counters, each with its own limit: new analyses (a full pipeline run,
dozens of model calls) and questions (one model call each: an "ask why"
answer, a file's function explainers, an architecture map built on request).
Both reset at midnight US Eastern time.

The counts live in one small JSON file beside the analysis cache. A reserve
is a read-modify-write of that file under two locks: a thread lock, because
request handlers run on a thread pool, and an advisory file lock, because
more than one process can share the directory. That makes "check the count,
then take a slot" one indivisible step, so two requests arriving together
cannot both take the last slot. The file is replaced atomically (written to
a temporary file, then renamed), so a crash mid-write leaves the previous
count rather than a torn one.

The counts are also mirrored in memory, and the larger of the two wins. A
directory that cannot be written to, or a file deleted underneath a running
process, therefore cannot lower a count.

What this cannot do: outlive the disk it is written to, or be seen by a
process on another machine. See the README's limitations for what that means
on the hosted deployment.
"""

import json
import logging
import os
import tempfile
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from app.errors import DailyCapError

try:  # Unix only; elsewhere the thread lock alone guards the file.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger("repo_explorer.limits")

COUNTER_PATH = Path(__file__).resolve().parent.parent / ".cache" / "usage_counters.json"

ANALYSIS = "analysis"
QUESTION = "question"

_SETTINGS = {
    # kind: (environment variable, default, message when the cap is reached)
    ANALYSIS: (
        "DAILY_ANALYSIS_CAP",
        20,
        "The daily limit for new analyses has been reached. Repositories that were already "
        "analyzed still open. New analyses are available again tomorrow.",
    ),
    QUESTION: (
        "DAILY_QUESTION_CAP",
        300,
        "The daily limit for new questions and explanations has been reached. Answers that were "
        "already saved still open. New ones are available again tomorrow.",
    ),
}

_thread_lock = threading.Lock()
_memory: dict = {"date": "", "counts": {}}


def cap_for(kind: str) -> int:
    variable, default, _ = _SETTINGS[kind]
    try:
        return max(0, int(os.environ.get(variable, default)))
    except ValueError:
        logger.warning("%s is not a whole number; using the default of %d", variable, default)
        return default


def _eastern_offset(utc: datetime) -> timedelta:
    """US Eastern's offset from UTC by the rule in force since 2007: daylight
    time from 2:00 on the second Sunday of March to 2:00 on the first Sunday
    of November. Used only where the system has no time zone database."""

    def nth_sunday(year: int, month: int, n: int) -> date:
        first = date(year, month, 1)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))

    start = datetime.combine(nth_sunday(utc.year, 3, 2), datetime.min.time(), timezone.utc) + timedelta(hours=7)
    end = datetime.combine(nth_sunday(utc.year, 11, 1), datetime.min.time(), timezone.utc) + timedelta(hours=6)
    return timedelta(hours=-4 if start <= utc < end else -5)


def eastern_date(now: datetime | None = None) -> str:
    """Today's date in US Eastern time, the day the counters belong to."""
    utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        from zoneinfo import ZoneInfo

        return utc.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    except Exception:  # noqa: BLE001 — no tz database on this system
        return (utc + _eastern_offset(utc)).date().isoformat()


@contextmanager
def _file_lock():
    if fcntl is None:
        yield
        return
    try:
        COUNTER_PATH.parent.mkdir(parents=True, exist_ok=True)
        handle = open(COUNTER_PATH.with_suffix(".lock"), "a+")
    except OSError:
        yield
        return
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            handle.close()


def _read_file() -> dict:
    try:
        data = json.loads(COUNTER_PATH.read_text())
        counts = {str(k): int(v) for k, v in data["counts"].items()}
        return {"date": str(data["date"]), "counts": counts}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"date": "", "counts": {}}


def _write_file(state: dict) -> None:
    try:
        COUNTER_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(dir=COUNTER_PATH.parent, prefix=COUNTER_PATH.name, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(state, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, COUNTER_PATH)
        except BaseException:
            Path(temp_name).unlink(missing_ok=True)
            raise
    except OSError as e:
        # The in-memory count still holds for this process.
        logger.warning("could not save the daily counters to %s: %s", COUNTER_PATH, e)


def _today_counts(today: str) -> dict[str, int]:
    """Counts for `today`: the larger of what is on disk and what this
    process remembers. Anything dated another day is discarded."""
    on_disk = _read_file()
    counts: dict[str, int] = {}
    for source in (on_disk, _memory):
        if source["date"] == today:
            for kind, value in source["counts"].items():
                counts[kind] = max(counts.get(kind, 0), value)
    return counts


def _store(today: str, counts: dict[str, int]) -> None:
    _memory["date"] = today
    _memory["counts"] = dict(counts)
    _write_file({"date": today, "counts": counts})


def reserve(kind: str, now: datetime | None = None) -> None:
    """Take one of today's slots for `kind`, or raise DailyCapError if none
    are left. Checking and taking happen under the locks as one step."""
    _, _, message = _SETTINGS[kind]
    today = eastern_date(now)
    with _thread_lock, _file_lock():
        counts = _today_counts(today)
        if counts.get(kind, 0) >= cap_for(kind):
            raise DailyCapError(message)
        counts[kind] = counts.get(kind, 0) + 1
        _store(today, counts)


def release(kind: str, now: datetime | None = None) -> None:
    """Give back a slot taken by reserve, for a request that turned out to
    cost nothing (it failed before any model call was made)."""
    today = eastern_date(now)
    with _thread_lock, _file_lock():
        counts = _today_counts(today)
        if counts.get(kind, 0) > 0:
            counts[kind] -= 1
            _store(today, counts)


def used(kind: str, now: datetime | None = None) -> int:
    today = eastern_date(now)
    with _thread_lock, _file_lock():
        return _today_counts(today).get(kind, 0)
