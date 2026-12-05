import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from google import genai
from google.genai import errors, types

from specster.llm.base import ModelRefusal, ToolResult, ToolSpec, Usage
from specster.llm.gemini_chat import GeminiChat, _retryable

TOOLS = [
    ToolSpec("lookup", "Look up.", {"type": "object", "properties": {"key": {"type": "string"}}}),
    ToolSpec("grep", "Search.", {"type": "object", "properties": {}}),
]
THOUGHT = {"text": "I should look it up.", "thought": True, "thoughtSignature": "c2lnLTE="}
FIRST_PARTS: list[dict[str, Any]] = [
    THOUGHT,
    {"text": "Visible."},
    {"functionCall": {"name": "lookup", "args": {"key": "color"}}},
    {"functionCall": {"id": "fc-7", "name": "grep", "args": {}}},
]
USAGE = {
    "promptTokenCount": 100,
    "cachedContentTokenCount": 60,
    "candidatesTokenCount": 5,
    "thoughtsTokenCount": 7,
}


class FakeGemini:
    def __init__(self, replies: list[dict[str, Any]]) -> None:
        self.replies = replies
        self.requests: list[dict[str, Any]] = []
        self.paths: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        self.requests.append(json.loads(request.content))
        return httpx.Response(200, json=self.replies[len(self.requests) - 1])

    def client(self) -> genai.Client:
        return genai.Client(
            api_key="k",
            http_options=types.HttpOptions(
                base_url="http://fake/",
                httpx_client=httpx.Client(transport=httpx.MockTransport(self.handle)),
            ),
        )


def _reply(parts: list[dict[str, Any]], finish: str = "STOP") -> dict[str, Any]:
    return {
        "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": finish}],
        "usageMetadata": USAGE,
    }


def test_function_calls_round_trip_keyed_by_name_with_the_model_turn_verbatim() -> None:
    server = FakeGemini([_reply(FIRST_PARTS), _reply([{"text": "done"}])])
    chat = GeminiChat(server.client(), "gemini", "gemini-test", 256, 0)
    session = chat.start("sys", "ctx", "hi", TOOLS)

    first = session.send()
    assert [(c.id, c.name, c.arguments) for c in first.tool_calls] == [
        ("call-1-0", "lookup", {"key": "color"}),
        ("fc-7", "grep", {}),
    ]
    assert first.text == "Visible."
    assert (
        first.usage.input_tokens,
        first.usage.cache_read_tokens,
        first.usage.cache_write_tokens,
        first.usage.output_tokens,
    ) == (40, 60, 0, 12)

    second = session.send(
        [ToolResult("call-1-0", "blue"), ToolResult("fc-7", "no matches", is_error=True)],
        user_text="now submit",
    )
    assert second.text == "done"

    sent = server.requests[1]
    assert sent["contents"][0] == {"role": "user", "parts": [{"text": "hi"}]}
    assert sent["contents"][1] == {"role": "model", "parts": FIRST_PARTS}
    assert sent["contents"][2] == {
        "role": "user",
        "parts": [
            {"functionResponse": {"name": "lookup", "response": {"result": "blue"}}},
            {
                "functionResponse": {
                    "id": "fc-7",
                    "name": "grep",
                    "response": {"error": "no matches"},
                }
            },
            {"text": "now submit"},
        ],
    }


def test_request_carries_the_context_tools_and_token_cap() -> None:
    server = FakeGemini([_reply([{"text": "ok"}])])
    GeminiChat(server.client(), "gemini", "gemini-test", 256, 0).start("s", "c", "u", TOOLS).send()

    assert server.paths == ["/v1/models/gemini-test:generateContent"]
    sent = server.requests[0]
    assert sent["systemInstruction"]["parts"] == [{"text": "s\n\nc"}]
    assert sent["generationConfig"]["maxOutputTokens"] == 256
    (tool,) = sent["tools"]
    # The SDK sends this field in snake_case, which the proto JSON parser also accepts.
    assert [
        (d["name"], d["description"], d["parameters_json_schema"])
        for d in tool["functionDeclarations"]
    ] == [(t.name, t.description, t.parameters) for t in TOOLS]


def test_safety_stop_is_a_refusal() -> None:
    server = FakeGemini([_reply([], finish="SAFETY")])
    session = GeminiChat(server.client(), "gemini", "m", 256, 0).start("s", "c", "u", TOOLS)
    with pytest.raises(ModelRefusal, match="SAFETY"):
        session.send()


