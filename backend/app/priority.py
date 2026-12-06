"""Which files an analysis summarizes first.

Every file gets a score. The highest-scoring files are the core set: they are
summarized first and the architecture map is built from them. Everything else
is summarized afterwards, in score order.
"""

import json
import math
import re
import tomllib
from collections import Counter
from pathlib import Path, PurePosixPath

from app.imports import resolver_for
from app.parser import ParsedNode

CORE_MAX_FILES = 40
CORE_MAX_SHARE = 0.25
CORE_MIN_FILES = 12
CORE_MAX_FOLDER_SHARE = 0.5

IMPORTER_POINTS = 3
IMPORT_POINTS = 1
ENTRY_NAME_POINTS = 6
POINTED_AT_POINTS = 10
SOURCE_POINTS = 4
MAIN_FOLDER_POINTS = 2
LOW_PRIORITY_PENALTY = 1000

ENTRY_STEMS = {"main", "app", "index", "server", "cli", "__main__", "routes"}
MAIN_FOLDERS = {"src", "app", "lib", "backend", "server", "api", "core", "pkg", "cmd", "internal", "frontend", "web", "client"}
TEST_FOLDERS = {"test", "tests", "__tests__", "spec", "specs", "e2e"}
FIXTURE_FOLDERS = {"testdata", "fixtures", "fixture", "mocks", "__mocks__", "snapshots", "__snapshots__"}
DOC_FOLDERS = {"docs", "doc"}
LOW_PRIORITY_FOLDERS = TEST_FOLDERS | FIXTURE_FOLDERS | DOC_FOLDERS | {
    "examples", "example", "samples", "sample", "demo", "demos",
    "generated", "__generated__", "gen",
    "migrations", "migration", "alembic",
    "vendor", "vendored", "third_party", "thirdparty",
}
TEST_NAME = re.compile(r"^test_|^conftest\.py$|_test\.|\.test\.|\.spec\.")
FIXTURE_NAME = re.compile(r"\.snap$")
LOW_PRIORITY_NAME = re.compile(r"\.stories\.|\.generated\.|_generated\.|_pb2\.|\.pb\.|\.d\.ts$")

