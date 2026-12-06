"""The summary queue: what workers are handed, and in what order.

Run from backend/:  python -m unittest discover -s tests -v
"""

import tempfile
import unittest
from pathlib import Path

from app.parser import ParsedNode
from app.summaries import SUMMARY_TIERS, SummaryQueue, read_entries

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


if __name__ == "__main__":
    unittest.main()
