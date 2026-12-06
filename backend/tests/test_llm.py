"""The model client: what it sends, how it reads errors, and its guards.

Run from backend/:  python -m unittest discover -s tests -v

No test here reaches the Claude API. The SDK client is replaced with a
stand-in that records the request and replays a canned stream or error.
"""

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import mock

import anthropic
import httpx2

from app import llm
from app.errors import LLMBillingError, LLMConfigError, LLMTransientError, PipelineError, PromptTooLargeError


def message(text: str = "an answer", input_tokens: int = 1000, output_tokens: int = 200, stop_reason: str = "end_turn"):
    return SimpleNamespace(
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
        stop_reason=stop_reason,
        usage=SimpleNamespace(
            input_tokens=input_tokens, output_tokens=output_tokens, cache_creation_input_tokens=0, cache_read_input_tokens=None
        ),
    )


class FakeStream:
    def __init__(self, final) -> None:
        self.final = final
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.closed = True

    def __iter__(self):
        return iter([SimpleNamespace(type="ping")] * 3)

    def get_final_message(self):
        return self.final


class FakeClient:
    """Replays `outcomes` in order: a message to return, or an error to raise."""

    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[dict] = []
        self.messages = SimpleNamespace(stream=self.stream)

    def stream(self, **request):
        self.requests.append(request)
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return FakeStream(outcome)


def api_error(status: int, text: str = "something", headers: dict | None = None, cls=None, code: str | None = None):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx2.Response(status, headers=headers or {}, request=request)
    error = {"type": "error", "error": {"type": "x", "message": text}}
    if code:
        error["error"]["details"] = {"error_code": code}
    by_status = {
        400: anthropic.BadRequestError,
        401: anthropic.AuthenticationError,
        403: anthropic.PermissionDeniedError,
        404: anthropic.NotFoundError,
        429: anthropic.RateLimitError,
        500: anthropic.InternalServerError,
        529: anthropic.OverloadedError,
    }
    return (cls or by_status.get(status, anthropic.APIStatusError))(text, response=response, body=error)


class ClientCase(unittest.TestCase):
    def use(self, *outcomes) -> FakeClient:
        client = FakeClient(*outcomes)
        patch = mock.patch.object(llm, "_client", lambda: client)
        patch.start()
        self.addCleanup(patch.stop)
        return client


class RequestTests(ClientCase):
    def test_returns_the_text_and_leaves_out_thinking(self) -> None:
        self.use(message("the answer"))
        self.assertEqual(llm.call_llm("hello"), "the answer")

    def test_every_request_carries_the_model_and_a_token_budget(self) -> None:
        client = self.use(message())
        llm.call_llm("hello")
        llm.call_llm("hello", max_tokens=1500)
        self.assertEqual(client.requests[0]["model"], llm.DEFAULT_MODEL)
        self.assertEqual(client.requests[0]["max_tokens"], llm.DEFAULT_MAX_TOKENS)
        self.assertEqual(client.requests[1]["max_tokens"], 1500)
        self.assertEqual(client.requests[0]["messages"], [{"role": "user", "content": "hello"}])

    def test_think_maps_onto_effort(self) -> None:
        client = self.use(message())
        llm.call_llm("hello", think="low")
        llm.call_llm("hello", think="high")
        llm.call_llm("hello")
        self.assertEqual(client.requests[0]["output_config"], {"effort": "low"})
        self.assertEqual(client.requests[1]["output_config"], {"effort": "high"})
        self.assertNotIn("output_config", client.requests[2])

    def test_sampling_and_thinking_parameters_are_not_sent_unless_thinking_is_turned_off(self) -> None:
        client = self.use(message())
        llm.call_llm("hello", temperature=0.2, think="low")
        self.assertEqual(set(client.requests[0]), {"model", "max_tokens", "messages", "output_config"})

    def test_think_off_turns_thinking_off_at_low_effort(self) -> None:
        client = self.use(message())
        llm.call_llm("hello", think=llm.THINKING_OFF)
        self.assertEqual(client.requests[0]["thinking"], {"type": "disabled"})
        self.assertEqual(client.requests[0]["output_config"], {"effort": "low"})

    def test_a_stream_past_the_deadline_is_abandoned_as_transient(self) -> None:
        self.use(message())
        with mock.patch.object(llm, "CALL_DEADLINE_SECONDS", -1):
            with self.assertRaises(LLMTransientError):
                llm.call_llm("hello")

    def test_a_refusal_with_no_text_is_an_error(self) -> None:
        self.use(message("", stop_reason="refusal"))
        with self.assertRaises(PipelineError):
            llm.call_llm("hello")

    def test_a_missing_key_is_a_configuration_error(self) -> None:
        with mock.patch.object(llm, "_client_instance", None), mock.patch.dict("os.environ", clear=True):
            with self.assertRaises(LLMConfigError) as caught:
                llm.call_llm("hello")
        self.assertIn("ANTHROPIC_API_KEY", str(caught.exception))