README_NAMES = {"readme.md", "readme.rst", "readme.txt", "readme"}
MANIFEST_MAX_DEPTH = 3
PATH_TOKEN = re.compile(r"[\w@./-]+")
MODULE_TOKEN = re.compile(r"\b([A-Za-z_][\w.]*):[A-Za-z_]\w*")
SCRIPT_SUFFIXES = ("", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", "/index.js", "/index.ts", "/index.tsx")


def skip_reason(path: str) -> str | None:
    """Why a file is shown but never summarized ("test", "fixture" or "docs"), else None."""
    parts = PurePosixPath(path).parts
    folders = {part.lower() for part in parts[:-1]}
    name = parts[-1].lower()
    if folders & TEST_FOLDERS or TEST_NAME.search(name):
        return "test"
    if folders & FIXTURE_FOLDERS or FIXTURE_NAME.search(name):
        return "fixture"
    if folders & DOC_FOLDERS:
        return "docs"
    return None


def is_low_priority(path: str) -> bool:
    parts = PurePosixPath(path).parts
    folders = {part.lower() for part in parts[:-1]}
    if skip_reason(path) is not None:
        return True
    return bool(folders & LOW_PRIORITY_FOLDERS) or bool(LOW_PRIORITY_NAME.search(parts[-1].lower()))


def score_files(nodes: list[ParsedNode], pointed_at: set[str] | None = None) -> dict[str, int]:
    pointed_at = pointed_at or set()
    importers = Counter(dep for n in nodes for dep in n.dependencies)
    scores: dict[str, int] = {}
    for n in nodes:
        path = PurePosixPath(n.id)
        points = IMPORTER_POINTS * importers[n.id] + IMPORT_POINTS * len(n.dependencies)
        if path.stem.lower() in ENTRY_STEMS:
            points += ENTRY_NAME_POINTS
        if resolver_for(n.id) is not None:
            points += SOURCE_POINTS
            if n.id in pointed_at:
                points += POINTED_AT_POINTS
        if len(path.parts) > 1 and path.parts[0].lower() in MAIN_FOLDERS:
            points += MAIN_FOLDER_POINTS
        if is_low_priority(n.id):
            points -= LOW_PRIORITY_PENALTY
        scores[n.id] = points
    return scores


def rank(scores: dict[str, int]) -> list[str]:
    return sorted(scores, key=lambda path: (-scores[path], path))


def core_size(total: int) -> int:
    wanted = min(CORE_MAX_FILES, math.ceil(total * CORE_MAX_SHARE))
    return min(total, max(CORE_MIN_FILES, wanted))


def pick_core(ranked: list[str], scores: dict[str, int], folder_of: dict[str, str | None]) -> list[str]:
    """The top of the ranking, with one limit: while other folders still have
    files worth reading, no folder takes more than its share of the core set.
    Without it the biggest folder of a large repo would fill the whole set."""
    size = core_size(len(ranked))
    folder_cap = math.ceil(size * CORE_MAX_FOLDER_SHARE)
    taken: Counter = Counter()
    core: list[str] = []
    for path in ranked:
        if len(core) == size or scores[path] <= 0:
            break
        if taken[folder_of.get(path)] < folder_cap:
            taken[folder_of.get(path)] += 1
            core.append(path)
    chosen = set(core)
    for path in ranked:
        if len(core) == size:
            break
        if path not in chosen:
            core.append(path)
    return core


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _resolve_path(raw: str, base: PurePosixPath, known: set[str]) -> str | None:
    cleaned = raw.strip().strip("`'\"()[],;:").removeprefix("./")
    if not cleaned or cleaned.startswith(("/", "..")):
        return None
    for suffix in SCRIPT_SUFFIXES:
        candidate = str(base / (cleaned + suffix)) if str(base) != "." else cleaned + suffix
        if candidate in known:
            return candidate
    return None


def _resolve_module(module: str, known: set[str]) -> str | None:
    tail = module.replace(".", "/") + ".py"
    matches = [path for path in known if path == tail or path.endswith("/" + tail)]
    return min(matches, key=len) if matches else None


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    return []


def _from_package_json(text: str, base: PurePosixPath, known: set[str]) -> set[str]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return set()
    if not isinstance(data, dict):
        return set()
    named = [text for key in ("main", "module", "browser", "bin", "exports") for text in _strings(data.get(key))]
    words = [word for command in _strings(data.get("scripts")) for word in command.split()]
    found = {_resolve_path(raw, base, known) for raw in named + words}
    return {path for path in found if path}


def _from_pyproject(text: str, known: set[str]) -> set[str]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return set()
    tables = [
        data.get("project", {}).get("scripts"),
        data.get("project", {}).get("gui-scripts"),
        data.get("tool", {}).get("poetry", {}).get("scripts"),
    ]
    targets = [text for table in tables for text in _strings(table)]
    found = {_resolve_module(target.split(":")[0], known) for target in targets}
    return {path for path in found if path}


def _from_readme(text: str, known: set[str]) -> set[str]:
    found = {_resolve_path(token, PurePosixPath("."), known) for token in PATH_TOKEN.findall(text) if "/" in token or "." in token}
    found |= {_resolve_module(module, known) for module in MODULE_TOKEN.findall(text)}
    return {path for path in found if path}


def entry_points(repo_root: Path, known: set[str]) -> set[str]:
    """Files that a README, package.json or pyproject.toml points at."""
    found: set[str] = set()
    for path in known:
        parts = PurePosixPath(path).parts
        name = parts[-1].lower()
        if name in README_NAMES and len(parts) == 1:
            found |= _from_readme(_read(repo_root / path), known)
        elif len(parts) > MANIFEST_MAX_DEPTH:
            continue
        elif name == "package.json":
            found |= _from_package_json(_read(repo_root / path), PurePosixPath(path).parent, known)
        elif name == "pyproject.toml":
            found |= _from_pyproject(_read(repo_root / path), known)
    return found
