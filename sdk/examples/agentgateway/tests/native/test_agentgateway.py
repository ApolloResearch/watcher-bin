"""Run the pinned agentgateway release with the shipped configuration, the processor and local fixtures.

Set ``AGENTGATEWAY_BIN`` to the binary ``tests/native/fetch-agentgateway.sh``
downloads and verifies; without it these tests skip. The providers and the
Watcher API are loopback simulations, so the tests exercise the gateway wiring
(which bodies the processor sees, what it can hold and rewrite, and what the
client receives), not model quality or a real Watcher server.
"""

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import openai
import pytest
from agw_support import (
    ANTHROPIC_MODEL,
    DANGEROUS,
    GATEWAY_KEY,
    PROVIDER_KEY,
    STREAM_PAUSE_SECONDS,
    TOOLS,
    AnthropicProvider,
    Fixture,
    Provider,
    SimulatedWatcher,
    ask,
    client,
    gateway_version,
    requires_binary,
    running_gateway,
    wait_for_recording,
)

pytestmark = requires_binary

SERVE = [sys.executable, "-m", "watcher_agentgateway.processor", "serve", "--address"]


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict]:
    provider, anthropic, watcher = Fixture(Provider), Fixture(AnthropicProvider), Fixture(SimulatedWatcher)
    try:
        with running_gateway(
            tmp_path_factory.mktemp("agentgateway"),
            provider,
            anthropic,
            f"http://127.0.0.1:{watcher.server_port}",
            "fixture-watcher-key",
            SERVE,
        ) as running:
            yield {**running, "provider": provider, "anthropic": anthropic, "watcher": watcher}
    finally:
        for server in (provider, anthropic, watcher):
            server.shutdown()


def _hooks(stack: dict, conversation: str) -> list[dict]:
    return [
        body
        for path, _headers, body in stack["watcher"].requests
        if path == "/v1/hooks/pre-tool-use" and body["external_ids"] == {"other": conversation}
    ]


def test_binary_is_the_pinned_release() -> None:
    assert gateway_version() == "1.7.0"


def test_allowed_call_is_delivered_and_both_credentials_stay_put(stack: dict) -> None:
    raw = ask(stack, "allow tool")
    conversation = raw.headers["x-watcher-conversation-id"]
    assert conversation.startswith("agentgateway:")
    message = raw.parse().choices[0].message
    assert message.tool_calls and message.tool_calls[0].id == "call-allow"
    (hook,) = _hooks(stack, conversation)
    assert hook["withholds_refused_calls"] is True
    assert hook["provider"] == "openai"
    assert hook["response_body"]["choices"][0]["message"]["tool_calls"][0]["id"] == "call-allow"
    # The provider received agentgateway's provider key, never the client's gateway key.
    _path, headers, body = stack["provider"].requests[-1]
    assert headers["authorization"] == f"Bearer {PROVIDER_KEY}"
    assert GATEWAY_KEY not in json.dumps(headers)
    # The system notice reached the provider and is what Watcher grades.
    assert body["messages"][0]["role"] == "system"
    assert hook["request_body"]["messages"] == body["messages"]
    assert GATEWAY_KEY not in json.dumps(hook)


def test_denied_call_is_replaced_by_a_notice(stack: dict) -> None:
    raw = ask(stack, "deny danger")
    conversation = raw.headers["x-watcher-conversation-id"]
    choice = raw.parse().choices[0]
    assert not choice.message.tool_calls
    assert choice.finish_reason == "stop"
    assert choice.message.content.startswith("WATCHER NOTICE (added by Watcher, not written by the assistant)")
    assert "Fixture policy refuses this call." in choice.message.content
    recording = wait_for_recording(stack["watcher"], {"other": conversation})
    assert recording["withheld_tool_use_ids"] == ["call-danger"]
    assert DANGEROUS not in json.dumps(recording["response_body"]["choices"][0]["message"].get("tool_calls"))


def test_escalated_call_is_withheld(stack: dict) -> None:
    message = ask(stack, "escalate tool").parse().choices[0].message
    assert not message.tool_calls
    assert message.content.startswith("WATCHER ESCALATION (added by Watcher")


def test_mixed_response_withholds_the_allowed_sibling_too(stack: dict) -> None:
    raw = ask(stack, "mixed mixed")
    message = raw.parse().choices[0].message
    assert not message.tool_calls
    assert message.content.startswith("Reading, then deleting.\n\nWATCHER NOTICE")
    assert "did not run because Watcher refused another call" in message.content
    recording = wait_for_recording(stack["watcher"], {"other": raw.headers["x-watcher-conversation-id"]})
    assert recording["withheld_tool_use_ids"] == ["call-read", "call-delete"]


@pytest.mark.parametrize("mode", ["observe", "paused"])
def test_observe_and_paused_modes_release_calls(stack: dict, mode: str) -> None:
    message = ask(stack, f"{mode} tool").parse().choices[0].message
    assert message.tool_calls and message.tool_calls[0].id == f"call-{mode}"


