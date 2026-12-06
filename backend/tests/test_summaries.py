"""The summary queue: what workers are handed, and in what order.

Run from backend/:  python -m unittest discover -s tests -v
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import summaries
from app.llm import THINKING_OFF
from app.parser import ParsedNode
from app.summaries import SKIPPED_SUMMARIES, SUMMARY_TIERS, SummaryQueue, entry_key, read_entries, summarize_batch

BODY = "value = compute_something_useful(1, 2, 3)\n" * 3


def entry(path: str, tier: str = "source", text: str = BODY):
    return tier, (path, text, [])


def paths(batch) -> list[str]:
    return [item[0] for item in batch[1]]


class QueueTests(unittest.TestCase):
    def test_batches_come_out_in_the_order_given(self) -> None:
        queue = SummaryQueue()
        queue.load([entry(f"src/f{i:02d}.py") for i in range(10)])
        first = queue.next_batch()
        self.assertEqual(first[0], "source")
        self.assertEqual(paths(first), [f"src/f{i:02d}.py" for i in range(8)])
        self.assertEqual(paths(queue.next_batch()), ["src/f08.py", "src/f09.py"])
        self.assertIsNone(queue.next_batch())

    def test_a_batch_holds_one_tier_and_skips_over_the_other(self) -> None:
        queue = SummaryQueue()
        queue.load([entry("a.py"), entry("README.md", "brief"), entry("b.py"), entry("ci.yml", "brief")])
        self.assertEqual(paths(queue.next_batch()), ["a.py", "b.py"])
        second = queue.next_batch()
        self.assertEqual(second[0], "brief")
        self.assertEqual(paths(second), ["README.md", "ci.yml"])

    def test_a_batch_stops_at_the_tier_size_budget(self) -> None:
        limit, _, budget = SUMMARY_TIERS["source"]
        queue = SummaryQueue()
        queue.load([entry(f"big{i}.py", text="x" * limit) for i in range(8)])
        self.assertEqual(len(queue.next_batch()[1]), budget // (limit + 120))

    def test_prioritize_moves_a_waiting_file_to_the_front(self) -> None:
        queue = SummaryQueue()
        queue.load([entry(f"src/f{i:02d}.py") for i in range(20)])
        self.assertTrue(queue.prioritize("src/f17.py"))
        self.assertTrue(queue.prioritize("src/f12.py"))
        self.assertEqual(paths(queue.next_batch())[:3], ["src/f12.py", "src/f17.py", "src/f00.py"])
        self.assertEqual(queue.waiting(), 12)

    def test_a_prioritized_file_decides_the_tier_of_the_next_batch(self) -> None:
        queue = SummaryQueue()
        queue.load([entry("a.py"), entry("b.py"), entry("notes.md", "brief")])
        queue.prioritize("notes.md")
        self.assertEqual(paths(queue.next_batch()), ["notes.md"])
        self.assertEqual(paths(queue.next_batch()), ["a.py", "b.py"])

    def test_prioritize_refuses_a_file_that_is_not_waiting(self) -> None:
        queue = SummaryQueue()
        queue.load([entry("a.py")])
        self.assertFalse(queue.prioritize("missing.py"))
        queue.next_batch()
        self.assertFalse(queue.prioritize("a.py"))

    def test_a_request_made_before_the_files_are_known_is_kept(self) -> None:
        queue = SummaryQueue()
        self.assertTrue(queue.prioritize("src/f05.py"))
        queue.load([entry(f"src/f{i:02d}.py") for i in range(10)])
        self.assertEqual(paths(queue.next_batch())[0], "src/f05.py")

    def test_core_done_fires_when_the_last_core_file_is_finished(self) -> None:
        queue = SummaryQueue()
        queue.load([entry(f"src/f{i:02d}.py") for i in range(12)], core={"src/f00.py", "src/f09.py"})
        self.assertFalse(queue.core_done.is_set())
        queue.finished(paths(queue.next_batch()))
        self.assertFalse(queue.core_done.is_set())
        queue.finished(paths(queue.next_batch()))
        self.assertTrue(queue.core_done.is_set())

    def test_core_done_fires_at_once_when_there_is_no_core(self) -> None:
        queue = SummaryQueue()
        queue.load([entry("a.py")])
        self.assertTrue(queue.core_done.is_set())

    def test_stop_empties_the_queue_and_keeps_the_first_error(self) -> None:
        queue = SummaryQueue()
        queue.load([entry("a.py"), entry("b.py")], core={"a.py"})
        first, second = RuntimeError("first"), RuntimeError("second")
        queue.stop(first)
        queue.stop(second)
        self.assertIsNone(queue.next_batch())
        self.assertIs(queue.error, first)
        self.assertTrue(queue.core_done.is_set())


class ReadEntriesTests(unittest.TestCase):
    def test_files_are_split_into_templated_source_and_brief(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text(BODY + "y" * 5000)
            (root / "notes.md").write_text("# Notes\n\nSome longer notes about how the project is put together.\n")
            (root / "LICENSE").write_text("MIT License. Permission is hereby granted, free of charge, to anyone.\n")
            (root / "__init__.py").write_text("")
            nodes = [ParsedNode(id=name, type="file", parent="(root)") for name in ("app.py", "notes.md", "LICENSE", "__init__.py", "gone.py")]
            templated, entries = read_entries(root, nodes)
        self.assertEqual(set(templated), {"LICENSE", "__init__.py", "gone.py"})
        self.assertEqual({path: tier for path, (tier, _) in entries.items()}, {"app.py": "source", "notes.md": "brief"})
        self.assertEqual(len(entries["app.py"][1][1]), SUMMARY_TIERS["source"][0])

    def read(self, files: dict[str, str]):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text)
            return read_entries(root, [ParsedNode(id=name, type="file", parent="(root)") for name in files])

    def test_tests_fixtures_and_docs_get_a_fixed_line_and_never_reach_the_model(self) -> None:
        long = BODY + "y" * 5000
        templated, entries = self.read({
            "tests/test_app.py": long,
            "src/app.test.ts": long,
            "fixtures/users.json": long,
            "docs/guide.md": long,
            "tests/__init__.py": "",
            "src/app.py": long,
        })
        self.assertEqual(set(entries), {"src/app.py"})
        self.assertEqual(templated["tests/test_app.py"], SKIPPED_SUMMARIES["test"])
        self.assertEqual(templated["src/app.test.ts"], SKIPPED_SUMMARIES["test"])
        self.assertEqual(templated["fixtures/users.json"], SKIPPED_SUMMARIES["fixture"])
        self.assertEqual(templated["docs/guide.md"], SKIPPED_SUMMARIES["docs"])
        self.assertIn("Empty package marker", templated["tests/__init__.py"])

    def test_a_short_or_low_value_source_file_gets_the_brief_tier(self) -> None:
        brief_limit = SUMMARY_TIERS["brief"][0]
        _, entries = self.read({
            "src/big.py": "x" * (brief_limit + 1),
            "src/small.py": "x" * brief_limit,
            "examples/demo.py": "x" * 5000,
            "src/api_pb2.py": "x" * 5000,
            "README.md": "x" * 5000,
        })
        self.assertEqual(
            {path: tier for path, (tier, _) in entries.items()},
            {"src/big.py": "source", "src/small.py": "brief", "examples/demo.py": "brief", "src/api_pb2.py": "brief", "README.md": "brief"},
        )


class EntryKeyTests(unittest.TestCase):
    def test_the_key_follows_the_text_the_imports_the_path_and_the_tier(self) -> None:
        base = ("src/app.py", BODY, ["src/db.py"])
        key = entry_key("source", base)
        self.assertEqual(key, entry_key("source", ("src/app.py", BODY, ["src/db.py"])))
        self.assertNotEqual(key, entry_key("source", ("src/app.py", BODY + "more = 1\n", ["src/db.py"])))
        self.assertNotEqual(key, entry_key("source", ("src/app.py", BODY, [])))
        self.assertNotEqual(key, entry_key("source", ("src/other.py", BODY, ["src/db.py"])))
        self.assertNotEqual(key, entry_key("brief", base))

    def test_a_change_past_what_the_model_is_shown_keeps_the_key(self) -> None:
        shown = SUMMARY_TIERS["source"][0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            node = [ParsedNode(id="app.py", type="file", parent="(root)")]
            (root / "app.py").write_text("x" * shown + "old tail")
            _, before = read_entries(root, node)
            (root / "app.py").write_text("x" * shown + "a new and longer tail")
            _, after = read_entries(root, node)
        self.assertEqual(entry_key(*before["app.py"]), entry_key(*after["app.py"]))


class SummarizeBatchTests(unittest.TestCase):
    def ask(self, tier: str, count: int) -> dict:
        batch = [(f"src/file{i}.py", BODY, []) for i in range(count)]
        answer = json.dumps([{"path": path, "summary": "What it does."} for path, _, _ in batch])
        with mock.patch.object(summaries, "call_llm", return_value=answer) as call:
            result = summarize_batch(tier, batch)
        self.assertEqual(set(result.values()), {"What it does."})
        self.assertEqual(call.call_count, 1)
        return call.call_args.kwargs

    def test_summaries_are_written_without_thinking(self) -> None:
        self.assertEqual(self.ask("source", 5)["think"], THINKING_OFF)
        self.assertEqual(self.ask("brief", 5)["think"], THINKING_OFF)

    def test_the_token_limit_leaves_room_above_what_a_batch_was_measured_to_need(self) -> None:
        self.assertGreaterEqual(self.ask("source", 5)["max_tokens"], 5 * 650 * 1.4)
        self.assertGreaterEqual(self.ask("brief", 15)["max_tokens"], 15 * 205 * 1.4)


if __name__ == "__main__":
    unittest.main()
