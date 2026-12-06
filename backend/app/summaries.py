"""File summaries: what the model is asked to write, and in what order.

The slow part of an analysis, and what makes it slow is *output*: a reasoning
model generates tokens serially, so cost tracks how much it is asked to
write, not how much it reads. Every choice below is about writing less, in
fewer calls, in the order that matters most:

- Tiers. A source file earns a paragraph about its design. A README, a YAML
  workflow, a generated file or a source file of a few lines earns a sentence
  or two. A LICENSE or an empty `__init__.py` earns no LLM call at all — a
  template says all there is to say. Tests, test fixtures and docs pages get
  a fixed line too: they are shown, never summarized (see priority.py). In a
  large repository that is close to half the files.
- Nothing is asked twice. A summary is remembered under a hash of the exact
  prompt text that produced it, so a later analysis only pays for the files
  whose text (or whose prompt) changed.
- Size-budgeted batches rather than a fixed six files: many small files
  share a call, so per-call overhead (the framing, the model's warm-up
  reasoning) is paid fewer times.
- One queue, most important files first (see priority.py). Workers pull the
  next batch from it, so a file the reader opens can be moved to the front
  while the run is going.
"""

import hashlib
import json
import re
import threading
from collections.abc import Iterable
from itertools import chain
from pathlib import Path

from app.audience import AUDIENCE_FRAMING
from app.imports import resolver_for
from app.llm import call_llm, call_with_retry, split_to_fit
from app.parser import ParsedNode
from app.priority import is_low_priority, skip_reason

# One file waiting for a summary: (path, text, the files it imports).
Entry = tuple[str, str, list[str]]

REMEMBERED_REQUESTS = 20

SUMMARY_TIERS = {
    # tier: (max input chars per file, max files per batch, input budget per batch)
    "source": (3000, 8, 16_000),
    "brief": (1_200, 16, 12_000),
}
_BOILERPLATE_NAMES = {
    "license": "The project's license text.",
    "license.md": "The project's license text.",
    "license.txt": "The project's license text.",
    "copying": "The project's license text.",
    "notice": "Attribution and copyright notices required by the license.",
    ".gitignore": "Paths git should not track (build output, caches, local environment files).",
    ".gitattributes": "Per-path git attributes such as line-ending and diff handling.",
    ".editorconfig": "Editor-agnostic formatting defaults (indentation, line endings) for contributors.",
    ".nojekyll": "Empty marker telling GitHub Pages not to run Jekyll on this directory.",
    "py.typed": "Empty PEP 561 marker declaring that this package ships type information.",
    ".dockerignore": "Paths excluded from the Docker build context.",
    ".npmrc": "npm client configuration for this project.",
    ".prettierignore": "Paths the Prettier formatter should skip.",
    ".eslintignore": "Paths the ESLint linter should skip.",
}
_MIN_MEANINGFUL_CHARS = 40
SKIPPED_SUMMARIES = {
    "test": "Test file. Tests are shown but not summarized, to keep an analysis fast.",
    "fixture": "Test fixture or mock data. Shown but not summarized.",
    "docs": "Documentation page. Shown but not summarized; open the file to read it.",
}
SUMMARY_UNAVAILABLE = "Summary unavailable (the model's response for this file could not be parsed)."


def _templated_summary(path: str, text: str) -> str | None:
    name = Path(path).name.lower()
    if name in _BOILERPLATE_NAMES:
        return _BOILERPLATE_NAMES[name]
    if len("".join(text.split())) < _MIN_MEANINGFUL_CHARS:
        if name == "__init__.py":
            return "Empty package marker: makes this directory importable as a Python package and nothing more."
        return "Effectively empty file (a placeholder or marker); there is no content to summarize."
    return SKIPPED_SUMMARIES.get(skip_reason(path))


def _tier(path: str, text: str) -> str:
    if resolver_for(path) is None or is_low_priority(path):
        return "brief"
    # A source file short enough to be read whole at the brief limit.
    return "brief" if len(text) <= SUMMARY_TIERS["brief"][0] else "source"


def entry_key(tier: str, entry: Entry) -> str:
    """The hash of the prompt this file would be sent in on its own."""
    return hashlib.sha256(_summary_prompt([entry], tier).encode("utf-8")).hexdigest()


def _summary_prompt(batch: list[tuple[str, str, list[str]]], tier: str = "source") -> str:
    limit = SUMMARY_TIERS[tier][0]
    files_text = "\n\n".join(
        f"### {path}\n"
        + (f"Depends on (imports): {', '.join(deps)}\n" if deps else "")
        + f"```\n{content[:limit]}\n```"
        for path, content, deps in batch
    )
    if tier == "brief":
        ask = (
            "For each file below, write a summary of its role in the project in ONE or TWO "
            "sentences. These are supporting or very short files (configuration, data, templates, "
            "examples, generated code, small modules): say what the file is for and anything about "
            "it a newcomer would not guess, and stop."
        )
        guidance = ""
    else:
        ask = "For each file below, write a one-paragraph summary of its role in the codebase."
        guidance = """
Where a file's dependencies are listed, use them to ground *why* this file
is scoped the way it is — what responsibility it holds itself versus what
it delegates to the files it depends on. That's more valuable than a plain
restatement of the code.
"""
    return f"""{ask}

{AUDIENCE_FRAMING}
{guidance}
Return ONLY a JSON array of objects with "path" and "summary" fields, one per
file, no other text.

Files:
{files_text}
"""