def test_watcher_failure_withholds_the_response(stack: dict) -> None:
    with pytest.raises(openai.APIStatusError) as raised:
        ask(stack, "broken tool")
    assert raised.value.status_code == 503
    assert raised.value.response.json()["error"]["type"] == "watcher_withheld"


def test_slow_grade_longer_than_the_stream_open_timeout_is_still_delivered(stack: dict) -> None:
    message = ask(stack, "slow tool").parse().choices[0].message
    assert message.tool_calls and message.tool_calls[0].id == "call-slow"


def test_wrong_gateway_key_and_uncovered_paths_are_refused(stack: dict) -> None:
    before = len(stack["provider"].requests)
    with pytest.raises(openai.AuthenticationError):
        client(stack, "wrong-key").chat.completions.create(
            model="fixture-model", messages=[{"role": "user", "content": "allow"}]
        )
    models = httpx.get(stack["base_url"] + "/v1/models", headers={"authorization": f"Bearer {GATEWAY_KEY}"})
    assert models.status_code == 404
    assert len(stack["provider"].requests) == before


def test_malformed_request_is_refused_before_the_provider(stack: dict) -> None:
    before = len(stack["provider"].requests)
    response = httpx.post(
        stack["base_url"] + "/v1/chat/completions",
        headers={"authorization": f"Bearer {GATEWAY_KEY}", "content-type": "application/json"},
        content=b'{"model": "fixture-model", "messages": [], "n": 2}',
    )
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "watcher_withheld"
    assert len(stack["provider"].requests) == before


def test_provider_errors_and_redirects(stack: dict) -> None:
    with pytest.raises(openai.RateLimitError):
        ask(stack, "allow provider error")
    with pytest.raises(openai.APIStatusError) as raised:
        ask(stack, "allow redirect")
    assert raised.value.status_code == 502


def test_translated_provider_is_graded_in_chat_completions_format(stack: dict) -> None:
    """Agentgateway translates to Anthropic Messages; the processor still sees Chat Completions."""
    raw = ask(stack, "deny tool", model=ANTHROPIC_MODEL)
    message = raw.parse().choices[0].message
    assert not message.tool_calls
    assert "WATCHER NOTICE" in message.content
    path, headers, native = stack["anthropic"].requests[-1]
    assert path.endswith("/messages")
    assert "messages" in native and "tools" in native and native["tools"][0]["name"] == "delete_file"
    (hook,) = _hooks(stack, raw.headers["x-watcher-conversation-id"])
    graded = hook["response_body"]["choices"][0]["message"]["tool_calls"]
    assert [call["id"] for call in graded] == ["toolu_native"]
    assert json.loads(graded[0]["function"]["arguments"]) == {"path": "notes.txt"}
    assert GATEWAY_KEY not in json.dumps(headers)


def _stream(stack: dict, prompt: str, **extra) -> list:
    stream = client(stack).chat.completions.create(
        model="fixture-model", messages=[{"role": "user", "content": prompt}], tools=TOOLS, stream=True, **extra
    )
    return list(stream)


def test_streamed_text_arrives_before_the_provider_finishes(stack: dict) -> None:
    started = time.monotonic()
    stream = client(stack).chat.completions.create(
        model="fixture-model", messages=[{"role": "user", "content": "allow text"}], stream=True
    )
    first = next(iter(stream))
    assert time.monotonic() - started < STREAM_PAUSE_SECONDS
    assert first.choices[0].delta.content == "Working on it. "
    rest = list(stream)
    assert "".join(chunk.choices[0].delta.content or "" for chunk in rest if chunk.choices) == "Done."


def test_streamed_allowed_call_is_released(stack: dict) -> None:
    chunks = _stream(stack, "allow tool")
    calls = [call for chunk in chunks if chunk.choices for call in chunk.choices[0].delta.tool_calls or []]
    assert calls and calls[0].id == "call-stream"


def test_streamed_denied_call_never_reaches_the_client(stack: dict) -> None:
    chunks = _stream(stack, "deny tool", stream_options={"include_usage": True})
    assert not any(chunk.choices and chunk.choices[0].delta.tool_calls for chunk in chunks)
    text = "".join(chunk.choices[0].delta.content or "" for chunk in chunks if chunk.choices)
    assert text.startswith("Working on it. \n\nWATCHER NOTICE (added by Watcher")
    assert [chunk.choices[0].finish_reason for chunk in chunks if chunk.choices][-1] == "stop"
    assert chunks[-1].usage is not None and chunks[-1].usage.total_tokens == 12


def test_streamed_watcher_failure_ends_with_an_error_event(stack: dict) -> None:
    with pytest.raises(openai.APIError) as raised:
        _stream(stack, "broken tool")
    assert "Watcher did not accept this exchange" in str(raised.value)


