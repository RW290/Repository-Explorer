"""Which files count as core: the scores, the ranking and the core set.

Run from backend/:  python -m unittest discover -s tests -v
"""

import json
import tempfile
import unittest
from pathlib import Path

from app import priority
from app.parser import ParsedNode


def file(path: str, imports: list[str] | None = None) -> ParsedNode:
    return ParsedNode(id=path, type="file", parent=path.split("/")[0] if "/" in path else "(root)", dependencies=imports or [])


class ScoreTests(unittest.TestCase):
    def test_being_imported_counts_for_more_than_importing(self) -> None:
        nodes = [
            file("src/hub.py"),
            file("src/a.py", ["src/hub.py"]),
            file("src/b.py", ["src/hub.py"]),
            file("src/c.py", ["src/hub.py"]),
            file("src/wide.py", ["src/a.py", "src/b.py"]),
        ]
        scores = priority.score_files(nodes)
        self.assertGreater(scores["src/hub.py"], scores["src/wide.py"])
        self.assertEqual(priority.rank(scores)[0], "src/hub.py")

    def test_an_entry_point_name_ranks_above_an_ordinary_file(self) -> None:
        scores = priority.score_files([file("src/main.py"), file("src/helpers.py"), file("pkg/__main__.py"), file("pkg/other.py")])
        self.assertGreater(scores["src/main.py"], scores["src/helpers.py"])
        self.assertGreater(scores["pkg/__main__.py"], scores["pkg/other.py"])

    def test_a_file_a_manifest_points_at_ranks_above_its_neighbours(self) -> None:
        nodes = [file("tool/run.py"), file("tool/other.py")]
        self.assertGreater(priority.score_files(nodes, {"tool/run.py"})["tool/run.py"], priority.score_files(nodes)["tool/run.py"])

    def test_source_in_a_main_folder_ranks_above_a_config_file(self) -> None:
        scores = priority.score_files([file("src/thing.py"), file("settings.yaml")])
        self.assertGreater(scores["src/thing.py"], scores["settings.yaml"])

    def test_tests_docs_and_generated_files_go_to_the_bottom(self) -> None:
        low = [
            "tests/test_hub.py",
            "src/__tests__/hub.test.ts",
            "fixtures/sample.py",
            "examples/demo.py",
            "docs/guide.py",
            "src/generated/client.py",
            "backend/migrations/0001_initial.py",
            "vendor/lib/thing.py",
            "src/api_pb2.py",
            "src/types.d.ts",
        ]
        nodes = [file("notes.txt")] + [file(path, ["src/hub.py"]) for path in low] + [file("src/hub.py")]
        ranked = priority.rank(priority.score_files(nodes))
        self.assertEqual(ranked[:2], ["src/hub.py", "notes.txt"])
        self.assertEqual(set(ranked[2:]), set(low))
        for path in low:
            self.assertTrue(priority.is_low_priority(path), path)
        self.assertFalse(priority.is_low_priority("src/latest.py"))

    def test_tests_fixtures_and_docs_are_the_files_that_are_never_summarized(self) -> None:
        skipped = {
            "tests/test_hub.py": "test",
            "src/__tests__/hub.test.ts": "test",
            "pkg/server/handler_test.go": "test",
            "conftest.py": "test",
            "web/e2e/login.spec.ts": "test",
            "fixtures/sample.json": "fixture",
            "src/__snapshots__/card.snap": "fixture",
            "internal/testdata/input.txt": "fixture",
            "docs/guide.md": "docs",
            "docs/conf.py": "docs",
        }
        for path, reason in skipped.items():
            self.assertEqual(priority.skip_reason(path), reason, path)
        for path in ("README.md", "src/latest.py", "src/contest.py", "examples/demo.py", "vendor/lib/thing.py", "src/api_pb2.py"):
            self.assertIsNone(priority.skip_reason(path), path)

    def test_ties_are_broken_by_path_so_the_order_is_stable(self) -> None:
        scores = priority.score_files([file("src/b.py"), file("src/a.py")])
        self.assertEqual(priority.rank(scores), ["src/a.py", "src/b.py"])


