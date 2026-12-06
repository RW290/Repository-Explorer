"""Repository parser: local static analysis, no LLM for the graph shape.

Clones the target repo, discovers every file worth showing, and builds a
file-level dependency graph from import statements — best-effort static
resolution per language, not a type-checker (see imports.py, which owns
that and lists what's covered). Every file becomes a node; files in a
language the resolver doesn't cover simply have no edges. The one LLM call
here is the project overview. File summaries live in summaries.py.
"""

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from app.audience import AUDIENCE_FRAMING
from app.errors import ConfigurationError, PipelineError, RepoCloneError
from app.imports import build_dependency_graph
from app.llm import call_llm, call_with_retry
from app.progress import Reporter

EXCLUDE_DIR_NAMES = {
    ".git", "__pycache__", "node_modules", ".venv", "venv",
    "dist", "build", "out", "target", ".next", ".nuxt",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "coverage",
}
# Lockfiles: content is auto-generated and not something a reader wants
# summarized — same reasoning as excluding node_modules/.venv wholesale.
EXCLUDE_FILE_NAMES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb",
    "Pipfile.lock", "poetry.lock", "uv.lock", "Cargo.lock",
    "Gemfile.lock", "composer.lock", "go.sum",
}
# Minified/binary/media: either unreadable as text or meaningless to
# summarize (a summary of compiled or binary bytes says nothing useful).
EXCLUDE_FILE_SUFFIXES = (
    ".min.js", ".min.css", ".map",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".icns", ".webp", ".bmp", ".heic", ".tiff",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".pdf", ".zip", ".tar", ".gz", ".whl", ".jar", ".wasm",
    ".pyc", ".so", ".dylib", ".dll", ".exe", ".bin", ".class",
    ".mp3", ".mp4", ".mov", ".wav",
    ".db", ".sqlite",
    # Design-tool documents: binary (or binary-ish) and meaningless as text.
    ".ai", ".psd", ".sketch", ".fig", ".xd", ".eps", ".indd",
)
ROOT_FOLDER_ID = "(root)"
OVERVIEW_README_NAMES = ("README.md", "README.rst", "README.txt", "README")
MAX_README_CHARS_FOR_OVERVIEW = 6000


@dataclass
class ParsedNode:
    id: str
    type: str  # "file" | "folder"
    parent: str | None
    dependencies: list[str] = field(default_factory=list)
    summary: str = ""


