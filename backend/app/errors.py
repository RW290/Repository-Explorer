"""User-facing error types.

Every error surfaced to the UI should say three things: what failed, why,
and what the reader can do about it. Raw exceptions don't — a subprocess
error dumps an argv array and an exit code at someone who just typed a repo
URL. So the layers that talk to the outside world (GitHub, the Claude API, git)
translate their failures into these instead, and `str(e)` is always a
sentence meant to be read by a person.

`http_status` lets the API layer answer with a meaningful code without
re-inspecting the error, and distinguishes the two audiences: 4xx means the
request was the problem (bad repo URL), 503 means the deployment is
misconfigured (missing credentials) and the operator needs to fix it, 429
means a daily limit is used up and the request is fine to repeat tomorrow.

Model failures come in two kinds, and the split decides whether a call is
retried: `LLMTransientError` clears by itself (a rate limit, an overloaded
service, a dropped connection), while `LLMConfigError` and `LLMBillingError`
stay broken until the operator changes something (the key, the model name,
the account's credit).
"""


class PipelineError(Exception):
    http_status = 502


class ConfigurationError(PipelineError):
    http_status = 503


class GitHubAuthError(ConfigurationError):
    pass


class GitHubAccessError(PipelineError):
    http_status = 404


class RepoCloneError(PipelineError):
    http_status = 400


class LLMConfigError(ConfigurationError):
    pass


class LLMTransientError(PipelineError):
    http_status = 503
    # Seconds the provider asked us to wait before the next attempt, when it
    # said (the `retry-after` header on a rate-limited response).
    retry_after: float | None = None

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LLMBillingError(ConfigurationError):
    pass


class PromptTooLargeError(PipelineError):
    pass


class DailyCapError(PipelineError):
    http_status = 429