class CoreSetTests(unittest.TestCase):
    def test_the_core_is_a_quarter_of_the_repo_capped_at_forty(self) -> None:
        self.assertEqual(priority.core_size(100), 25)
        self.assertEqual(priority.core_size(160), 40)
        self.assertEqual(priority.core_size(5000), 40)

    def test_a_small_repo_keeps_a_minimum_and_never_more_than_it_has(self) -> None:
        self.assertEqual(priority.core_size(20), priority.CORE_MIN_FILES)
        self.assertEqual(priority.core_size(5), 5)
        self.assertEqual(priority.core_size(0), 0)

    def core_of(self, nodes: list[ParsedNode]) -> list[str]:
        scores = priority.score_files(nodes)
        return priority.pick_core(priority.rank(scores), scores, {n.id: n.parent for n in nodes})

    def test_the_core_is_the_top_of_the_ranking(self) -> None:
        nodes = [file(f"src/f{i:03d}.py") for i in range(60)] + [file("src/hub.py")]
        nodes += [file(f"lib/user{i}.py", ["src/hub.py"]) for i in range(40)]
        core = self.core_of(nodes)
        self.assertEqual(len(core), 26)
        self.assertEqual(core[0], "src/hub.py")

    def test_one_big_folder_cannot_take_the_whole_core(self) -> None:
        big = [file(f"electron/f{i:03d}.ts", ["electron/hub.ts"]) for i in range(200)] + [file("electron/hub.ts")]
        small = [file(f"backend/f{i:02d}.py") for i in range(30)]
        core = self.core_of(big + small)
        self.assertEqual(len(core), 40)
        self.assertEqual(sum(path.startswith("electron/") for path in core), 20)
        self.assertEqual(sum(path.startswith("backend/") for path in core), 20)

    def test_a_folder_fills_the_core_when_nothing_else_is_worth_reading(self) -> None:
        code = [file(f"app/f{i:02d}.py") for i in range(60)]
        docs = [file(f"docs/page{i:02d}.md") for i in range(60)]
        core = self.core_of(code + docs)
        self.assertEqual(len(core), 30)
        self.assertTrue(all(path.startswith("app/") for path in core))


class EntryPointTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, path: str, text: str = "x = 1\n") -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def found(self) -> set[str]:
        known = {str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file()}
        return priority.entry_points(self.root, known)

    def test_package_json_main_bin_and_scripts(self) -> None:
        for path in ("web/src/index.ts", "web/bin/tool.js", "web/server.js", "web/src/unused.ts"):
            self.write(path)
        manifest = {"main": "./src/index", "bin": {"tool": "bin/tool.js"}, "scripts": {"start": "node server.js --port 3000"}}
        self.write("web/package.json", json.dumps(manifest))
        self.assertEqual(self.found(), {"web/src/index.ts", "web/bin/tool.js", "web/server.js"})

    def test_pyproject_scripts_point_at_modules(self) -> None:
        self.write("src/tool/cli.py")
        self.write("src/tool/other.py")
        self.write("pyproject.toml", '[project]\nname = "tool"\n[project.scripts]\ntool = "tool.cli:main"\n')
        self.assertEqual(self.found(), {"src/tool/cli.py"})

    def test_a_readme_points_at_paths_and_modules_it_mentions(self) -> None:
        self.write("backend/app/main.py")
        self.write("scripts/seed.py")
        self.write("backend/app/quiet.py")
        self.write("README.md", "Run `uvicorn app.main:app --reload`, then `python scripts/seed.py`.\n")
        self.assertEqual(self.found(), {"backend/app/main.py", "scripts/seed.py"})

    def test_a_broken_manifest_is_ignored(self) -> None:
        self.write("package.json", "{not json")
        self.write("pyproject.toml", "[project\n")
        self.assertEqual(self.found(), set())


if __name__ == "__main__":
    unittest.main()
