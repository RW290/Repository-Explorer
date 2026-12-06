"""Single abstracted LLM interface: prompt in, text out.

The model is Claude Haiku 5.5, called through the Claude API with the
official `anthropic` SDK. Every call is billed per token, so this module also
carries the guards that keep a call's cost predictable: a token budget on
every request, a ceiling on prompt size, and a meter that adds up what an
analysis spent.

Everything else talks to the model through call_llm, so changing provider
means changing its body and nothing in the callers.
"""

import contextvars
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TypeVar

import anthropic

from app.errors import LLMBillingError, LLMConfigError, LLMTransientError, PipelineError, PromptTooLargeError

logger = logging.getLogger("repo_explorer.llm")

# Override with ANTHROPIC_MODEL; see platform.claude.com/docs for the catalog.
DEFAULT_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5")

T = TypeVar("T")

# Responses are streamed, and these timeouts are why. A non-streaming call
# sends nothing for the whole generation, and a connection idle that long can
# be dropped by a load balancer or NAT along the path without either end
# being told. With no read timeout the client then waits forever, and because
# call slots are finite, a few such dead connections stall the whole
# pipeline. A stream keeps bytes moving (the API sends `ping` events between
# content), which makes a dead connection observable: no bytes for
# READ_STALL_SECONDS means it is gone, so give up and retry.
READ_STALL_SECONDS = 120
CALL_DEADLINE_SECONDS = 300
# `max_tokens` is a hard server-side ceiling on thinking and answer together.
# Callers say roughly how long a good answer is; generous is fine, because it
# is a fuse against a runaway generation, not a target.
DEFAULT_MAX_TOKENS = 6000
_TIMEOUT = anthropic.Timeout(CALL_DEADLINE_SECONDS, connect=15, read=READ_STALL_SECONDS, write=30, pool=30)

# How many LLM calls may be in flight at once, process-wide. The published
# rate limits for Haiku 5.5 (thousands of requests and millions of input
# tokens a minute, even on the lowest tier) are far above what one analysis
# sends, so they are not what bounds this. The ramp limit is: a burst of
# requests after a quiet spell can be refused with a 429 while usage is still
# under the rate limit. A handful of parallel calls keeps the burst small.
# It's a global semaphore rather than a per-pipeline pool so two people
# analyzing at once share the same ceiling instead of doubling it.
LLM_CONCURRENCY = max(1, int(os.environ.get("LLM_CONCURRENCY", "4")))
_slots = threading.BoundedSemaphore(LLM_CONCURRENCY)

# Callers name a reasoning effort; these are the levels the API accepts in
# `output_config.effort`. Thinking itself is adaptive and on by default, so
# effort is the control over how much of it happens. A caller that names
# none gets the model's own default. "off" turns thinking off altogether, at
# low effort: for writing that needs no working out, such as a file summary.
_EFFORT_LEVELS = {"low", "medium", "high", "xhigh", "max"}
THINKING_OFF = "off"

# Haiku 5.5 bills a request whose prompt is over 100,000 tokens at five times
# the normal rate, for input and output alike. No request may cross that, so
# a prompt is measured before it is sent: batch callers split with
# split_to_fit, and call_llm refuses anything still over rather than pay.
# The measure is an estimate, deliberately pessimistic (real text runs three
# to four bytes a token), so the estimate errs toward splitting too early.
MAX_PROMPT_TOKENS = 100_000
_BYTES_PER_TOKEN_FLOOR = 2.0

# USD per million tokens: (input, output) at the normal rate, and at the
# long-prompt rate. Only used to estimate what an analysis cost in the log.
_PRICES = {
    "claude-haiku-5-5": {"standard": (0.10, 0.50), "long": (0.50, 2.50)},
}

# Longest pause a provider-requested wait can impose on one retry.
_MAX_RETRY_WAIT_SECONDS = 120


# --- usage metering --------------------------------------------------------


@dataclass
class UsageMeter:
    """Adds up the model calls made on behalf of one piece of work."""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    cost_known: bool = True
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def started(self) -> None:
        with self._lock:
            self.calls += 1

    def add(self, model: str, input_tokens: int, output_tokens: int) -> None:
        cost = estimate_cost(model, input_tokens, output_tokens)
        with self._lock:
            self.input_tokens += input_tokens
            self.output_tokens += output_tokens
            if cost is None:
                self.cost_known = False
            else:
                self.cost_usd += cost

    def cost_text(self) -> str:
        return f"${self.cost_usd:.4f}" if self.cost_known else "unknown (no price on file for this model)"


_meter: contextvars.ContextVar[UsageMeter | None] = contextvars.ContextVar("usage_meter", default=None)