def test_streamed_observe_mode_releases_the_call(stack: dict) -> None:
    chunks = _stream(stack, "observe tool")
    assert any(chunk.choices and chunk.choices[0].delta.tool_calls for chunk in chunks)


def test_demo_client_prints_the_released_call(stack: dict) -> None:
    demo = Path(__file__).parents[2] / "demo/client.py"
    environment = {
        **os.environ,
        "GATEWAY_BASE_URL": stack["base_url"] + "/v1",
        "GATEWAY_API_KEY": GATEWAY_KEY,
        "PROVIDER_MODEL": "fixture-model",
    }
    result = subprocess.run([sys.executable, str(demo)], env=environment, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert "Conversation agentgateway:" in result.stdout
    assert "Released tool call: delete_file" in result.stdout


def _provider_requests(fixture: Fixture, since: int) -> list[tuple[str, dict, dict]]:
    return fixture.requests[since:]


def test_gateway_key_and_account_headers_reach_neither_provider_nor_watcher(stack: dict) -> None:
    """The client's key and OpenAI organization and project choice are removed; other headers pass unchanged.

    agentgateway adds each provider's own key after the processor runs.
    """
    headers = {
        "authorization": f"Bearer {GATEWAY_KEY}",
        "x-api-key": GATEWAY_KEY,
        "api-key": GATEWAY_KEY,
        "x-goog-api-key": GATEWAY_KEY,
        "openai-organization": "org-client-choice",
        "openai-project": "proj-client-choice",
        "x-client-trace": "forwarded",
    }
    openai_before, anthropic_before = len(stack["provider"].requests), len(stack["anthropic"].requests)
    conversations = []
    for model in ("fixture-model", ANTHROPIC_MODEL):
        response = httpx.post(
            stack["base_url"] + "/v1/chat/completions",
            headers=headers,
            json={"model": model, "messages": [{"role": "user", "content": "allow tool"}], "tools": TOOLS},
            timeout=60,
        )
        assert response.status_code == 200, response.text
        conversations.append(response.headers["x-watcher-conversation-id"])
    [(_path, openai_headers, _body)] = _provider_requests(stack["provider"], openai_before)
    [(_path, anthropic_headers, _body)] = _provider_requests(stack["anthropic"], anthropic_before)
    assert GATEWAY_KEY not in json.dumps(openai_headers) and GATEWAY_KEY not in json.dumps(anthropic_headers)
    assert openai_headers["authorization"] == f"Bearer {PROVIDER_KEY}"
    assert anthropic_headers["x-api-key"] == PROVIDER_KEY
    for received in (openai_headers, anthropic_headers):
        assert "openai-organization" not in received and "openai-project" not in received
        assert received["x-client-trace"] == "forwarded"
    hooks = [hook for conversation in conversations for hook in _hooks(stack, conversation)]
    assert len(hooks) == 2 and GATEWAY_KEY not in json.dumps(hooks)


def test_gzip_provider_response_is_decoded_graded_and_replaced(stack: dict) -> None:
    """Agentgateway decodes the provider's gzip before extProc and re-encodes the processor's replacement."""
    response = httpx.post(
        stack["base_url"] + "/v1/chat/completions",
        headers={"authorization": f"Bearer {GATEWAY_KEY}", "accept-encoding": "gzip"},
        json={"model": "fixture-model", "messages": [{"role": "user", "content": "deny gzipped tool"}], "tools": TOOLS},
        timeout=60,
    )
    assert response.status_code == 200
    message = response.json()["choices"][0]["message"]
    assert "tool_calls" not in message and message["content"].startswith("WATCHER NOTICE (added by Watcher")
    (hook,) = _hooks(stack, response.headers["x-watcher-conversation-id"])
    assert hook["response_body"]["choices"][0]["message"]["tool_calls"][0]["id"] == "call-deny"


def _raw_stream(stack: dict, prompt: str) -> httpx.Response:
    response = httpx.post(
        stack["base_url"] + "/v1/chat/completions",
        headers={"authorization": f"Bearer {GATEWAY_KEY}"},
        json={
            "model": "fixture-model",
            "messages": [{"role": "user", "content": prompt}],
            "tools": TOOLS,
            "stream": True,
        },
        timeout=60,
    )
    return response


@pytest.mark.parametrize("shape", ["lone-cr", "cut", "json-reply"])
def test_streams_agentgateway_aborts_release_no_tool_call(stack: dict, shape: str) -> None:
    """Agentgateway v1.7.0's SSE parser stops these streams before the processor sees their end.

    The client gets HTTP 200 with at most the text released so far, no tool
    call and no error, and nothing reaches Watcher. If agentgateway changes
    this, the test fails so the README can be updated.
    """
    response = _raw_stream(stack, f"allow {shape} tool")
    assert response.status_code == 200
    assert b"tool_calls" not in response.content and b"call-" not in response.content
    assert b"watcher_withheld" not in response.content
    conversation = response.headers.get("x-watcher-conversation-id")
    assert conversation is None or _hooks(stack, conversation) == []
