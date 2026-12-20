"""LLM client interface, so tests and evals can swap in a fake model."""

import functools
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ValidationError

from app.config import Settings


@dataclass(frozen=True)
class Message:
    role: Literal["user", "assistant"]
    content: str


class LLMError(RuntimeError):
    """The model returned no usable answer (a refusal, cut-off output, or the wrong shape)."""


class LLM(Protocol):
    # Recorded with answers, so a model change shows which results to re-check.
    model: str

    def complete(self, system: str, messages: Sequence[Message]) -> str:
        """The model's text reply to `messages`, following the `system` instructions."""
        ...

    def complete_structured[T: BaseModel](
        self, system: str, messages: Sequence[Message], output_type: type[T]
    ) -> T:
        """The model's reply as an `output_type`; raises LLMError if it does not validate."""
        ...


class AnthropicLLM:
    """Claude through the Anthropic Messages API."""

    # Server-side fallback: if the model declines on a safety classifier, the API reruns
    # the request on a suitable model within the same call instead of failing it.
    _FALLBACK_BETA = "server-side-fallback-2026-07-01"

    def __init__(
        self,
        model: str,
        api_key: str | None = None,
        client: Any = None,
        max_tokens: int = 16000,
        effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium",
    ) -> None:
        if client is None:
            from anthropic import Anthropic

            # The SDK retries rate limits, overload and server errors with backoff.
            client = Anthropic(api_key=api_key, max_retries=5)
        self.model = model
        self._client = client
        self._max_tokens = max_tokens
        self._effort = effort
        # Claude Haiku 5.5 has no server-side fallback: a declined request stays
        # declined, and a list of fallback models is a 400. Opus and Sonnet have one.
        self._server_fallback = not model.startswith("claude-haiku-")

    def complete(self, system: str, messages: Sequence[Message]) -> str:
        return self._create(system, messages, {"effort": self._effort})

    def complete_structured[T: BaseModel](
        self, system: str, messages: Sequence[Message], output_type: type[T]
    ) -> T:
        # The API constrains the reply to this schema, so it is always parseable JSON.
        output_format = {"type": "json_schema", "schema": _api_schema(output_type)}
        text = self._create(system, messages, {"effort": self._effort, "format": output_format})
        try:
            # The API schema cannot express every Pydantic constraint, so validate here too.
            return output_type.model_validate_json(text)
        except ValidationError as error:
            raise LLMError(f"The reply did not match {output_type.__name__}: {error}") from error

    def _create(
        self, system: str, messages: Sequence[Message], output_config: dict[str, Any]
    ) -> str:
        from anthropic import APIError

        fallback = (
            {"betas": [self._FALLBACK_BETA], "fallbacks": "default"}
            if self._server_fallback
            else {}
        )
        try:
            response = self._client.beta.messages.create(
                model=self.model,
                max_tokens=self._max_tokens,
                system=system,
                messages=[{"role": m.role, "content": m.content} for m in messages],
                # Thinking is adaptive by default; effort sets how much it spends on thinking.
                output_config=output_config,
                **fallback,
            )
        except APIError as error:
            # Raised once the SDK's own retries are used up.
            raise LLMError(f"The Anthropic API request failed: {error}") from error
        if response.stop_reason == "refusal":
            category = getattr(response.stop_details, "category", None)
            raise LLMError(f"The model declined to answer (category: {category}).")
        if response.stop_reason == "max_tokens":
            # A truncated answer can silently lose claims or citations, so never return one.
            raise LLMError(f"The answer was cut off at max_tokens={self._max_tokens}.")
        # After a fallback, only the text the fallback model wrote is the answer.
        blocks = list(response.content)
        switches = [i for i, block in enumerate(blocks) if block.type == "fallback"]
        if switches:
            blocks = blocks[switches[-1] + 1 :]
        return "".join(block.text for block in blocks if block.type == "text")


@functools.cache
def _api_schema(output_type: type[BaseModel]) -> dict[str, Any]:
    """`output_type`'s JSON schema in the subset the structured-output API accepts."""
    from anthropic import transform_schema

    return transform_schema(output_type)


class FakeLLM:
    """A scripted model for tests and offline demos: no network, no API key.

    By default, `complete` replies with a fixed string that quotes the last user
    message. Pass `replies` to return those in order, or `respond` to compute the
    reply from (system, messages). For `complete_structured`, a reply may be a
    model instance, a dict, or a JSON string; it is validated like a real reply.
    Every request is kept in `calls` for assertions.
    """

    model = "fake-llm-v1"

    def __init__(
        self,
        replies: Sequence[Any] | None = None,
        respond: Callable[[str, Sequence[Message]], Any] | None = None,
    ) -> None:
        if replies is not None and respond is not None:
            raise ValueError("Pass either replies or respond, not both.")
        self._replies = list(replies) if replies is not None else None
        self._respond = respond
        self.calls: list[tuple[str, list[Message]]] = []

    def complete(self, system: str, messages: Sequence[Message]) -> str:
        reply = self._next_reply(system, messages)
        if reply is None:
            last_user = next((m.content for m in reversed(messages) if m.role == "user"), "")
            return f"[fake answer] {last_user}"
        return reply

    def complete_structured[T: BaseModel](
        self, system: str, messages: Sequence[Message], output_type: type[T]
    ) -> T:
        reply = self._next_reply(system, messages)
        if reply is None:
            raise AssertionError("FakeLLM needs replies or respond for structured output.")
        try:
            if isinstance(reply, str):
                return output_type.model_validate_json(reply)
            if isinstance(reply, BaseModel):
                reply = reply.model_dump()
            return output_type.model_validate(reply)
        except ValidationError as error:
            raise LLMError(f"The reply did not match {output_type.__name__}: {error}") from error

    def _next_reply(self, system: str, messages: Sequence[Message]) -> Any:
        self.calls.append((system, list(messages)))
        if self._respond is not None:
            return self._respond(system, messages)
        if self._replies is not None:
            if not self._replies:
                raise AssertionError("FakeLLM ran out of scripted replies.")
            return self._replies.pop(0)
        return None


def get_llm(settings: Settings, model: str | None = None) -> LLM:
    """The configured provider's client for `model`, by default `settings.llm_model`."""
    if settings.llm_provider == "fake":
        return FakeLLM()
    if settings.anthropic_api_key is None:
        raise ValueError(
            "ANTHROPIC_API_KEY is not set. Add an Anthropic API key to .env, "
            "or set LLM_PROVIDER=fake to use scripted test replies."
        )
    return AnthropicLLM(model or settings.llm_model, settings.anthropic_api_key.get_secret_value())