class ErrorTranslationTests(ClientCase):
    def raised(self, error: Exception) -> PipelineError:
        self.use(error)
        with self.assertRaises(PipelineError) as caught:
            llm.call_llm("hello")
        return caught.exception

    def test_a_rejected_key_will_not_fix_itself(self) -> None:
        for status in (401, 403):
            error = self.raised(api_error(status, "invalid x-api-key"))
            self.assertIsInstance(error, LLMConfigError)
            self.assertIn("ANTHROPIC_API_KEY", str(error))

    def test_an_unknown_model_will_not_fix_itself(self) -> None:
        error = self.raised(api_error(404, "model: claude-nope"))
        self.assertIsInstance(error, LLMConfigError)
        self.assertIn(llm.DEFAULT_MODEL, str(error))

    def test_no_credit_will_not_fix_itself_in_any_form_it_arrives(self) -> None:
        forms = [
            api_error(402, "payment required"),
            api_error(400, "Your credit balance is too low to access the Anthropic API."),
            api_error(400, "This workspace has reached its spend limit."),
            api_error(429, "You have reached your API usage limits", cls=anthropic.EnforcedSpendLimitReachedError),
        ]
        for form in forms:
            error = self.raised(form)
            self.assertIsInstance(error, LLMBillingError, form)
            self.assertNotIsInstance(error, LLMTransientError)
            self.assertIn("credit", str(error))

    def test_a_rate_limit_clears_and_carries_the_wait_it_was_given(self) -> None:
        error = self.raised(api_error(429, "rate limited", headers={"retry-after": "17"}))
        self.assertIsInstance(error, LLMTransientError)
        self.assertEqual(error.retry_after, 17.0)
        self.assertIsNone(self.raised(api_error(429, "rate limited")).retry_after)

    def test_overload_and_server_faults_clear(self) -> None:
        for status in (500, 529):
            self.assertIsInstance(self.raised(api_error(status, "overloaded")), LLMTransientError)

    def test_a_dropped_connection_clears(self) -> None:
        request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
        self.assertIsInstance(self.raised(anthropic.APITimeoutError(request)), LLMTransientError)
        self.assertIsInstance(self.raised(anthropic.APIConnectionError(request=request)), LLMTransientError)

    def test_an_ordinary_bad_request_is_neither(self) -> None:
        error = self.raised(api_error(400, "messages: something malformed"))
        self.assertNotIsInstance(error, (LLMTransientError, LLMConfigError))


class RetryTests(ClientCase):
    def test_a_transient_failure_is_retried_after_the_wait_the_api_asked_for(self) -> None:
        client = self.use(api_error(429, "rate limited", headers={"retry-after": "9"}), message("second time"))
        with mock.patch.object(llm.time, "sleep") as sleep:
            self.assertEqual(llm.call_with_retry(lambda: llm.call_llm("hello")), "second time")
        sleep.assert_called_once_with(9.0)
        self.assertEqual(len(client.requests), 2)

    def test_without_a_stated_wait_the_backoff_is_exponential(self) -> None:
        self.use(api_error(529, "overloaded"))
        with mock.patch.object(llm.time, "sleep") as sleep:
            with self.assertRaises(LLMTransientError):
                llm.call_with_retry(lambda: llm.call_llm("hello"), max_retries=4)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2, 4])

    def test_a_very_long_stated_wait_is_capped(self) -> None:
        self.use(api_error(429, "rate limited", headers={"retry-after": "3600"}), message())
        with mock.patch.object(llm.time, "sleep") as sleep:
            llm.call_with_retry(lambda: llm.call_llm("hello"))
        sleep.assert_called_once_with(llm._MAX_RETRY_WAIT_SECONDS)

    def test_errors_that_will_not_fix_themselves_are_not_retried(self) -> None:
        for error in (api_error(401, "bad key"), api_error(402, "pay"), api_error(404, "model: x")):
            client = self.use(error)
            with mock.patch.object(llm.time, "sleep") as sleep:
                with self.assertRaises(PipelineError):
                    llm.call_with_retry(lambda: llm.call_llm("hello"))
            sleep.assert_not_called()
            self.assertEqual(len(client.requests), 1)


