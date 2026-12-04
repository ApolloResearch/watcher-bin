"""Gateway deadlines and outage recovery through the installed LiteLLM proxy."""

import asyncio
import os
import time
from collections.abc import Callable, Iterator
from typing import Literal
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from harness import litellm_proxy, serve_in_thread
from incremental_servers import API
from pydantic import BaseModel, Field
from servers import ProviderState, provider_app
from test_recovery_proxy import request_reply
from watcher_litellm.callback import WatcherCallback

from watcher_sdk.client import _HOOK_REQUEST_TIMEOUT_SECONDS

_USE_DEFAULT_TIMEOUT = os.environ.get("WATCHER_LITELLM_TEST_DEFAULT_TIMEOUT") == "1"
_OLD_DEADLINE = 300.0 if _USE_DEFAULT_TIMEOUT else 2.0
_DELAY = 310.0 if _USE_DEFAULT_TIMEOUT else 2.1
_APIS: list[API] = ["messages", "chat_completions", "responses"]


class _ContentBlock(BaseModel):
    type: str
    text: str = ""


class _Message(BaseModel):
    role: str | None = None
    content: str | list[_ContentBlock] | None = None


class _History(BaseModel):
    messages: list[_Message] = Field(default_factory=list)
    input: str | list[_Message] | None = None


class _Block(BaseModel):
    type: str
    id: str | None = None
    call_id: str | None = None


class _FunctionCall(BaseModel):
    id: str


class _Assistant(BaseModel):
    tool_calls: list[_FunctionCall] | None = None


class _Choice(BaseModel):
    message: _Assistant | None = None


class _ProviderReply(BaseModel):
    content: list[_Block] = Field(default_factory=list)
    output: list[_Block] = Field(default_factory=list)
    choices: list[_Choice] = Field(default_factory=list)

    def call_ids(self) -> list[str]:
        return [
            *[block.id for block in self.content if block.type == "tool_use" and block.id is not None],
            *[block.call_id for block in self.output if block.type == "function_call" and block.call_id is not None],
            *[
                call.id
                for choice in self.choices
                if choice.message is not None
                for call in choice.message.tool_calls or []
            ],
        ]


class _Conversation(BaseModel):
    id: str


class _Exchange(BaseModel):
    conversation: _Conversation
    request_body: _History
    response_body: _ProviderReply


class _Watcher(BaseModel):
    case_id: str = Field(default_factory=lambda: str(uuid4()))
    delay_seconds: float = 0
    decision: Literal["allow", "deny", "escalate"] = "allow"
    unavailable: bool = False
    requests: list[_Exchange] = Field(default_factory=list)
    completed: list[_Exchange] = Field(default_factory=list)


class _Peers(BaseModel):
    cases: dict[str, _Watcher] = Field(default_factory=dict)


def _watcher_app(peers: _Peers) -> FastAPI:
    app = FastAPI()

    @app.post("/v1/hooks/pre-tool-use")
    async def grade(request: Request) -> JSONResponse:
        exchange = _Exchange.model_validate(await request.json())
        state = peers.cases[exchange.conversation.id.removeprefix("litellm:")]
        state.requests.append(exchange)
        if state.unavailable:
            return JSONResponse({"detail": "fixture unavailable"}, status_code=503)
        ids = exchange.response_body.call_ids()
        if ids:
            await asyncio.sleep(state.delay_seconds)
        state.completed.append(exchange)
        return JSONResponse(
            [
                {
                    "decision": state.decision,
                    "judged_decision": state.decision,
                    "decision_source": "grading_error",
                    "enforcement_mode": "enforce",
                    "tool_use_id": call_id,
                    "verdict": {"explanation": "Fixture gateway grading timed out."},
                    "grading_error": {"code": "timeout", "stage": "gateway", "message": "Fixture timeout"},
                    "latency_ms": state.delay_seconds * 1000,
                }
                for call_id in ids
            ]
        )

    return app


@pytest.fixture(scope="module")
def peers() -> _Peers:
    return _Peers()


@pytest.fixture
def watcher(peers: _Peers) -> _Watcher:
    state = _Watcher()
    peers.cases[state.case_id] = state
    return state


@pytest.fixture(scope="module")
def provider() -> ProviderState:
    return ProviderState()


@pytest.fixture(autouse=True)
def _reset_provider(provider: ProviderState) -> None:
    vars(provider).update(vars(ProviderState()))


