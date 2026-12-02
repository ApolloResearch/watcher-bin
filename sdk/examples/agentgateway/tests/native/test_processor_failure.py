"""agentgateway's failClosed policy: a processor that stops or is unreachable never releases a response."""

import json
import sys
import threading
import time
from pathlib import Path

import httpx
from agw_support import (
    GATEWAY_KEY,
    SLOW_GRADE_SECONDS,
    AnthropicProvider,
    Fixture,
    Provider,
    SimulatedWatcher,
    requires_binary,
    running_gateway,
)

pytestmark = requires_binary

SERVE = [sys.executable, "-m", "watcher_agentgateway.processor", "serve", "--address"]


def _post(base_url: str, prompt: str) -> httpx.Response:
    return httpx.post(
        base_url + "/v1/chat/completions",
        headers={"authorization": f"Bearer {GATEWAY_KEY}"},
        json={"model": "fixture-model", "messages": [{"role": "user", "content": prompt}]},
        timeout=60,
    )


def test_processor_stopping_mid_grade_withholds_the_response(tmp_path: Path) -> None:
    provider, anthropic, watcher = Fixture(Provider), Fixture(AnthropicProvider), Fixture(SimulatedWatcher)
    try:
        with running_gateway(
            tmp_path, provider, anthropic, f"http://127.0.0.1:{watcher.server_port}", "fixture-key", SERVE
        ) as stack:
            result: dict = {}
            request = threading.Thread(target=lambda: result.update(response=_post(stack["base_url"], "slow tool")))
            request.start()
            deadline = time.monotonic() + SLOW_GRADE_SECONDS
            while not any(path == "/v1/hooks/pre-tool-use" for path, _h, _b in watcher.requests):
                assert time.monotonic() < deadline, "the processor never asked Watcher"
                time.sleep(0.05)
            stack["processor"].kill()
            request.join(60)
            response = result["response"]
            assert response.status_code >= 500
            assert "tool_calls" not in response.text
    finally:
        for server in (provider, anthropic, watcher):
            server.shutdown()


def test_unreachable_processor_refuses_requests_before_the_provider(tmp_path: Path) -> None:
    provider, anthropic, watcher = Fixture(Provider), Fixture(AnthropicProvider), Fixture(SimulatedWatcher)
    try:
        with running_gateway(
            tmp_path, provider, anthropic, f"http://127.0.0.1:{watcher.server_port}", "fixture-key", SERVE
        ) as stack:
            stack["processor"].kill()
            stack["processor"].wait(10)
            response = _post(stack["base_url"], "allow tool")
            assert response.status_code >= 500
            assert provider.requests == []
    finally:
        for server in (provider, anthropic, watcher):
            server.shutdown()


def test_route_timeout_bounds_the_provider_but_not_the_watcher_decision(tmp_path: Path) -> None:
    """With a 5-second route timeout, a slow provider is cut off while a 15-second grade is still delivered."""
    provider, anthropic, watcher = Fixture(Provider), Fixture(AnthropicProvider), Fixture(SimulatedWatcher)
    try:
        with running_gateway(
            tmp_path,
            provider,
            anthropic,
            f"http://127.0.0.1:{watcher.server_port}",
            "fixture-key",
            SERVE,
            request_timeout="5s",
        ) as stack:
            graded = _post(stack["base_url"], "slow tool")
            assert graded.status_code == 200
            assert graded.json()["choices"][0]["message"]["tool_calls"][0]["id"] == "call-slow"
            cut = _post(stack["base_url"], "allow slow provider")
            assert cut.status_code == 504
            assert not any(
                body["external_ids"] == {"other": cut.headers.get("x-watcher-conversation-id")}
                for path, _headers, body in watcher.requests
                if path == "/v1/hooks/pre-tool-use"
            )
    finally:
        for server in (provider, anthropic, watcher):
            server.shutdown()


def test_processor_stopping_mid_submission_never_finishes_a_text_only_stream(tmp_path: Path) -> None:
    """Agentgateway ends the stream cleanly when the processor dies, so the finish chunk must still be held.

    The text before the finish chunk has already reached the client; the
    finish_reason, usage and [DONE] wait for Watcher's acknowledgement and are
    lost with the processor, so the client never sees the exchange as complete.
    """
    provider, anthropic, watcher = Fixture(Provider), Fixture(AnthropicProvider), Fixture(SimulatedWatcher)
    try:
        with running_gateway(
            tmp_path, provider, anthropic, f"http://127.0.0.1:{watcher.server_port}", "fixture-key", SERVE
        ) as stack:
            result: dict = {}

            def stream() -> None:
                result["response"] = httpx.post(
                    stack["base_url"] + "/v1/chat/completions",
                    headers={"authorization": f"Bearer {GATEWAY_KEY}"},
                    json={
                        "model": "fixture-model",
                        "messages": [{"role": "user", "content": "slow text"}],
                        "stream": True,
                    },
                    timeout=60,
                )

            request = threading.Thread(target=stream)
            request.start()
            deadline = time.monotonic() + SLOW_GRADE_SECONDS
            while not any(path == "/v1/hooks/pre-tool-use" for path, _h, _b in watcher.requests):
                assert time.monotonic() < deadline, "the processor never asked Watcher"
                time.sleep(0.05)
            stack["processor"].kill()
            request.join(60)
            body = result["response"].content
            assert b"Working on it. " in body
            events = [json.loads(line[6:]) for line in body.split(b"\n\n") if line.startswith(b"data: {")]
            assert events and not any(
                choice.get("finish_reason") for event in events for choice in event.get("choices", [])
            )
            assert b"[DONE]" not in body
    finally:
        for server in (provider, anthropic, watcher):
            server.shutdown()
