"""The two-phase analysis: core files and the map first, the rest behind.

Run from backend/:  python -m unittest discover -s tests -v

Nothing here reaches the network or the model. The repository is a temp
folder, and the clone, the model calls and PR mining are replaced with
stand-ins that record what they were asked to do.
"""

import json
import logging
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app import jobs, limits, llm, main, pipeline
from app.errors import GitHubAccessError, LLMBillingError
from app.miner import RawPR
from app.parser import ParsedNode
from app.progress import Reporter
from app.summaries import SKIPPED_SUMMARIES, SUMMARY_UNAVAILABLE, SummaryQueue

REPO = "https://github.com/octo/demo"
BODY = "value = compute_something_useful(1, 2, 3)\n" * 3
FILES = [f"src/f{i:02d}.py" for i in range(30)]
HUB = "src/f00.py"
MAP = {"groups": [], "nodes": [], "edges": []}
WAIT = 10


def nodes_for(files: list[str]) -> list[ParsedNode]:
    folder = ParsedNode(id="src", type="folder", parent=None, summary="Folder.")
    return [folder] + [
        ParsedNode(id=path, type="file", parent="src", dependencies=[] if path == HUB else [HUB]) for path in files
    ]


class PipelineCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.repo = self.dir / "repo"
        for path in FILES:
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text(BODY)
        self.cache = self.dir / "cache"
        self.cache_file = self.cache / "octo__demo.json"

        self.lock = threading.Lock()
        self.batches: list[list[str]] = []
        self.writes: list[dict] = []
        self.map_inputs: list[dict] = []
        self.core_written = threading.Event()
        self.fail_background = False
        self.fail_core = False
        self.miner = mock.Mock(return_value=[])
        real_write = pipeline._write_cache

        def summarize(tier, batch):
            names = [entry[0] for entry in batch]
            with llm._slots:
                llm._meter.get().started()
            if self.fail_core:
                raise LLMBillingError("The model account is out of credit.")
            if not any(name in self.core() for name in names):
                self.assertTrue(self.core_written.wait(WAIT), "the core was never written")
                if self.fail_background:
                    raise LLMBillingError("The model account is out of credit.")
            with self.lock:
                self.batches.append(names)
            return {name: f"Summary of {name}." for name in names}

        def write(cache_path, graph):
            real_write(cache_path, graph)
            with self.lock:
                self.writes.append(json.loads(json.dumps(graph)))
            self.core_written.set()

        def build_map(owner, name, graph, on_stage=None):
            self.map_inputs.append(json.loads(json.dumps(graph)))
            return MAP

        quiet = logging.NullHandler()
        pipeline.logger.addHandler(quiet)
        self.addCleanup(pipeline.logger.removeHandler, quiet)
        patches = [
            mock.patch.object(pipeline.logger, "propagate", False),
            mock.patch.object(pipeline, "CACHE_DIR", self.cache),
            mock.patch.object(pipeline, "parse_structure", lambda url, workdir, reporter=None: (self.repo, nodes_for(FILES))),
            mock.patch.object(pipeline, "clone_repo", lambda url, workdir: self.repo),
            mock.patch.object(pipeline, "summarize_batch", summarize),
            mock.patch.object(pipeline, "generate_overview", lambda *args, **kwargs: "A demo project."),
            mock.patch.object(pipeline, "generate_architecture", build_map),
            mock.patch.object(pipeline, "run_miner", self.miner),
            mock.patch.object(pipeline, "_write_cache", write),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def core(self) -> set[str]:
        # The hub and, by path order, the next eleven: twelve is the minimum.
        return set(FILES[:12])

    def summarized(self, graph: dict) -> set[str]:
        return {n["id"] for n in graph["nodes"] if n["type"] == "file" and n["summary"]}


class TwoPhaseTests(PipelineCase):
    def test_the_map_is_built_from_the_core_before_the_rest_is_summarized(self) -> None:
        graph = pipeline.run_pipeline(REPO)
        self.assertEqual(len(self.map_inputs), 1)
        seen = self.summarized(self.map_inputs[0])
        self.assertLessEqual(self.core(), seen)
        self.assertLess(len(seen), len(FILES))
        self.assertEqual(self.summarized(graph), set(FILES))
        self.assertEqual(graph["architecture"], MAP)
        self.assertEqual(graph["overview"], "A demo project.")

    def test_core_files_are_handed_to_the_model_first(self) -> None:
        pipeline.run_pipeline(REPO)
        order = [name for batch in self.batches for name in batch]
        self.assertEqual(sorted(order), FILES)
        first_core_batch = next(batch for batch in self.batches if HUB in batch)
        self.assertEqual(first_core_batch[0], HUB)

    def test_the_cache_is_written_incomplete_at_core_ready_and_complete_at_the_end(self) -> None:
        pipeline.run_pipeline(REPO)
        first, last = self.writes[0], self.writes[-1]
        self.assertFalse(first["complete"])
        self.assertEqual(first["architecture"], MAP)
        self.assertLessEqual(self.core(), self.summarized(first))
        self.assertLess(len(self.summarized(first)), len(FILES))
        self.assertTrue(last["complete"])
        self.assertTrue(json.loads(self.cache_file.read_text())["complete"])
        self.assertTrue(pipeline.is_complete(pipeline.load_cached(REPO)))

    def test_pr_mining_starts_after_the_core_and_is_merged_in(self) -> None:
        core_ready_when_mined = []

        def mine(owner, name, known_files, reporter=None):
            core_ready_when_mined.append(self.core_written.is_set())
            pr = RawPR(number=7, title="t", body="b", merged_at="2026-01-02T00:00:00Z", merge_commit_message="m", files=[HUB])
            return [{"pr": pr, "rationale_stated": "Stated.", "rationale_inferred": None, "confidence": "high", "diff_summary": "Changed."}]

        self.miner.side_effect = mine
        graph = pipeline.run_pipeline(REPO)
        self.assertEqual(core_ready_when_mined, [True])
        self.assertEqual([a["source_ref"] for a in graph["annotations"]], ["PR #7"])
        self.assertEqual(self.writes[0]["annotations"], [])

    def test_the_reporter_moves_through_the_phases(self) -> None:
        reporter = Reporter()
        phases = []
        real_publish = reporter.publish
        reporter.publish = lambda graph: (phases.append(reporter.phase), real_publish(graph))[1]
        pipeline.run_pipeline(REPO, reporter=reporter)
        self.assertEqual(phases[0], "core")
        self.assertIn("core_ready", phases)
        progress = reporter.snapshot()
        self.assertEqual(progress["phase"], "done")
        stages = {stage["key"]: stage for stage in progress["stages"]}
        self.assertEqual((stages["core"]["status"], stages["core"]["done"], stages["core"]["total"]), ("done", 12, 12))
        self.assertEqual((stages["background"]["status"], stages["background"]["done"], stages["background"]["total"]), ("done", 18, 18))
        self.assertEqual(stages["map"]["status"], "done")

    def test_the_whole_run_logs_its_cost_once_at_the_end(self) -> None:
        with self.assertLogs("repo_explorer.analysis", level="INFO") as logs:
            pipeline.run_pipeline(REPO)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("outcome=done", logs.output[0])
        self.assertIn(f"model_calls={len(self.batches)}", logs.output[0])

    def test_a_file_asked_for_is_summarized_ahead_of_the_other_background_files(self) -> None:
        reporter = Reporter()
        reporter.queue = SummaryQueue()
        self.assertTrue(reporter.queue.prioritize(FILES[-1]))
        pipeline.run_pipeline(REPO, reporter=reporter)
        background = [batch for batch in self.batches if not any(name in self.core() for name in batch)]
        asked_for = next(index for index, batch in enumerate(self.batches) if FILES[-1] in batch)
        self.assertLessEqual(asked_for, self.batches.index(background[0]))


class FailureTests(PipelineCase):
    def test_a_failure_before_the_core_is_ready_fails_the_run_and_caches_nothing(self) -> None:
        self.fail_core = True
        with self.assertRaises(LLMBillingError):
            pipeline.run_pipeline(REPO)
        self.assertFalse(self.cache_file.exists())

    def test_a_failure_in_the_background_keeps_the_core_and_marks_the_cache_incomplete(self) -> None:
        self.fail_background = True
        with self.assertLogs("repo_explorer.analysis", level="INFO") as logs:
            graph = pipeline.run_pipeline(REPO)
        self.assertFalse(graph["complete"])
        self.assertLessEqual(self.core(), self.summarized(graph))
        self.assertLess(len(self.summarized(graph)), len(FILES))
        self.assertEqual(graph["architecture"], MAP)
        self.assertFalse(pipeline.is_complete(pipeline.load_cached(REPO)))
        self.assertEqual(sum("outcome=incomplete" in line for line in logs.output), 1)

    def test_a_failure_reading_pull_requests_keeps_every_summary_and_is_reported_on_its_own_stage(self) -> None:
        self.miner.side_effect = GitHubAccessError("GitHub refused access to octo/demo.")
        reporter = Reporter()
        with self.assertLogs("repo_explorer.analysis", level="INFO") as logs:
            graph = pipeline.run_pipeline(REPO, reporter=reporter)
        self.assertEqual(self.summarized(graph), set(FILES))
        self.assertEqual(graph["architecture"], MAP)
        self.assertFalse(graph["complete"])
        cached = pipeline.load_cached(REPO)
        self.assertFalse(pipeline.is_complete(cached))
        self.assertFalse(cached["history_complete"])
        stages = {stage["key"]: stage["status"] for stage in reporter.snapshot()["stages"]}
        self.assertEqual(stages["background"], "done")
        self.assertEqual(stages["history"], "skipped")
        self.assertEqual(sum("outcome=incomplete" in line for line in logs.output), 1)


class ResumeTests(PipelineCase):
    def partial_cache(self, **changes) -> dict:
        done = set(FILES[:14])
        graph = {
            "repo_url": REPO,
            "overview": "Cached overview.",
            "resolver_version": pipeline.RESOLVER_VERSION,
            "architecture": MAP,
            "complete": False,
            "history_complete": True,
            "annotations": [
                {
                    "id": "ann_001", "node_id": HUB, "source": "pr", "source_ref": "PR #3", "date": "2026-01-02",
                    "rationale_stated": "Stated.", "rationale_inferred": None, "confidence": "high", "diff_summary": "Changed.",
                }
            ],
            "nodes": [{"id": "src", "type": "folder", "parent": None, "summary": "Folder.", "dependencies": [], "annotations": []}]
            + [
                {
                    "id": path, "type": "file", "parent": "src", "summary": f"Cached summary of {path}." if path in done else "",
                    "dependencies": [] if path == HUB else [HUB], "annotations": ["ann_001"] if path == HUB else [],
                }
                for path in FILES
            ],
            **changes,
        }
        self.cache.mkdir(exist_ok=True)
        self.cache_file.write_text(json.dumps(graph))
        return graph

    def test_a_partial_cache_is_not_treated_as_finished(self) -> None:
        self.partial_cache()
        graph = pipeline.run_pipeline(REPO)
        self.assertTrue(graph["complete"])
        self.assertEqual(self.summarized(graph), set(FILES))

    def test_resuming_summarizes_only_the_missing_files(self) -> None:
        self.partial_cache()
        graph = pipeline.run_pipeline(REPO)
        self.assertEqual(sorted(name for batch in self.batches for name in batch), FILES[14:])
        by_id = {n["id"]: n for n in graph["nodes"]}
        self.assertEqual(by_id[FILES[0]]["summary"], f"Cached summary of {FILES[0]}.")
        self.assertEqual(by_id[FILES[-1]]["summary"], f"Summary of {FILES[-1]}.")

    def test_resuming_keeps_the_overview_map_and_pr_history_without_redoing_them(self) -> None:
        cached = self.partial_cache()
        graph = pipeline.run_pipeline(REPO)
        self.assertEqual(self.map_inputs, [])
        self.miner.assert_not_called()
        self.assertEqual(graph["overview"], "Cached overview.")
        self.assertEqual(graph["annotations"], cached["annotations"])
        self.assertEqual(next(n for n in graph["nodes"] if n["id"] == HUB)["annotations"], ["ann_001"])

    def test_resuming_mines_prs_again_when_the_earlier_run_never_finished_that(self) -> None:
        self.partial_cache(history_complete=False, annotations=[])
        pipeline.run_pipeline(REPO)
        self.miner.assert_called_once()

    def test_a_resumed_run_opens_on_the_cached_graph_and_is_core_ready_at_once(self) -> None:
        self.partial_cache()
        reporter = Reporter()
        seen = []
        real_publish = reporter.publish
        reporter.publish = lambda graph: (seen.append((len(self.summarized(graph)), bool(graph["architecture"]))), real_publish(graph))[1]
        pipeline.run_pipeline(REPO, reporter=reporter)
        self.assertEqual(seen[0], (14, True))
        self.assertEqual(reporter.snapshot()["phase"], "done")

    def test_a_failed_resume_still_returns_the_cached_graph(self) -> None:
        self.partial_cache()
        self.fail_background = True
        self.core_written.set()
        graph = pipeline.run_pipeline(REPO)
        self.assertFalse(graph["complete"])
        self.assertEqual(len(self.summarized(graph)), 14)

    def test_a_cache_from_before_this_change_counts_as_complete(self) -> None:
        cached = self.partial_cache()
        del cached["complete"], cached["history_complete"]
        self.cache_file.write_text(json.dumps(cached))
        self.assertEqual(pipeline.run_pipeline(REPO), cached)
        self.assertEqual(self.batches, [])

    def test_a_forced_refresh_starts_over_instead_of_resuming(self) -> None:
        self.partial_cache()
        graph = pipeline.run_pipeline(REPO, force_refresh=True)
        self.assertEqual(sorted(name for batch in self.batches for name in batch), FILES)
        self.assertEqual(graph["overview"], "A demo project.")


class MemoryTests(PipelineCase):
    def asked(self) -> list[str]:
        return sorted(name for batch in self.batches for name in batch)

    def test_tests_fixtures_and_docs_are_shown_but_never_sent_to_the_model(self) -> None:
        extra = {"tests/test_f00.py": "test", "docs/guide.md": "docs", "fixtures/users.json": "fixture"}
        for path in extra:
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text(BODY)
        everything = nodes_for(FILES + list(extra))
        with mock.patch.object(pipeline, "parse_structure", lambda url, workdir, reporter=None: (self.repo, everything)):
            graph = pipeline.run_pipeline(REPO)
        self.assertEqual(self.asked(), FILES)
        summaries = {n["id"]: n["summary"] for n in graph["nodes"]}
        for path, reason in extra.items():
            self.assertEqual(summaries[path], SKIPPED_SUMMARIES[reason])
        self.assertTrue(graph["complete"])

    def test_a_second_analysis_asks_only_about_the_file_that_changed(self) -> None:
        first = pipeline.run_pipeline(REPO)
        self.batches.clear()
        (self.repo / FILES[5]).write_text(BODY + "added = True\n")
        second = pipeline.run_pipeline(REPO, force_refresh=True)
        self.assertEqual(self.asked(), [FILES[5]])
        self.assertEqual(self.summarized(second), set(FILES))
        self.assertEqual(second["nodes"], first["nodes"])
        self.assertTrue(second["complete"])

    def test_a_second_analysis_of_an_unchanged_repository_asks_about_no_file(self) -> None:
        pipeline.run_pipeline(REPO)
        self.batches.clear()
        graph = pipeline.run_pipeline(REPO, force_refresh=True)
        self.assertEqual(self.batches, [])
        self.assertEqual(self.summarized(graph), set(FILES))
        self.assertEqual(len(self.map_inputs), 2)
        self.assertEqual(self.summarized(self.map_inputs[1]), set(FILES))

    def test_a_run_that_stops_early_keeps_the_summaries_it_paid_for(self) -> None:
        self.fail_background = True
        pipeline.run_pipeline(REPO)
        done = self.asked()
        self.assertTrue(0 < len(done) < len(FILES))
        self.fail_background = False
        self.batches.clear()
        graph = pipeline.run_pipeline(REPO, force_refresh=True)
        self.assertEqual(self.asked(), sorted(set(FILES) - set(done)))
        self.assertEqual(self.summarized(graph), set(FILES))

    def test_a_run_that_fails_before_the_core_still_keeps_what_was_summarized(self) -> None:
        stand_in = pipeline.summarize_batch

        def fail_second(tier, batch):
            if self.batches:
                raise LLMBillingError("The model account is out of credit.")
            return stand_in(tier, batch)

        for path in FILES:
            (self.repo / path).write_text(BODY * 40)
        with mock.patch.object(pipeline, "summarize_batch", fail_second), mock.patch.object(pipeline, "LLM_CONCURRENCY", 1):
            with self.assertRaises(LLMBillingError):
                pipeline.run_pipeline(REPO)
        self.assertFalse(self.cache_file.exists())
        done = self.asked()
        self.assertTrue(0 < len(done) < len(self.core()))
        self.batches.clear()
        self.core_written.set()
        pipeline.run_pipeline(REPO)
        self.assertEqual(self.asked(), sorted(set(FILES) - set(done)))

    def test_a_summary_the_model_failed_to_give_is_asked_for_again(self) -> None:
        stand_in = pipeline.summarize_batch

        def lose_one(tier, batch):
            result = stand_in(tier, batch)
            if FILES[3] in result:
                result[FILES[3]] = SUMMARY_UNAVAILABLE
            return result

        with mock.patch.object(pipeline, "summarize_batch", lose_one):
            pipeline.run_pipeline(REPO)
        self.batches.clear()
        pipeline.run_pipeline(REPO, force_refresh=True)
        self.assertEqual(self.asked(), [FILES[3]])

    def test_a_damaged_memory_file_is_ignored(self) -> None:
        self.cache.mkdir()
        pipeline.memo_path_for("octo", "demo").write_text("{not json")
        pipeline.run_pipeline(REPO)
        self.assertEqual(self.asked(), FILES)

    def test_a_file_that_was_deleted_is_dropped_from_the_memory(self) -> None:
        pipeline.run_pipeline(REPO)
        kept = FILES[:-1]
        with mock.patch.object(pipeline, "parse_structure", lambda url, workdir, reporter=None: (self.repo, nodes_for(kept))):
            pipeline.run_pipeline(REPO, force_refresh=True)
        memory = json.loads(pipeline.memo_path_for("octo", "demo").read_text())
        self.assertEqual(sorted(memory), kept)


class FakeJob:
    id = "job-1"
    status = "pending"
    stage = ""


class RouteTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.start_job = mock.Mock(return_value=FakeJob())
        patches = [
            mock.patch.object(limits, "COUNTER_PATH", self.dir / "usage_counters.json"),
            mock.patch.dict(limits._memory, {"date": "", "counts": {}}, clear=True),
            mock.patch.dict(os.environ, {"DAILY_ANALYSIS_CAP": "3"}),
            mock.patch.object(pipeline, "CACHE_DIR", self.dir),
            mock.patch.object(main, "start_job", self.start_job),
            mock.patch.dict(jobs._jobs, {}, clear=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.client = TestClient(main.app)

    def cache_graph(self, **changes) -> None:
        graph = {
            "repo_url": REPO, "overview": "A demo.", "resolver_version": pipeline.RESOLVER_VERSION, "architecture": None, "annotations": [],
            "nodes": [{"id": "app.py", "type": "file", "parent": None, "summary": "", "dependencies": [], "annotations": []}],
            **changes,
        }
        (self.dir / "octo__demo.json").write_text(json.dumps(graph))

    def running_job(self, repo_url: str = REPO) -> jobs.Job:
        job = jobs.Job(id="live-1", repo_url=repo_url, status="running")
        job.reporter.queue = SummaryQueue()
        jobs._jobs[job.id] = job
        return job

    def test_opening_a_partial_cache_starts_a_job_that_is_not_counted(self) -> None:
        self.cache_graph(complete=False)
        response = self.client.post("/api/analyze", json={"repo_url": REPO})
        self.assertEqual(response.json()["job_id"], "job-1")
        self.start_job.assert_called_once_with(REPO)
        self.assertEqual(limits.used(limits.ANALYSIS), 0)

    def test_a_complete_cache_still_opens_without_a_job(self) -> None:
        self.cache_graph(complete=True)
        response = self.client.post("/api/analyze", json={"repo_url": REPO})
        self.assertEqual(response.json()["status"], "done")
        self.assertTrue(response.json()["graph"]["complete"])
        self.start_job.assert_not_called()

    def test_a_second_open_joins_the_job_that_is_already_running(self) -> None:
        self.running_job("https://github.com/Octo/Demo.git")
        for body in ({"repo_url": REPO}, {"repo_url": REPO, "force_refresh": True}):
            response = self.client.post("/api/analyze", json=body)
            self.assertEqual(response.json()["job_id"], "live-1")
        self.start_job.assert_not_called()
        self.assertEqual(limits.used(limits.ANALYSIS), 0)

    def test_a_finished_job_is_not_joined(self) -> None:
        self.running_job().status = "done"
        self.client.post("/api/analyze", json={"repo_url": REPO})
        self.start_job.assert_called_once_with(REPO, force_refresh=False, counted=True)

    def test_a_poll_reports_the_phase_and_an_incomplete_graph(self) -> None:
        job = self.running_job()
        job.reporter.publish({"nodes": [], "annotations": [], "complete": False})
        job.reporter.set_phase("core_ready")
        body = self.client.get(f"/api/analyze/{job.id}").json()
        self.assertEqual(body["phase"], "core_ready")
        self.assertEqual(body["progress"]["phase"], "core_ready")
        self.assertFalse(body["graph"]["complete"])
        self.assertEqual(
            [stage["key"] for stage in body["progress"]["stages"]],
            ["clone", "imports", "overview", "core", "map", "background", "history"],
        )

    def test_prioritize_moves_a_waiting_file_to_the_front(self) -> None:
        job = self.running_job()
        job.reporter.queue.load([("source", (f"src/f{i}.py", BODY, [])) for i in range(12)])
        response = self.client.post(f"/api/analyze/{job.id}/prioritize", json={"path": "src/f11.py"})
        self.assertEqual(response.json(), {"queued": True})
        self.assertEqual(job.reporter.queue.next_batch()[1][0][0], "src/f11.py")

    def test_prioritize_says_so_when_the_file_is_not_waiting(self) -> None:
        job = self.running_job()
        job.reporter.queue.load([])
        response = self.client.post(f"/api/analyze/{job.id}/prioritize", json={"path": "src/done.py"})
        self.assertEqual(response.json(), {"queued": False})

    def test_prioritize_for_an_unknown_job_is_a_404(self) -> None:
        response = self.client.post("/api/analyze/nope/prioritize", json={"path": "a.py"})
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