@pytest.fixture(scope="module")
def fault_proxy(peers: _Peers, provider: ProviderState, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    provider_url = serve_in_thread(provider_app(provider))
    watcher_url = serve_in_thread(_watcher_app(peers))
    workdir = tmp_path_factory.mktemp("gateway-deadlines")
    (workdir / "deadline_callback.py").write_text(
        "from watcher_litellm.callback import WatcherCallback\n"
        + (
            "callback = WatcherCallback()\n"
            if _USE_DEFAULT_TIMEOUT
            else "callback = WatcherCallback(timeout_seconds=WatcherCallback().timeout_seconds / 150, ping_seconds=0.1)\n"
        )
    )
    models = [
        {
            "model_name": "gpt-test",
            "litellm_params": {"model": "openai/gpt-test", "api_base": f"{provider_url}/v1", "api_key": "k"},
        },
        {
            "model_name": "claude-test",
            "litellm_params": {"model": "anthropic/claude-test", "api_base": provider_url, "api_key": "k"},
        },
    ]
    env = {"WATCHER_API_URL": watcher_url, "WATCHER_API_KEY": "fixture", "PYTHONPATH": str(workdir)}
    with litellm_proxy(models, env, workdir, callback="deadline_callback.callback") as url:
        yield url


def test_callback_uses_the_sdk_hook_budget() -> None:
    assert WatcherCallback().timeout_seconds == _HOOK_REQUEST_TIMEOUT_SECONDS
    assert WatcherCallback(timeout_seconds=1.25).timeout_seconds == 1.25


@pytest.mark.parametrize("api", _APIS)
@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
@pytest.mark.parametrize("decision", ["allow", "deny", "escalate"])
def test_delayed_grading_failure_applies_the_policy(
    fault_proxy: str,
    provider: ProviderState,
    watcher: _Watcher,
    api: API,
    stream: bool,
    decision: Literal["allow", "deny", "escalate"],
    record_property: Callable[[str, object], None],
) -> None:
    provider.tools = ["read_file"]
    watcher.decision = decision
    watcher.delay_seconds = _DELAY
    started = time.monotonic()
    reply = request_reply(fault_proxy, api, stream, watcher.case_id)
    elapsed = time.monotonic() - started

    assert elapsed > _OLD_DEADLINE
    if decision == "allow":
        assert reply.call_ids == ["toolu_0" if api == "messages" else "call_0"]
    else:
        assert reply.call_ids == []
        assert "Fixture gateway grading timed out." in reply.text
    assert any(exchange.response_body.call_ids() for exchange in watcher.completed)
    record_property("decision_seconds", elapsed)


@pytest.mark.parametrize("api", _APIS)
@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
def test_delayed_denial_with_a_new_alternative_ends_without_another_evaluation(
    fault_proxy: str, provider: ProviderState, watcher: _Watcher, api: API, stream: bool
) -> None:
    """The alternative would be a new operation, so evaluating it would outlast the remaining budget."""
    provider.tools = ["read_file"]
    provider.fresh_arguments = True
    watcher.decision = "deny"
    watcher.delay_seconds = _DELAY

    reply = request_reply(fault_proxy, api, stream, watcher.case_id)

    assert reply.call_ids == []
    assert "Fixture gateway grading timed out." in reply.text
    assert "Watcher could not evaluate a proposed tool call in time" in reply.text
    assert len([exchange for exchange in watcher.requests if exchange.response_body.call_ids()]) == 1
    assert len(provider.requests) == 2


@pytest.mark.parametrize("api", _APIS)
@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
def test_same_session_recovers_with_an_unanswered_outage_turn(
    fault_proxy: str, provider: ProviderState, watcher: _Watcher, api: API, stream: bool
) -> None:
    case_id = watcher.case_id
    first = {"role": "user", "content": "First turn"}
    missed = {"role": "user", "content": "Unanswered outage turn"}
    resumed = {"role": "user", "content": "Continue after recovery"}
    field = "input" if api == "responses" else "messages"
    provider.tools = []
    reply = request_reply(fault_proxy, api, False, case_id, extra_body={field: [first]})
    history = [first, {"role": "assistant", "content": reply.text}, missed]
    deadline = time.monotonic() + 5
    while not watcher.completed and time.monotonic() < deadline:
        time.sleep(0.01)
    assert watcher.completed
    healthy_requests = len(watcher.completed)

    provider.tools = ["read_file"]
    watcher.unavailable = True
    path = "chat/completions" if api == "chat_completions" else api
    for _ in range(6):
        response = httpx.post(
            f"{fault_proxy}/v1/{path}",
            json={
                "model": "claude-test" if api == "messages" else "gpt-test",
                field: history,
                "stream": stream,
                "max_tokens": 100,
            },
            headers={"x-watcher-session-id": case_id},
            timeout=15,
        )
        assert response.status_code == (200 if stream else 503), response.text
        assert "Watcher could not evaluate this response" in response.text
        assert "toolu_0" not in response.text and "call_0" not in response.text
    assert len(watcher.completed) == healthy_requests

    watcher.unavailable = False
    reply = request_reply(fault_proxy, api, stream, case_id, extra_body={field: [*history, resumed]})
    assert reply.call_ids == ["toolu_0" if api == "messages" else "call_0"]
    evaluated = [exchange for exchange in watcher.completed if exchange.response_body.call_ids()]
    assert len(evaluated) == 1
    assert {exchange.conversation.id for exchange in watcher.requests} == {f"litellm:{case_id}"}
    request = evaluated[0].request_body
    messages = request.input if isinstance(request.input, list) else request.messages
    assert [
        (
            message.role,
            message.content
            if isinstance(message.content, str)
            else "".join(block.text for block in message.content or []),
        )
        for message in messages
        if message.role in {"user", "assistant"}
    ] == [
        ("user", "First turn"),
        ("assistant", history[1]["content"]),
        ("user", "Unanswered outage turn"),
        ("user", "Continue after recovery"),
    ]