def test_transient_errors_are_retried() -> None:
    attempts: list[int] = []

    def handle(_request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(503, json={"error": {"code": 503, "status": "UNAVAILABLE"}})
        return httpx.Response(200, json=_reply([{"text": "ok"}]))

    client = genai.Client(
        api_key="k",
        http_options=types.HttpOptions(
            base_url="http://fake/",
            httpx_client=httpx.Client(transport=httpx.MockTransport(handle)),
        ),
    )
    chat = GeminiChat(client, "gemini", "m", 256, 1, sleep=lambda _: None)
    assert chat.start("s", "c", "u", TOOLS).send().text == "ok"
    assert len(attempts) == 2


def _client(handle: Callable[[httpx.Request], httpx.Response]) -> genai.Client:
    return genai.Client(
        api_key="k",
        http_options=types.HttpOptions(
            base_url="http://fake/",
            httpx_client=httpx.Client(transport=httpx.MockTransport(handle)),
        ),
    )


def _session(reply: dict[str, Any]) -> Any:
    client = _client(lambda _request: httpx.Response(200, json=reply))
    return GeminiChat(client, "gemini", "m", 256, 0).start("s", "c", "u", TOOLS)


def test_function_calls_of_later_turns_are_numbered_by_turn() -> None:
    call = {"functionCall": {"name": "lookup", "args": {}}}
    server = FakeGemini([_reply([call]), _reply([call])])
    session = GeminiChat(server.client(), "gemini", "m", 256, 0).start("s", "c", "u", TOOLS)
    session.send()
    second = session.send([ToolResult("call-1-0", "blue")])
    assert [c.id for c in second.tool_calls] == ["call-2-0"]


def test_a_function_call_without_a_name_is_answered_under_an_empty_name() -> None:
    server = FakeGemini([_reply([{"functionCall": {"args": {}}}]), _reply([{"text": "done"}])])
    session = GeminiChat(server.client(), "gemini", "m", 256, 0).start("s", "c", "u", TOOLS)
    (call,) = session.send().tool_calls
    assert call.name == ""
    session.send([ToolResult(call.id, "blue")])
    (part,) = server.requests[1]["contents"][2]["parts"]
    assert part["functionResponse"]["name"] == ""


def test_automatic_function_calling_stays_off() -> None:
    session = _session(_reply([{"text": "ok"}]))
    config = session._config
    assert config.automatic_function_calling is not None
    assert config.automatic_function_calling.disable is True


def test_visible_text_parts_are_joined_without_a_separator() -> None:
    session = _session(_reply([{"text": "ab"}, THOUGHT, {"text": "cd"}]))
    assert session.send().text == "abcd"


def test_no_candidate_is_a_refusal() -> None:
    session = _session({"candidates": []})
    with pytest.raises(ModelRefusal) as raised:
        session.send()
    assert str(raised.value) == "no candidate"


def test_a_candidate_without_finish_reason_or_content_is_an_empty_turn() -> None:
    turn = _session({"candidates": [{}]}).send()
    assert (turn.text, turn.tool_calls) == ("", ())


def test_a_candidate_content_without_parts_is_an_empty_turn() -> None:
    turn = _session({"candidates": [{"content": {"role": "model"}}]}).send()
    assert (turn.text, turn.tool_calls) == ("", ())


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (None, Usage(0, 0, 0, 0)),
        ({}, Usage(0, 0, 0, 0)),
        ({"promptTokenCount": 10}, Usage(10, 0, 0, 0)),
        ({"promptTokenCount": 10, "cachedContentTokenCount": 4}, Usage(6, 4, 0, 0)),
    ],
    ids=["absent", "empty", "prompt only", "prompt and cached"],
)
def test_missing_usage_fields_count_as_zero(usage: dict[str, int] | None, expected: Usage) -> None:
    reply = _reply([{"text": "ok"}])
    reply.pop("usageMetadata")
    if usage is not None:
        reply["usageMetadata"] = usage
    assert _session(reply).send().usage == expected


def test_thought_tokens_count_as_output() -> None:
    reply = _reply([{"text": "ok"}])
    reply["usageMetadata"] = {"thoughtsTokenCount": 3}
    assert _session(reply).send().usage == Usage(0, 0, 0, 3)
    reply["usageMetadata"] = {"candidatesTokenCount": 2}
    assert _session(reply).send().usage == Usage(0, 0, 0, 2)


@pytest.mark.parametrize("code", [429, 500, 502, 503, 504])
def test_transient_status_codes_are_retryable(code: int) -> None:
    assert _retryable(errors.APIError(code, {"error": {"message": "x"}}))


@pytest.mark.parametrize("code", [400, 401, 430, 501, 505])
def test_other_status_codes_are_not_retryable(code: int) -> None:
    assert not _retryable(errors.APIError(code, {"error": {"message": "x"}}))


def test_errors_that_are_not_api_errors_are_not_retryable() -> None:
    assert not _retryable(ValueError("boom"))


def test_a_persistent_outage_is_retried_max_retries_times_with_backoff() -> None:
    attempts: list[int] = []
    sleeps: list[float] = []

    def handle(_request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(503, json={"error": {"code": 503, "status": "UNAVAILABLE"}})

    chat = GeminiChat(_client(handle), "gemini", "m", 256, 2, sleep=sleeps.append)
    with pytest.raises(errors.APIError):
        chat.start("s", "c", "u", TOOLS).send()
    assert len(attempts) == 3
    assert sleeps == [1.0, 2.0]