def _parse_summaries(raw: str) -> dict[str, str] | None:
    cleaned = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    for candidate in (cleaned, cleaned[cleaned.find("[") : cleaned.rfind("]") + 1] if "[" in cleaned else ""):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(data, list):
            return {
                str(item["path"]): str(item["summary"])
                for item in data
                if isinstance(item, dict) and item.get("path") and item.get("summary")
            }
    # Not valid JSON as a whole — typically cut off by the token cap. The
    # entries before the cut are still good: take every complete object, and
    # let the caller re-ask only for the files that are missing.
    salvaged: dict[str, str] = {}
    for match in re.finditer(r'\{\s*"path"\s*:\s*("(?:[^"\\]|\\.)*")\s*,\s*"summary"\s*:\s*("(?:[^"\\]|\\.)*")\s*\}', cleaned):
        try:
            salvaged[json.loads(match.group(1))] = json.loads(match.group(2))
        except json.JSONDecodeError:
            continue
    return salvaged or None


def read_entries(repo_root: Path, nodes: list[ParsedNode]) -> tuple[dict[str, str], dict[str, tuple[str, Entry]]]:
    """Split files into those a fixed line covers (path -> summary, no model
    call: boilerplate, empty files, and the tests, fixtures and docs that are
    never summarized) and those the model has to read (path -> (tier, entry))."""
    templated: dict[str, str] = {}
    entries: dict[str, tuple[str, Entry]] = {}
    for n in nodes:
        try:
            text = (repo_root / n.id).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            text = ""
        template = _templated_summary(n.id, text)
        if template is not None:
            templated[n.id] = template
            continue
        tier = _tier(n.id, text)
        entries[n.id] = (tier, (n.id, text[: SUMMARY_TIERS[tier][0]], n.dependencies))
    return templated, entries


class SummaryQueue:
    """Files waiting for a summary, most important first. Worker threads take
    batches from the front; `prioritize` moves one file ahead of the rest."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[str, Entry]] = {}
        self._front: list[str] = []
        self._requested: list[str] = []
        self._core_left: set[str] = set()
        self._loaded = False
        self.core_done = threading.Event()
        self.error: Exception | None = None

    def load(self, ordered: list[tuple[str, Entry]], core: Iterable[str] = ()) -> None:
        with self._lock:
            self._pending = {entry[0]: (tier, entry) for tier, entry in ordered}
            self._core_left = set(core) & set(self._pending)
            self._front = [path for path in self._requested if path in self._pending]
            self._loaded = True
            if not self._core_left:
                self.core_done.set()

    def prioritize(self, path: str) -> bool:
        """True if the file was waiting and is now next in line."""
        with self._lock:
            if not self._loaded:
                self._requested = [path, *(p for p in self._requested if p != path)][:REMEMBERED_REQUESTS]
                return True
            if path not in self._pending:
                return False
            self._front = [path, *(p for p in self._front if p != path)]
            return True

    def next_batch(self) -> tuple[str, list[Entry]] | None:
        with self._lock:
            order = [path for path in chain(self._front, self._pending) if path in self._pending]
            if not order:
                return None
            tier = self._pending[order[0]][0]
            limit, max_files, budget = SUMMARY_TIERS[tier]
            batch: list[Entry] = []
            used = 0
            for path in dict.fromkeys(order):
                entry_tier, entry = self._pending[path]
                if entry_tier != tier:
                    continue
                size = min(len(entry[1]), limit) + 120
                if batch and (len(batch) >= max_files or used + size > budget):
                    break
                batch.append(entry)
                used += size
            # The backstop under the size budgets above: whatever a batch
            # holds, its prompt stays under the model's long-prompt threshold.
            batch = split_to_fit(batch, lambda part: _summary_prompt(part, tier))[0]
            for entry in batch:
                del self._pending[entry[0]]
            self._front = [path for path in self._front if path in self._pending]
            return tier, batch

    def finished(self, paths: Iterable[str]) -> None:
        with self._lock:
            self._core_left.difference_update(paths)
            if not self._core_left:
                self.core_done.set()

    def stop(self, error: Exception) -> None:
        with self._lock:
            if self.error is None:
                self.error = error
            self._pending = {}
            self._front = []
            self.core_done.set()

    def waiting(self) -> int:
        with self._lock:
            return len(self._pending)


def summarize_batch(tier: str, batch: list[Entry]) -> dict[str, str]:
    prompt = _summary_prompt(batch, tier)
    # ~350 tokens covers a paragraph, ~110 a sentence or two; doubled for
    # slack. A fuse against runaway generation, not a length target.
    budget = 600 + len(batch) * (700 if tier == "source" else 220)
    result: dict[str, str] = {}
    # A malformed reply must not blank the whole batch: keep whatever
    # parsed, and ask once more for only the files still missing.
    remaining = batch
    for _ in range(2):
        ask = prompt if remaining is batch else _summary_prompt(remaining, tier)
        parsed = _parse_summaries(call_with_retry(lambda: call_llm(ask, think="low", max_tokens=budget)))
        if parsed:
            result.update(parsed)
        remaining = [entry for entry in batch if entry[0] not in result]
        if not remaining:
            break
    return {path: result.get(path, SUMMARY_UNAVAILABLE) for path, _, _ in batch}
