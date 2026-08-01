"""LLM access, behind a protocol.

Everything that calls a model goes through `LLMClient`. That is what lets the tests
inject scripted responses and keep aggregation, gating, and sizing fully deterministic
without touching the network.
"""

from __future__ import annotations

from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

from belief_agent.config import settings

T = TypeVar("T", bound=BaseModel)


class LLMError(RuntimeError):
    """A model call failed. Callers degrade rather than abort the whole cycle."""


class LLMClient(Protocol):
    """Structured-output model access."""

    def parse(
        self,
        *,
        model: str,
        prompt: str,
        schema: type[T],
        effort: str = "medium",
        max_tokens: int = 4096,
    ) -> T:
        """Return a validated instance of `schema`, or raise LLMError."""
        ...


class AnthropicClient:
    """Real client. Uses structured outputs so responses arrive validated."""

    def __init__(self, api_key: str | None = None) -> None:
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise LLMError("the `anthropic` package is required for live runs") from exc

        key = api_key or settings.anthropic_api_key
        if not key:
            raise LLMError(
                "ANTHROPIC_API_KEY is not set. Copy .env.example to .env and add it, "
                "or use --dry-run."
            )
        self._client = anthropic.Anthropic(api_key=key)
        self.last_usage: dict[str, int] = {}

    def parse(
        self,
        *,
        model: str,
        prompt: str,
        schema: type[T],
        effort: str = "medium",
        max_tokens: int = 4096,
    ) -> T:
        try:
            response = self._client.messages.parse(
                model=model,
                max_tokens=max_tokens,
                # Effort controls thinking depth and total token spend. Adaptive
                # thinking is on by default on Opus 5; budget_tokens and the sampling
                # parameters are removed on that model and would 400.
                output_config={"effort": effort},
                messages=[{"role": "user", "content": prompt}],
                output_format=schema,
            )
        except Exception as exc:
            raise LLMError(f"{type(exc).__name__}: {exc}") from exc

        # A safety refusal returns HTTP 200 with no usable content. Check before
        # reading the parsed output, or this surfaces as a confusing None.
        if getattr(response, "stop_reason", None) == "refusal":
            raise LLMError("model declined the request (stop_reason=refusal)")

        usage = getattr(response, "usage", None)
        self.last_usage = {
            "input_tokens": getattr(usage, "input_tokens", 0) or 0,
            "output_tokens": getattr(usage, "output_tokens", 0) or 0,
        }

        parsed = getattr(response, "parsed_output", None)
        if parsed is None:
            raise LLMError("model returned no parseable structured output")
        return parsed


class ScriptedClient:
    """Test double. Returns queued responses; raises when the queue runs dry.

    Also records every prompt it was given, which is how the "framings never see the
    market price" invariant is asserted.
    """

    def __init__(self, responses: list[Any] | None = None) -> None:
        self.responses = list(responses or [])
        self.prompts: list[str] = []
        self.calls: list[dict[str, Any]] = []
        self.last_usage = {"input_tokens": 0, "output_tokens": 0}

    def parse(
        self,
        *,
        model: str,
        prompt: str,
        schema: type[T],
        effort: str = "medium",
        max_tokens: int = 4096,
    ) -> T:
        self.prompts.append(prompt)
        self.calls.append({"model": model, "effort": effort, "schema": schema.__name__})
        if not self.responses:
            raise LLMError("ScriptedClient ran out of queued responses")

        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt
