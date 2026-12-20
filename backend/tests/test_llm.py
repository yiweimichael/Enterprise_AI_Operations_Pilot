from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from app.config import Settings
from app.integrations.llm import AnthropicLLM, FakeLLM, LLMError, Message, get_llm

QUESTION = [Message("user", "What is the hotel limit?")]


def test_fake_llm_default_reply_quotes_the_last_user_message():
    messages = [Message("user", "first"), Message("assistant", "ok"), Message("user", "second")]

    assert FakeLLM().complete("system", messages) == "[fake answer] second"


def test_fake_llm_returns_scripted_replies_in_order_and_records_calls():
    llm = FakeLLM(replies=["one", "two"])

    assert llm.complete("sys-a", QUESTION) == "one"
    assert llm.complete("sys-b", QUESTION) == "two"
    assert [system for system, _ in llm.calls] == ["sys-a", "sys-b"]
    assert llm.calls[0][1] == QUESTION
    with pytest.raises(AssertionError, match="ran out"):
        llm.complete("sys-c", QUESTION)


def test_fake_llm_can_compute_the_reply():
    llm = FakeLLM(respond=lambda system, messages: f"{system}:{len(messages)}")

    assert llm.complete("cite sources", QUESTION) == "cite sources:1"


def test_fake_llm_rejects_both_replies_and_respond():
    with pytest.raises(ValueError):
        FakeLLM(replies=["x"], respond=lambda s, m: "y")


class StubClient:
    def __init__(self, response):
        self.response = response
        self.calls = []
        self.beta = self
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


def stub_response(stop_reason="end_turn", content=None, stop_details=None):
    return SimpleNamespace(
        stop_reason=stop_reason, content=content or [], stop_details=stop_details
    )


def test_anthropic_llm_sends_the_request_and_joins_text_blocks():
    response = stub_response(
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text="The limit is "),
            SimpleNamespace(type="text", text="$250."),
        ]
    )
    client = StubClient(response)

    answer = AnthropicLLM("claude-opus-5-5", client=client).complete("Answer briefly.", QUESTION)

    assert answer == "The limit is $250."
    (call,) = client.calls
    assert call["model"] == "claude-opus-5-5"
    assert call["system"] == "Answer briefly."
    assert call["messages"] == [{"role": "user", "content": "What is the hotel limit?"}]
    assert call["fallbacks"] == "default"


@pytest.mark.parametrize(
    "model, server_fallback",
    [("claude-opus-5-5", True), ("claude-sonnet-5-5", True), ("claude-haiku-5-5", False)],
)
def test_server_side_fallback_is_requested_only_where_the_model_has_one(model, server_fallback):
    client = StubClient(stub_response(content=[SimpleNamespace(type="text", text="ok")]))

    AnthropicLLM(model, client=client).complete("system", QUESTION)

    (call,) = client.calls
    assert call["model"] == model
    # Haiku has none: "default" would do nothing and a list of models is a 400.
    assert ("fallbacks" in call) is server_fallback
    assert ("betas" in call) is server_fallback


def test_get_llm_uses_the_model_asked_for_or_the_configured_one():
    settings = Settings(jwt_secret="x" * 32, anthropic_api_key="key", llm_model="claude-opus-5-5")

    assert get_llm(settings).model == "claude-opus-5-5"
    assert get_llm(settings, "claude-haiku-5-5").model == "claude-haiku-5-5"


def test_anthropic_llm_raises_on_refusal():
    response = stub_response("refusal", stop_details=SimpleNamespace(category="cyber"))
    llm = AnthropicLLM("claude-opus-5-5", client=StubClient(response))

    with pytest.raises(LLMError, match="declined.*cyber"):
        llm.complete("system", QUESTION)


def test_anthropic_llm_raises_on_truncated_output():
    response = stub_response("max_tokens", content=[SimpleNamespace(type="text", text="The li")])
    llm = AnthropicLLM("claude-opus-5-5", client=StubClient(response), max_tokens=10)

    with pytest.raises(LLMError, match="cut off"):
        llm.complete("system", QUESTION)


def test_anthropic_provider_needs_an_api_key():
    settings = Settings(jwt_secret="x" * 32, llm_provider="anthropic", anthropic_api_key=None)

    with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
        get_llm(settings)


def test_fake_provider_needs_no_api_key():
    settings = Settings(jwt_secret="x" * 32, llm_provider="fake")

    assert isinstance(get_llm(settings), FakeLLM)


class Answer(BaseModel):
    answer: str
    score: int


def test_anthropic_llm_structured_sends_the_schema_and_validates_the_reply():
    response = stub_response(
        content=[SimpleNamespace(type="text", text='{"answer": "yes", "score": 3}')]
    )
    client = StubClient(response)

    result = AnthropicLLM("claude-opus-5-5", client=client).complete_structured(
        "system", QUESTION, Answer
    )

    assert result == Answer(answer="yes", score=3)
    output_config = client.calls[0]["output_config"]
    assert output_config["effort"] == "medium"
    assert output_config["format"]["type"] == "json_schema"
    assert output_config["format"]["schema"]["required"] == ["answer", "score"]


def test_anthropic_llm_structured_raises_when_the_reply_does_not_validate():
    response = stub_response(content=[SimpleNamespace(type="text", text='{"answer": "yes"}')])
    llm = AnthropicLLM("claude-opus-5-5", client=StubClient(response))

    with pytest.raises(LLMError, match="did not match Answer"):
        llm.complete_structured("system", QUESTION, Answer)


def test_anthropic_llm_keeps_only_the_text_written_after_a_fallback():
    response = stub_response(
        content=[
            SimpleNamespace(type="text", text='{"answer": "partial'),
            SimpleNamespace(type="fallback"),
            SimpleNamespace(type="text", text='{"answer": "full", "score": 1}'),
        ]
    )
    llm = AnthropicLLM("claude-opus-5-5", client=StubClient(response))

    assert llm.complete_structured("system", QUESTION, Answer).answer == "full"


@pytest.mark.parametrize(
    "reply",
    [Answer(answer="a", score=1), {"answer": "a", "score": 1}, '{"answer": "a", "score": 1}'],
)
def test_fake_llm_structured_accepts_models_dicts_and_json(reply):
    assert FakeLLM(replies=[reply]).complete_structured("s", QUESTION, Answer) == Answer(
        answer="a", score=1
    )


def test_fake_llm_structured_validates_like_a_real_reply():
    with pytest.raises(LLMError, match="did not match Answer"):
        FakeLLM(replies=[{"answer": "a"}]).complete_structured("s", QUESTION, Answer)


def test_fake_llm_structured_needs_a_script():
    with pytest.raises(AssertionError, match="needs replies"):
        FakeLLM().complete_structured("s", QUESTION, Answer)
