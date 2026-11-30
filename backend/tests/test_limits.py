"""The daily caps: the counters themselves, and where the API counts.

Run from backend/:  python -m unittest discover -s tests -v

Nothing here reaches the network or the model. The counter file and the
analysis cache are pointed at a temp dir, and the job runner and the model
calls are replaced with stand-ins.
"""

import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app import limits, main, pipeline, rationale_store
from app.errors import DailyCapError, RepoCloneError

# 18:00 UTC on a winter day is 13:00 Eastern: comfortably mid-day.
NOON = datetime(2026, 1, 15, 18, 0, tzinfo=timezone.utc)


class CounterCase(unittest.TestCase):
    """Points the counter file at a temp dir and clears the in-memory copy."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        patches = [
            mock.patch.object(limits, "COUNTER_PATH", self.dir / "usage_counters.json"),
            mock.patch.dict(limits._memory, {"date": "", "counts": {}}, clear=True),
            mock.patch.dict(os.environ, {"DAILY_ANALYSIS_CAP": "3", "DAILY_QUESTION_CAP": "2"}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)


class DailyCounterTests(CounterCase):
    def test_under_the_cap_each_reserve_takes_a_slot(self) -> None:
        limits.reserve(limits.ANALYSIS, NOON)
        limits.reserve(limits.ANALYSIS, NOON)
        self.assertEqual(limits.used(limits.ANALYSIS, NOON), 2)

    def test_at_the_cap_the_next_reserve_is_refused(self) -> None:
        for _ in range(3):
            limits.reserve(limits.ANALYSIS, NOON)
        with self.assertRaises(DailyCapError) as caught:
            limits.reserve(limits.ANALYSIS, NOON)
        self.assertEqual(caught.exception.http_status, 429)
        self.assertIn("daily limit for new analyses", str(caught.exception))
        self.assertIn("already analyzed still open", str(caught.exception))
        self.assertIn("tomorrow", str(caught.exception))
        self.assertEqual(limits.used(limits.ANALYSIS, NOON), 3)

    def test_the_two_caps_are_counted_separately(self) -> None:
        for _ in range(2):
            limits.reserve(limits.QUESTION, NOON)
        with self.assertRaises(DailyCapError):
            limits.reserve(limits.QUESTION, NOON)
        limits.reserve(limits.ANALYSIS, NOON)  # unaffected by the full question cap

    def test_defaults_apply_when_the_variables_are_unset_or_invalid(self) -> None:
        with mock.patch.dict(os.environ, {"DAILY_QUESTION_CAP": "plenty"}):
            os.environ.pop("DAILY_ANALYSIS_CAP")
            self.assertEqual(limits.cap_for(limits.ANALYSIS), 20)
            with self.assertLogs("repo_explorer.limits", level="WARNING"):
                self.assertEqual(limits.cap_for(limits.QUESTION), 300)

    def test_a_cap_of_zero_refuses_everything(self) -> None:
        with mock.patch.dict(os.environ, {"DAILY_ANALYSIS_CAP": "0"}):
            with self.assertRaises(DailyCapError):
                limits.reserve(limits.ANALYSIS, NOON)

    def test_the_count_resets_at_midnight_eastern_not_midnight_utc(self) -> None:
        for _ in range(3):
            limits.reserve(limits.ANALYSIS, NOON)
        # 02:00 UTC the next day is still 21:00 Eastern on the same day.
        same_eastern_day = datetime(2026, 1, 16, 2, 0, tzinfo=timezone.utc)
        with self.assertRaises(DailyCapError):
            limits.reserve(limits.ANALYSIS, same_eastern_day)
        # 05:00 UTC is midnight Eastern (UTC-5 in January): a new day.
        after_midnight = datetime(2026, 1, 16, 5, 0, tzinfo=timezone.utc)
        limits.reserve(limits.ANALYSIS, after_midnight)
        self.assertEqual(limits.used(limits.ANALYSIS, after_midnight), 1)

    def test_eastern_date_follows_daylight_time(self) -> None:
        # In July Eastern is UTC-4, so midnight falls at 04:00 UTC.
        self.assertEqual(limits.eastern_date(datetime(2026, 7, 10, 3, 59, tzinfo=timezone.utc)), "2026-07-09")
        self.assertEqual(limits.eastern_date(datetime(2026, 7, 10, 4, 0, tzinfo=timezone.utc)), "2026-07-10")
        self.assertEqual(limits.eastern_date(datetime(2026, 1, 10, 4, 59, tzinfo=timezone.utc)), "2026-01-09")
        self.assertEqual(limits.eastern_date(datetime(2026, 1, 10, 5, 0, tzinfo=timezone.utc)), "2026-01-10")

    def test_the_rule_based_offset_matches_the_time_zone_database(self) -> None:
        from datetime import timedelta
        from zoneinfo import ZoneInfo

        eastern = ZoneInfo("America/New_York")
        moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
        while moment.year == 2026:
            self.assertEqual(limits._eastern_offset(moment), moment.astimezone(eastern).utcoffset(), moment)
            moment += timedelta(minutes=30)

    def test_the_count_survives_a_process_restart(self) -> None:
        for _ in range(3):
            limits.reserve(limits.ANALYSIS, NOON)
        limits._memory.update({"date": "", "counts": {}})  # what a fresh process starts with
        with self.assertRaises(DailyCapError):
            limits.reserve(limits.ANALYSIS, NOON)

    def test_a_deleted_or_corrupt_file_does_not_lower_the_count(self) -> None:
        for _ in range(3):
            limits.reserve(limits.ANALYSIS, NOON)
        limits.COUNTER_PATH.write_text("{not json")
        with self.assertRaises(DailyCapError):
            limits.reserve(limits.ANALYSIS, NOON)
        limits.COUNTER_PATH.unlink()
        with self.assertRaises(DailyCapError):
            limits.reserve(limits.ANALYSIS, NOON)

    def test_an_unwritable_directory_still_enforces_the_cap_in_memory(self) -> None:
        blocker = self.dir / "a-file-not-a-directory"
        blocker.write_text("")
        with mock.patch.object(limits, "COUNTER_PATH", blocker / "usage_counters.json"):
            with self.assertLogs("repo_explorer.limits", level="WARNING"):
                for _ in range(3):
                    limits.reserve(limits.ANALYSIS, NOON)
            with self.assertRaises(DailyCapError), self.assertLogs("repo_explorer.limits", level="WARNING"):
                limits.reserve(limits.ANALYSIS, NOON)

    def test_the_file_is_whole_json_and_no_temp_files_are_left(self) -> None:
        limits.reserve(limits.ANALYSIS, NOON)
        limits.reserve(limits.QUESTION, NOON)
        self.assertEqual(
            json.loads(limits.COUNTER_PATH.read_text()),
            {"date": "2026-01-15", "counts": {"analysis": 1, "question": 1}},
        )
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["usage_counters.json", "usage_counters.lock"])

    def test_release_gives_a_slot_back_and_never_goes_below_zero(self) -> None:
        limits.release(limits.ANALYSIS, NOON)
        self.assertEqual(limits.used(limits.ANALYSIS, NOON), 0)
        for _ in range(3):
            limits.reserve(limits.ANALYSIS, NOON)
        limits.release(limits.ANALYSIS, NOON)
        limits.reserve(limits.ANALYSIS, NOON)
        with self.assertRaises(DailyCapError):
            limits.reserve(limits.ANALYSIS, NOON)

    def test_requests_arriving_together_cannot_both_take_the_last_slot(self) -> None:
        with mock.patch.dict(os.environ, {"DAILY_ANALYSIS_CAP": "5"}):
            start = threading.Barrier(40)
            outcomes: list[bool] = []

            def attempt() -> None:
                start.wait()
                try:
                    limits.reserve(limits.ANALYSIS, NOON)
                    outcomes.append(True)
                except DailyCapError:
                    outcomes.append(False)

            threads = [threading.Thread(target=attempt) for _ in range(40)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(outcomes.count(True), 5)
            self.assertEqual(outcomes.count(False), 35)
            self.assertEqual(limits.used(limits.ANALYSIS, NOON), 5)


REPO = "https://github.com/octo/demo"
GRAPH = {
    "repo_url": REPO,
    "overview": "A demo.",
    "resolver_version": pipeline.RESOLVER_VERSION,
    "nodes": [
        {"id": "app.py", "type": "file", "parent": None, "summary": "Entry point.", "dependencies": [], "annotations": []},
        {"id": "notes.txt", "type": "file", "parent": None, "summary": "Notes.", "dependencies": [], "annotations": []},
    ],
    "annotations": [],
    "architecture": None,
}
MAP = {"groups": [], "nodes": [], "edges": []}


class FakeJob:
    id = "job-1"
    status = "pending"
    stage = ""


class ApiCase(CounterCase):
    """The API over a temp cache dir, with the job runner and every model
    call replaced, so a test can count how often each would have run."""

    def setUp(self) -> None:
        super().setUp()
        self.cache = self.dir / "cache"
        self.cache.mkdir()
        self.start_job = mock.Mock(return_value=FakeJob())
        self.answer = mock.Mock(return_value="Because.")
        patches = [
            mock.patch.object(pipeline, "CACHE_DIR", self.cache),
            mock.patch.object(rationale_store, "CACHE_DIR", self.cache),
            mock.patch.object(main, "start_job", self.start_job),
            mock.patch.object(main, "explain_project", self.answer),
            mock.patch.object(main, "explain_file", self.answer),
            mock.patch.object(main, "explain_selection", self.answer),
            mock.patch.object(main, "explain_architecture", mock.Mock(return_value=("Q", "A", None))),
            mock.patch.object(main.github_client, "file_contents", lambda owner, name, path: "def f():\n    return 1\n"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.client = TestClient(main.app)

    def cache_graph(self, **changes) -> None:
        (self.cache / "octo__demo.json").write_text(json.dumps({**GRAPH, **changes}))

    def analyze(self, **body):
        return self.client.post("/api/analyze", json={"repo_url": REPO, **body})

    def analyses_used(self) -> int:
        return limits.used(limits.ANALYSIS)

    def questions_used(self) -> int:
        return limits.used(limits.QUESTION)


class AnalysisCapTests(ApiCase):
    def test_a_repo_with_no_cached_graph_is_counted(self) -> None:
        response = self.analyze()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.analyses_used(), 1)
        self.start_job.assert_called_once_with(REPO, force_refresh=False, counted=True)

    def test_opening_a_cached_repo_is_not_counted(self) -> None:
        self.cache_graph()
        for _ in range(5):  # more opens than the cap of 3 allows analyses
            response = self.analyze()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["status"], "done")
        self.assertEqual(self.analyses_used(), 0)
        self.start_job.assert_not_called()

    def test_a_force_refresh_of_a_cached_repo_is_counted(self) -> None:
        self.cache_graph()
        response = self.analyze(force_refresh=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.analyses_used(), 1)
        self.start_job.assert_called_once_with(REPO, force_refresh=True, counted=True)

    def test_the_edges_only_refresh_is_not_counted(self) -> None:
        self.cache_graph(resolver_version=pipeline.RESOLVER_VERSION - 1)
        response = self.analyze()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.analyses_used(), 0)
        self.start_job.assert_called_once_with(REPO, refresh_edges_only=True)

    def test_at_the_cap_a_new_analysis_gets_429_and_no_job_starts(self) -> None:
        for _ in range(3):
            self.assertEqual(self.analyze().status_code, 200)
        self.start_job.reset_mock()
        response = self.analyze()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(
            response.json()["detail"],
            "The daily limit for new analyses has been reached. Repositories that were already "
            "analyzed still open. New analyses are available again tomorrow.",
        )
        self.start_job.assert_not_called()
        self.assertEqual(self.analyze(force_refresh=True).status_code, 429)

    def test_at_the_cap_a_cached_repo_still_opens(self) -> None:
        for _ in range(3):
            self.analyze()
        self.cache_graph()
        response = self.analyze()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "done")

    def test_a_bad_url_is_rejected_before_it_is_counted(self) -> None:
        response = self.client.post("/api/analyze", json={"repo_url": "not a repo"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.analyses_used(), 0)

    def test_the_synchronous_route_counts_like_the_job_route(self) -> None:
        with mock.patch.object(main, "run_pipeline", return_value=GRAPH) as run:
            self.assertEqual(self.client.get("/api/graph", params={"repo_url": REPO}).status_code, 200)
            self.assertEqual(self.analyses_used(), 1)
            self.cache_graph()
            self.assertEqual(self.client.get("/api/graph", params={"repo_url": REPO}).status_code, 200)
            self.assertEqual(self.analyses_used(), 1)
            run.assert_called_once()

    def test_the_synchronous_route_is_refused_at_the_cap(self) -> None:
        for _ in range(3):
            self.analyze()
        with mock.patch.object(main, "run_pipeline") as run:
            self.assertEqual(self.client.get("/api/graph", params={"repo_url": REPO}).status_code, 429)
            run.assert_not_called()

    def test_the_fixture_demo_is_never_counted(self) -> None:
        for _ in range(3):
            self.analyze()
        self.assertEqual(self.client.get("/api/graph").status_code, 200)


class JobSlotTests(CounterCase):
    """A counted job that fails before any model call hands its slot back."""

    def run_job(self, pipeline_stub) -> None:
        from app import jobs

        limits.reserve(limits.ANALYSIS)
        with mock.patch.object(jobs, "run_pipeline", pipeline_stub):
            job = jobs.start_job(REPO, counted=True)
            for thread in threading.enumerate():
                if thread is not threading.current_thread() and thread.daemon:
                    thread.join(timeout=5)
        self.assertEqual(job.status, "error")

    def test_a_run_that_fails_before_any_model_call_returns_its_slot(self) -> None:
        def fail(*args, **kwargs):
            raise RepoCloneError("No such repository.")

        self.run_job(fail)
        self.assertEqual(limits.used(limits.ANALYSIS), 0)

    def test_a_run_that_fails_after_a_model_call_keeps_its_slot(self) -> None:
        from app import llm

        def fail(*args, **kwargs):
            llm._meter.get().started()  # what call_llm records as it begins
            raise RepoCloneError("Failed part way.")

        self.run_job(fail)
        self.assertEqual(limits.used(limits.ANALYSIS), 1)


class QuestionCapTests(ApiCase):
    def ask_project(self):
        return self.client.post("/api/repos/octo/demo/project-rationales", json={"question": "Why?"})

    def test_each_new_answer_is_counted(self) -> None:
        self.cache_graph(architecture=MAP)
        self.assertEqual(self.ask_project().status_code, 200)
        self.client.post("/api/repos/octo/demo/file-rationales", json={"path": "app.py"})
        self.assertEqual(self.questions_used(), 2)
        self.assertEqual(self.analyses_used(), 0)

    def test_line_and_map_questions_are_counted(self) -> None:
        self.cache_graph(architecture=MAP)
        line = self.client.post("/api/repos/octo/demo/rationales", json={"path": "app.py", "start_line": 1, "end_line": 2})
        self.assertEqual(line.status_code, 200)
        self.assertEqual(self.client.post("/api/repos/octo/demo/architecture-rationales", json={}).status_code, 200)
        self.assertEqual(self.questions_used(), 2)

    def test_stored_answers_are_read_without_being_counted(self) -> None:
        self.cache_graph()
        self.ask_project()
        for _ in range(5):
            stored = self.client.get("/api/repos/octo/demo/project-rationales")
            self.assertEqual(len(stored.json()), 1)
        self.assertEqual(self.questions_used(), 1)

    def test_at_the_cap_a_new_question_gets_429_and_no_model_call(self) -> None:
        self.cache_graph()
        self.ask_project()
        self.ask_project()
        self.answer.reset_mock()
        response = self.ask_project()
        self.assertEqual(response.status_code, 429)
        self.assertIn("daily limit for new questions", response.json()["detail"])
        self.answer.assert_not_called()
        self.assertEqual(len(self.client.get("/api/repos/octo/demo/project-rationales").json()), 2)

    def test_a_request_that_fails_validation_is_not_counted(self) -> None:
        self.assertEqual(self.ask_project().status_code, 404)  # repo not analyzed
        self.cache_graph()
        missing = self.client.post("/api/repos/octo/demo/file-rationales", json={"path": "nope.py"})
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(self.questions_used(), 0)

    def test_function_explainers_count_once_then_come_from_storage(self) -> None:
        self.cache_graph()
        explained = [{"path": "app.py", "name": "f", "kind": "function", "line": 1, "end_line": 2, "explanation": "Returns one."}]
        with mock.patch.object(main, "explain_symbols", return_value=explained) as explain:
            for _ in range(4):
                response = self.client.post("/api/repos/octo/demo/symbol-explainers", json={"path": "app.py"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()[0]["explanation"], "Returns one.")
            explain.assert_called_once()
        self.assertEqual(self.questions_used(), 1)

    def test_a_file_with_nothing_to_explain_is_not_counted(self) -> None:
        self.cache_graph()
        with mock.patch.object(main, "explain_symbols") as explain:
            response = self.client.post("/api/repos/octo/demo/symbol-explainers", json={"path": "notes.txt"})
            self.assertEqual(response.json(), [])
            explain.assert_not_called()
        self.assertEqual(self.questions_used(), 0)

    def test_function_explainers_are_refused_at_the_cap(self) -> None:
        self.cache_graph()
        self.ask_project()
        self.ask_project()
        with mock.patch.object(main, "explain_symbols") as explain:
            response = self.client.post("/api/repos/octo/demo/symbol-explainers", json={"path": "app.py"})
            self.assertEqual(response.status_code, 429)
            explain.assert_not_called()

    def test_building_a_map_is_counted_and_a_stored_map_is_not(self) -> None:
        self.cache_graph()
        with mock.patch.object(main, "ensure_architecture", return_value=MAP):
            self.assertEqual(self.client.post("/api/repos/octo/demo/architecture", json={}).status_code, 200)
            self.assertEqual(self.questions_used(), 1)
            self.cache_graph(architecture=MAP)
            self.assertEqual(self.client.post("/api/repos/octo/demo/architecture", json={}).status_code, 200)
            self.assertEqual(self.questions_used(), 1)
            self.client.post("/api/repos/octo/demo/architecture", json={"force_refresh": True})
            self.assertEqual(self.questions_used(), 2)


if __name__ == "__main__":
    unittest.main()