@contextmanager
def track_usage() -> Iterator[UsageMeter]:
    """Meter every call_llm made inside the block. Nested blocks share the
    outer meter, so whoever opened it first sees the whole total."""
    existing = _meter.get()
    if existing is not None:
        yield existing
        return
    meter = UsageMeter()
    token = _meter.set(meter)
    try:
        yield meter
    finally:
        _meter.reset(token)


def carry_context(fn: Callable[..., T]) -> Callable[..., T]:
    """Bind `fn` to the caller's context, for handing to a thread pool. A pool
    thread starts with an empty context, so without this the calls it makes
    would not reach the meter that the submitting thread is inside."""
    context = contextvars.copy_context()
    return lambda *args, **kwargs: context.run(fn, *args, **kwargs)


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float | None:
    prices = _PRICES.get(model)
    if prices is None:
        return None
    input_price, output_price = prices["long" if input_tokens > MAX_PROMPT_TOKENS else "standard"]
    return (input_tokens * input_price + output_tokens * output_price) / 1_000_000


# --- prompt size guard -----------------------------------------------------


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text.encode("utf-8")) / _BYTES_PER_TOKEN_FLOOR)


def fits(prompt: str) -> bool:
    return estimate_tokens(prompt) <= MAX_PROMPT_TOKENS


def split_to_fit(items: Sequence[T], build_prompt: Callable[[list[T]], str]) -> list[list[T]]:
    """Split a batch into the fewest halves whose prompts each stay under the
    prompt ceiling. A single item that is over on its own comes back alone,
    and call_llm refuses it."""
    batch = list(items)
    if len(batch) <= 1 or fits(build_prompt(batch)):
        return [batch] if batch else []
    middle = len(batch) // 2
    return split_to_fit(batch[:middle], build_prompt) + split_to_fit(batch[middle:], build_prompt)


# --- the call --------------------------------------------------------------

_client_instance: anthropic.Anthropic | None = None


def _client() -> anthropic.Anthropic:
    # Held singleton: avoids rebuilding the client (and its connection pool)
    # on every call.
    global _client_instance
    if _client_instance is None:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise LLMConfigError(
                "No ANTHROPIC_API_KEY is configured on this server, so file summaries, PR "
                "rationale and answers can't be generated. Create a key at "
                "platform.claude.com/settings/keys, add it as a secret, and restart. The "
                "fixture demo works without it."
            )
        # Retries are call_with_retry's job, so the SDK's own are off: one
        # layer decides how long to wait, and it honours `retry-after`.
        _client_instance = anthropic.Anthropic(api_key=api_key, timeout=_TIMEOUT, max_retries=0)
    return _client_instance