def clone_repo(repo_url: str, workdir: Path) -> Path:
    dest = workdir / "repo"
    try:
        subprocess.run(
            ["git", "clone", "--depth", "1", repo_url, str(dest)],
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        raise ConfigurationError(
            "The `git` command isn't available on this server, so repositories can't be "
            "downloaded for analysis. Install git in the deployment environment."
        ) from None
    except subprocess.CalledProcessError as e:
        raise _translate_clone_error(e, repo_url) from None
    return dest


def _translate_clone_error(e: subprocess.CalledProcessError, repo_url: str) -> Exception:
    stderr = (e.stderr or "").strip()
    lowered = stderr.lower()
    if "not found" in lowered or "repository not found" in lowered:
        return RepoCloneError(
            f"There's no public repository at {repo_url}. Check the URL for typos — private "
            "repositories can't be analyzed unless this server has credentials for them."
        )
    if "authentication failed" in lowered or "could not read username" in lowered:
        return RepoCloneError(
            f"{repo_url} needs credentials to download, which usually means it's private. "
            "This tool can only analyze repositories it can read anonymously."
        )
    if "could not resolve host" in lowered or "network" in lowered or "timed out" in lowered:
        return RepoCloneError(
            "Couldn't reach GitHub to download the repository. Check this server's network "
            "connection and try again."
        )
    detail = stderr.splitlines()[-1] if stderr else f"git exited with code {e.returncode}"
    return RepoCloneError(f"Downloading {repo_url} failed: {detail}")


def discover_files(repo_root: Path) -> list[Path]:
    files = []
    for path in repo_root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(repo_root)
        if any(part in EXCLUDE_DIR_NAMES for part in rel.parts):
            continue
        if path.name in EXCLUDE_FILE_NAMES:
            continue
        if path.name.lower().endswith(EXCLUDE_FILE_SUFFIXES):
            continue
        files.append(path)
    return sorted(files)


def folder_id_for(rel_path: Path) -> str:
    parts = rel_path.parts[:-1]
    if not parts:
        return ROOT_FOLDER_ID
    if parts[0] in ("src", "lib") and len(parts) > 1:
        return f"{parts[0]}/{parts[1]}"
    return parts[0]


def build_nodes(repo_root: Path, files: list[Path], dependencies: dict[str, list[str]]) -> list[ParsedNode]:
    folder_ids: dict[str, None] = {}
    nodes: list[ParsedNode] = []
    for f in files:
        rel = f.relative_to(repo_root)
        folder_id = folder_id_for(rel)
        if folder_id:
            folder_ids[folder_id] = None
        nodes.append(
            ParsedNode(
                id=str(rel),
                type="file",
                parent=folder_id,
                dependencies=dependencies.get(str(rel), []),
            )
        )
    folder_nodes = [ParsedNode(id=fid, type="folder", parent=None) for fid in sorted(folder_ids)]
    return folder_nodes + nodes


def build_folder_summary(folder_id: str, child_ids: list[str]) -> str:
    names = ", ".join(Path(c).name for c in child_ids[:8])
    suffix = "…" if len(child_ids) > 8 else ""
    return f"Folder containing {len(child_ids)} file(s): {names}{suffix}."


def _find_readme(repo_root: Path) -> str | None:
    for candidate_name in OVERVIEW_README_NAMES:
        candidate = repo_root / candidate_name
        if candidate.is_file():
            try:
                return candidate.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                return None
    return None


def _overview_prompt(owner: str, name: str, readme: str | None, folder_summaries: list[str]) -> str:
    if readme:
        source = f"Its README:\n```\n{readme[:MAX_README_CHARS_FOR_OVERVIEW]}\n```"
    else:
        source = "It has no README. Here's what its top-level folders contain:\n" + "\n".join(folder_summaries)
    return f"""Write a brief technical orientation to the GitHub project "{owner}/{name}".

{AUDIENCE_FRAMING}

{source}

Cover in 4-6 sentences across 2-3 short paragraphs (not a bulleted list):
- What problem this project solves and its core approach
- The shape of its architecture — major components/layers and how they
  relate — as far as you can infer from what's given
- Any design choices worth flagging as deliberate engineering tradeoffs,
  if evident from the source above (e.g. sync vs. async, monolith vs.
  services, a caching or batching strategy) — don't invent one if there's
  no real signal for it.

Keep each paragraph focused on one idea, and leave a blank line between paragraphs.
Write flowing prose — no headings, bullets, or links. Do wrap any identifier
in backticks (`Session`, `requests.get`, `urllib3`), so code reads as code
rather than running together with the prose.
"""


def generate_overview(
    repo_root: Path, owner: str, name: str, folder_summaries: list[str], reporter: Reporter | None = None
) -> str:
    if reporter:
        reporter.start("overview")
    prompt = _overview_prompt(owner, name, _find_readme(repo_root), folder_summaries)
    try:
        overview = call_with_retry(lambda: call_llm(prompt, think="low", max_tokens=1500)).strip()
    except PipelineError:
        overview = ""
    if reporter:
        reporter.finish("overview", None if overview else "skipped (model unavailable)")
        if overview:
            reporter.event("project overview written")
    return overview


def parse_structure(repo_url: str, workdir: Path, reporter: Reporter | None = None) -> tuple[Path, list[ParsedNode]]:
    if reporter:
        reporter.start("clone")
    repo_root = clone_repo(repo_url, workdir)
    files = discover_files(repo_root)
    if reporter:
        reporter.finish("clone", f"{len(files)} files")
        reporter.event(f"cloned — {len(files)} files worth showing")
        reporter.start("imports")
    dependencies = build_dependency_graph(repo_root, files)
    nodes = build_nodes(repo_root, files, dependencies)

    children_by_folder: dict[str, list[str]] = {}
    for n in nodes:
        if n.type == "file" and n.parent:
            children_by_folder.setdefault(n.parent, []).append(n.id)
    for n in nodes:
        if n.type == "folder":
            n.summary = build_folder_summary(n.id, children_by_folder.get(n.id, []))

    if reporter:
        edges = sum(len(d) for d in dependencies.values())
        linked = sum(1 for d in dependencies.values() if d)
        reporter.finish("imports", f"{edges} edges from {linked} files")
        reporter.event(f"resolved {edges} import edges across {len(children_by_folder)} folders")
    return repo_root, nodes


def folder_summary_lines(nodes: list[ParsedNode]) -> list[str]:
    return [f"- {n.id}: {n.summary}" for n in nodes if n.type == "folder"]