class PromptSizeTests(ClientCase):
    def test_a_prompt_over_the_ceiling_is_refused_without_being_sent(self) -> None:
        client = self.use(message())
        too_long = "x" * int(llm.MAX_PROMPT_TOKENS * llm._BYTES_PER_TOKEN_FLOOR + 10)
        with self.assertRaises(PromptTooLargeError):
            llm.call_llm(too_long)
        self.assertEqual(client.requests, [])

    def test_the_estimate_counts_bytes_so_wide_characters_weigh_more(self) -> None:
        self.assertEqual(llm.estimate_tokens("abcd"), 2)
        self.assertEqual(llm.estimate_tokens("日本語"), 5)

    def test_the_estimate_never_undercounts_ordinary_text(self) -> None:
        # Real text runs three to four characters a token; the estimate
        # assumes two, so it is always the larger number.
        prose = "The quick brown fox jumps over the lazy dog. " * 100
        self.assertGreater(llm.estimate_tokens(prose), len(prose) / 3)

    def test_a_batch_that_fits_is_left_whole(self) -> None:
        items = ["a" * 100, "b" * 100, "c" * 100]
        self.assertEqual(llm.split_to_fit(items, "".join), [items])
        self.assertEqual(llm.split_to_fit([], "".join), [])

    def test_a_batch_over_the_ceiling_is_split_until_every_part_fits(self) -> None:
        each = int(llm.MAX_PROMPT_TOKENS * llm._BYTES_PER_TOKEN_FLOOR * 0.4)
        items = [letter * each for letter in "abcdefg"]
        parts = llm.split_to_fit(items, "".join)
        self.assertGreater(len(parts), 1)
        self.assertEqual([item for part in parts for item in part], items)  # nothing lost, order kept
        for part in parts:
            self.assertTrue(llm.fits("".join(part)))


class MeterTests(ClientCase):
    def test_tokens_and_cost_add_up_across_calls(self) -> None:
        self.use(message(input_tokens=40_000, output_tokens=2_000))
        with llm.track_usage() as meter:
            llm.call_llm("one")
            llm.call_llm("two")
        self.assertEqual((meter.calls, meter.input_tokens, meter.output_tokens), (2, 80_000, 4_000))
        # 80k input at $0.10/MTok + 4k output at $0.50/MTok
        self.assertAlmostEqual(meter.cost_usd, 0.008 + 0.002)
        self.assertEqual(meter.cost_text(), "$0.0100")

    def test_a_prompt_over_the_threshold_is_costed_at_the_long_rate(self) -> None:
        self.assertAlmostEqual(llm.estimate_cost("claude-haiku-5-5", 100_000, 1_000), 0.0105)
        self.assertAlmostEqual(llm.estimate_cost("claude-haiku-5-5", 100_001, 1_000), 0.0500005 + 0.0025)

    def test_a_model_with_no_price_on_file_has_an_unknown_cost(self) -> None:
        self.use(message())
        with llm.track_usage() as meter:
            llm.call_llm("one", model="some-other-model")
        self.assertEqual(meter.input_tokens, 1000)
        self.assertIn("unknown", meter.cost_text())

    def test_a_failed_call_still_counts_as_a_call(self) -> None:
        self.use(api_error(401, "bad key"))
        with llm.track_usage() as meter:
            with self.assertRaises(LLMConfigError):
                llm.call_llm("one")
        self.assertEqual((meter.calls, meter.input_tokens), (1, 0))

    def test_calls_made_on_pool_threads_reach_the_meter_through_carry_context(self) -> None:
        self.use(message(input_tokens=10, output_tokens=1))
        with llm.track_usage() as meter:
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda f: f(), [llm.carry_context(lambda: llm.call_llm("x")) for _ in range(8)]))
        self.assertEqual((meter.calls, meter.input_tokens), (8, 80))

    def test_nested_tracking_shares_the_outer_meter_and_separate_runs_do_not_mix(self) -> None:
        self.use(message(input_tokens=10, output_tokens=1))
        with llm.track_usage() as outer:
            with llm.track_usage() as inner:
                llm.call_llm("x")
            self.assertIs(inner, outer)
        totals: list[int] = []

        def run(calls: int) -> None:
            with llm.track_usage() as meter:
                for _ in range(calls):
                    llm.call_llm("x")
                totals.append(meter.calls)

        threads = [threading.Thread(target=run, args=(n,)) for n in (1, 3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(totals), [1, 3])
        self.assertEqual(outer.calls, 1)


class AnalysisLogTests(ClientCase):
    def test_an_analysis_logs_one_line_with_repo_tokens_and_cost(self) -> None:
        import tempfile
        from pathlib import Path

        from app import pipeline

        self.use(message(input_tokens=30_000, output_tokens=1_000))

        def analyze(owner, name, cache_path, reporter):
            llm.call_llm("one")
            llm.call_llm("two")
            return {"nodes": []}

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(pipeline, "CACHE_DIR", Path(tmp)):
            with mock.patch.object(pipeline, "_analyze", analyze):
                with self.assertLogs("repo_explorer.analysis", level="INFO") as logs:
                    pipeline.run_pipeline("https://github.com/octo/demo")
        self.assertEqual(len(logs.output), 1)
        line = logs.output[0]
        for part in ("repo=octo/demo", "input_tokens=60000", "output_tokens=2000", "estimated_cost=$0.0070", "outcome=done"):
            self.assertIn(part, line)


if __name__ == "__main__":
    unittest.main()
