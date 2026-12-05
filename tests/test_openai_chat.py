import json
from typing import Any

import httpx2
import openai
import pytest

from specster.llm.base import ModelRefusal, ToolResult, ToolSpec, Usage
from specster.llm.openai_chat import OpenAIChat

TOOLS = [ToolSpec("grep", "g", {"type": "object", "properties": {}})]
BAD_CALL = {
    "id": "c1",
    "type": "function",
    "function": {"name": "grep", "arguments": "{bad json"},
}


class FakeOpenAI:
    def __init__(self, finish_reason: str = "stop") -> None:
        self.finish_reason = finish_reason
        self.requests: list[dict[str, Any]] = []

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        if body["messages"][-1]["role"] == "tool":
            msg: dict[str, Any] = {"role": "assistant", "content": "done", "tool_calls": None}
        else:
            msg = {"role": "assistant", "content": None, "tool_calls": [BAD_CALL]}
        return httpx2.Response(
            200,
            json={
                "id": "x",
                "object": "chat.completion",
                "created": 0,
                "model": "m",
                "choices": [{"index": 0, "message": msg, "finish_reason": self.finish_reason}],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 5,
                    "total_tokens": 105,
                    "prompt_tokens_details": {"cached_tokens": 60},
                },
            },
        )

    def client(self) -> openai.OpenAI:
        return openai.OpenAI(
            api_key="k",
            base_url="http://fake/v1",
            max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(self.handle)),
        )


def test_malformed_arguments_surface_as_raw_and_cached_tokens_are_split() -> None:
    server = FakeOpenAI()
    chat = OpenAIChat(server.client(), "openai-compatible", "m", 100, "max_tokens")
    s = chat.start("sys", "ctx", "hi", TOOLS)
    turn = s.send()
    assert turn.tool_calls[0].raw_arguments == "{bad json"
    assert turn.tool_calls[0].arguments == {}
    assert (turn.usage.input_tokens, turn.usage.cache_read_tokens) == (40, 60)
    assert turn.usage == Usage(40, 60, 0, 5)
    assert turn.tool_calls[0].id == "c1"
    assert turn.tool_calls[0].name == "grep"
    assert turn.text == ""
    assert s.send([ToolResult("c1", "arguments were not valid JSON", True)]).text == "done"

    first, second = server.requests
    assert first["messages"][0] == {"role": "system", "content": "sys\n\nctx"}
    assert first["messages"][1] == {"role": "user", "content": "hi"}
    assert first["model"] == "m"
    assert first["max_tokens"] == 100
    assert "max_completion_tokens" not in first
    assert first["tools"] == [
        {
            "type": "function",
            "function": {"name": "grep", "description": "g", "parameters": TOOLS[0].parameters},
        }
    ]
    assert second["messages"][2] == {"role": "assistant", "tool_calls": [BAD_CALL]}
    assert second["messages"][3] == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": "ERROR: arguments were not valid JSON",
    }


def test_content_filter_is_a_refusal() -> None:
    chat = OpenAIChat(FakeOpenAI("content_filter").client(), "openai", "m", 100, "max_tokens")
    with pytest.raises(ModelRefusal) as raised:
        chat.start("s", "c", "u", TOOLS).send()
    assert str(raised.value) == "content_filter"


def _call(call_id: str, name: str, arguments: str | None) -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


def _session(
    message: dict[str, Any], usage: dict[str, Any] | None = None
) -> tuple[Any, list[dict[str, Any]]]:
    requests: list[dict[str, Any]] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        body: dict[str, Any] = {
            "id": "x",
            "object": "chat.completion",
            "created": 0,
            "model": "m",
            "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        }
        if usage is not None:
            body["usage"] = usage
        return httpx2.Response(200, json=body)

    client = openai.OpenAI(
        api_key="k",
        base_url="http://fake/v1",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handle)),
    )
    return OpenAIChat(client, "openai", "m", 100, "max_tokens").start(
        "s", "c", "u", TOOLS
    ), requests


def test_tool_calls_keep_their_order_and_a_bad_one_does_not_stop_the_rest() -> None:
    calls = [
        _call("c1", "grep", "{bad json"),
        _call("c2", "lookup", '{"key": "color"}'),
        _call("c3", "grep", "[1, 2]"),
        _call("c4", "grep", None),
    ]
    session, _ = _session({"role": "assistant", "content": None, "tool_calls": calls})
    turn = session.send()
    assert [(c.id, c.name, c.arguments, c.raw_arguments) for c in turn.tool_calls] == [
        ("c1", "grep", {}, "{bad json"),
        ("c2", "lookup", {"key": "color"}, None),
        ("c3", "grep", {}, None),
        ("c4", "grep", {}, None),
    ]


def test_results_and_the_user_text_are_appended_as_messages() -> None:
    session, requests = _session({"role": "assistant", "content": "ok"})
    session.send()
    session.send([ToolResult("c1", "blue"), ToolResult("c2", "bad", True)], user_text="now submit")
    assert requests[1]["messages"][2:] == [
        {"role": "assistant", "content": "ok"},
        {"role": "tool", "tool_call_id": "c1", "content": "blue"},
        {"role": "tool", "tool_call_id": "c2", "content": "ERROR: bad"},
        {"role": "user", "content": "now submit"},
    ]


def test_a_reply_without_usage_counts_nothing() -> None:
    session, _ = _session({"role": "assistant", "content": "ok"})
    turn = session.send()
    assert (turn.text, turn.usage) == ("ok", Usage())


@pytest.mark.parametrize(
    "details", [None, {}, {"cached_tokens": 0}], ids=["absent", "empty", "zero"]
)
def test_uncached_usage_counts_every_prompt_token(details: dict[str, Any] | None) -> None:
    usage: dict[str, Any] = {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105}
    if details is not None:
        usage["prompt_tokens_details"] = details
    session, _ = _session({"role": "assistant", "content": "ok"}, usage)
    assert session.send().usage == Usage(100, 0, 0, 5)


def test_refusal_message_is_a_refusal() -> None:
    def handle(_request: httpx2.Request) -> httpx2.Response:
        msg = {"role": "assistant", "content": None, "refusal": "I can't help with that."}
        return httpx2.Response(
            200,
            json={
                "id": "x",
                "object": "chat.completion",
                "created": 0,
                "model": "m",
                "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
            },
        )

    client = openai.OpenAI(
        api_key="k",
        base_url="http://fake/v1",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handle)),
    )
    session = OpenAIChat(client, "openai", "m", 100, "max_completion_tokens").start(
        "s", "c", "u", TOOLS
    )
    with pytest.raises(ModelRefusal, match="help with that"):
        session.send()