def call_llm(
    prompt: str,
    model: str = DEFAULT_MODEL,
    temperature: float | None = None,
    think: str | None = None,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> str:
    # `temperature` stays in the signature for callers, but is not sent:
    # Haiku 5.5 rejects any non-default sampling parameter.
    del temperature
    if not fits(prompt):
        raise PromptTooLargeError(
            f"A prompt of roughly {estimate_tokens(prompt):,} tokens was about to be sent to the AI model, "
            f"over the {MAX_PROMPT_TOKENS:,}-token ceiling this tool keeps to. It was not sent. This is a "
            "bug in how the request was batched, not something you did."
        )
    request: dict = {"model": model, "max_tokens": max_tokens, "messages": [{"role": "user", "content": prompt}]}
    if think == THINKING_OFF:
        request["thinking"] = {"type": "disabled"}
        request["output_config"] = {"effort": "low"}
    elif think in _EFFORT_LEVELS:
        request["output_config"] = {"effort": think}
    meter = _meter.get()
    # Resolved before the call is counted: with no key configured nothing is
    # sent, so nothing was spent.
    client = _client()
    with _slots:
        if meter is not None:
            meter.started()
        try:
            message = _stream_to_message(client, request)
        except PipelineError:
            raise
        except Exception as e:
            raise _translate_model_error(e, model) from None

    usage = message.usage
    # `input_tokens` alone leaves out anything read from or written to the
    # prompt cache; the three together are the prompt's real size.
    input_tokens = (usage.input_tokens or 0) + (usage.cache_creation_input_tokens or 0) + (usage.cache_read_input_tokens or 0)
    output_tokens = usage.output_tokens or 0
    if meter is not None:
        meter.add(model, input_tokens, output_tokens)
    if input_tokens > MAX_PROMPT_TOKENS:
        logger.warning("prompt over the long-prompt threshold despite the guard: %d input tokens", input_tokens)
    if message.stop_reason == "max_tokens":
        logger.warning("model stopped at the %d-token budget; the answer may be cut short", max_tokens)

    text = "".join(block.text for block in message.content if block.type == "text")
    if message.stop_reason == "refusal" and not text.strip():
        raise PipelineError("The AI model declined to answer this request.")
    return text


def _stream_to_message(client: anthropic.Anthropic, request: dict) -> anthropic.types.Message:
    started = time.monotonic()
    with client.messages.stream(**request) as stream:
        for _ in stream:
            # The read timeout catches a silent connection; this catches one
            # that keeps trickling. Leaving the block closes the connection,
            # which stops the generation being billed.
            if time.monotonic() - started > CALL_DEADLINE_SECONDS:
                raise LLMTransientError(
                    f"The AI model was still generating after {CALL_DEADLINE_SECONDS // 60} minutes, "
                    "which means something is wrong on its side. Try again shortly."
                )
        return stream.get_final_message()


def _retry_after(e: anthropic.APIStatusError) -> float | None:
    try:
        seconds = float(e.response.headers.get("retry-after", ""))
    except (TypeError, ValueError):
        return None
    return seconds if seconds >= 0 else None


def _translate_model_error(e: Exception, model: str) -> PipelineError:
    """Turn an SDK error into one of two kinds: LLMTransientError, which a
    retry can clear, or a configuration/billing error, which only the
    operator can."""
    # A stalled or dropped connection: nothing is wrong with the request, and
    # the same call usually succeeds on a fresh connection.
    if isinstance(e, (anthropic.APITimeoutError, anthropic.APIConnectionError)):
        return LLMTransientError(
            "The connection to the Claude API went silent or dropped mid-answer and kept doing so "
            "after several automatic retries. This is usually a network hiccup — try again shortly."
        )

    if not isinstance(e, anthropic.APIStatusError):
        text = str(e)
        short = text.splitlines()[0][:200] if text else e.__class__.__name__
        return PipelineError(f"The AI model backend failed unexpectedly: {short}")

    status = e.status_code
    lowered = str(e).lower()

    # Out of money, in any of the forms the API reports it: a 402, a spend
    # cap (a 429 with no `retry-after`, or a 400 for a limit the account set
    # itself), or an exhausted prepaid balance. Retrying cannot help.
    out_of_credit = (
        status == 402
        or isinstance(
            e,
            (
                anthropic.EnforcedSpendLimitReachedError,
                anthropic.ContractSpendLimitReachedError,
                anthropic.LinkedOrganizationSpendLimitReachedError,
            ),
        )
        or (status in (400, 403) and any(marker in lowered for marker in ("credit balance", "spend limit", "usage limit", "billing")))
    )
    if out_of_credit:
        return LLMBillingError(
            "This server's Claude API account has no credit left or has reached its spending limit, "
            "so the AI model is refusing new requests. Waiting will not fix this: the operator needs "
            "to add credit or raise the limit at platform.claude.com/settings/billing. Repositories "
            "that were already analyzed still open."
        )

    if isinstance(e, anthropic.RateLimitError):
        return LLMTransientError(
            "The Claude API is rate limiting this server right now and kept doing so after several "
            "automatic retries. Rate limits refill within a minute or so — try again shortly.",
            retry_after=_retry_after(e),
        )

    if status in (401, 403):
        return LLMConfigError(
            "The Claude API rejected this server's ANTHROPIC_API_KEY. Check that the key is correct, "
            "still active and allowed to use this model at platform.claude.com/settings/keys, then "
            "update the secret and restart."
        )

    if status == 404:
        return LLMConfigError(
            f"The Claude model this server is configured to use ({model}) doesn't exist or isn't "
            "available to this API key. Check the model ID against platform.claude.com/docs and "
            "update or remove the ANTHROPIC_MODEL setting."
        )

    if status == 413 or (status == 400 and "prompt is too long" in lowered):
        return PromptTooLargeError(
            "The Claude API refused a request as too large. This is a bug in how the request was "
            "batched, not something you did."
        )

    # 529 is the API saying it is overloaded; any other 5xx is a fault on its
    # side. Both pass.
    if status >= 500 or status in (408, 409):
        return LLMTransientError(
            "The Claude API is temporarily overloaded or having trouble, and kept failing after "
            "several automatic retries. Try again shortly.",
            retry_after=_retry_after(e),
        )

    text = str(e)
    short = text.splitlines()[0][:200] if text else "no details given"
    return PipelineError(f"The AI model backend failed unexpectedly: {short}")


def call_with_retry(fn: Callable[[], T], max_retries: int = 5) -> T:
    for attempt in range(max_retries):
        try:
            return fn()
        except LLMTransientError as e:
            if attempt == max_retries - 1:
                raise
            # The provider's `retry-after` is a floor: retrying sooner is
            # refused again. Without one, back off exponentially.
            time.sleep(min(max(2**attempt, e.retry_after or 0), _MAX_RETRY_WAIT_SECONDS))
    raise RuntimeError("unreachable")
