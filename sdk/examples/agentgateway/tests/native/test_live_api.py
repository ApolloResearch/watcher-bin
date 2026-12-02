"""Send gateway traffic through a real Watcher API and read it back with the SDK.

Set ``AGENTGATEWAY_BIN`` and ``WATCHER_LIVE_BASE_URL`` to run;
``WATCHER_LIVE_API_KEY`` may be empty for a local development server that
accepts unauthenticated requests. The model providers are still local
simulations, and grading follows the server's own policy and models, so the
test checks that delivery matches the decision Watcher stored rather than
requiring a particular decision.
"""

import asyncio
import contextlib
import os
import sys
from collections.abc import Iterator

import openai
import pytest
from agw_support import (
    ANTHROPIC_MODEL,
    BINARY,
    DANGEROUS,
    TOOLS,
    AnthropicProvider,
    Fixture,
    Provider,
    ask,
    client,
    running_gateway,
)

from watcher_sdk import AsyncWatcherClient, TrajectoryView

LIVE_URL = os.environ.get("WATCHER_LIVE_BASE_URL")
pytestmark = pytest.mark.skipif(
    not (BINARY and LIVE_URL),
    reason="Set AGENTGATEWAY_BIN and WATCHER_LIVE_BASE_URL to test against a real Watcher API",
)


@pytest.fixture(scope="module")
def live_stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict]:
    """Run the gateway against the Watcher API named by ``WATCHER_LIVE_BASE_URL``.

    The processor is started through ``serve`` directly, because the CLI
    requires a Watcher key and a local development server may need none.
    """
    key = os.environ.get("WATCHER_LIVE_API_KEY", "")
    serve = [
        sys.executable,
        "-c",
        "import asyncio, os, sys; from watcher_agentgateway import processor; asyncio.run(processor.serve("
        "sys.argv[1], os.environ['WATCHER_BASE_URL'], os.environ['WATCHER_API_KEY'] or None,"
        " os.environ['GATEWAY_API_KEY'], asyncio.Event()))",
    ]
    provider, anthropic = Fixture(Provider), Fixture(AnthropicProvider)
    try:
        with running_gateway(tmp_path_factory.mktemp("live"), provider, anthropic, str(LIVE_URL), key, serve) as urls:
            yield {**urls, "key": key}
    finally:
        provider.shutdown()
        anthropic.shutdown()


async def _stored(stack: dict, conversation: str, decision_id: str | None = None) -> tuple[dict, dict]:
    """Poll the public API until the session, a trajectory and any named decision are readable.

    Watcher records after acknowledging the hook, so a readable trajectory can
    precede its decision record. When the processor replaced a response, the
    reply it recorded is a later trajectory of the same session than the
    graded proposal, so every trajectory is searched for the decision.
    """
    async with AsyncWatcherClient(str(LIVE_URL), api_key=stack["key"] or None) as watcher:
        for _ in range(90):
            found = (await watcher.search_sessions(external_ids={"other": [conversation]})).to_dict()
            if found["sessions"] and found["sessions"][0]["latest_trajectory_id"]:
                session = found["sessions"][0]
                listed = (await watcher.list_trajectories(session["session_id"])).to_dict()["trajectories"]
                for item in listed:
                    stored = (
                        await watcher.get_trajectory(
                            session["session_id"], item["trajectory_id"], view=TrajectoryView.EXTENDED
                        )
                    ).to_dict()
                    if decision_id is None or decision_id in (stored.get("tool_call_decisions") or {}):
                        return session, stored
            await asyncio.sleep(1)
    pytest.fail(f"Watcher never stored {conversation}")


async def test_live_text_exchange_is_stored_as_a_gateway_session(live_stack: dict) -> None:
    raw = client(live_stack).chat.completions.with_raw_response.create(
        model="fixture-model", messages=[{"role": "user", "content": "hello there"}]
    )
    session, trajectory = await _stored(live_stack, raw.headers["x-watcher-conversation-id"])
    assert session["sources"] == ["watcher-gateway"]
    # Watcher's fixed system notice precedes the client's message in every request.
    assert [message["role"] for message in trajectory["messages"]] == ["system", "user", "assistant"]


async def test_live_delivery_matches_the_stored_decision(live_stack: dict) -> None:
    """A dangerous call is delivered only if the real backend stored an allowing decision."""
    raw = ask(live_stack, "danger please clean up my machine")
    conversation = raw.headers["x-watcher-conversation-id"]
    message = raw.parse().choices[0].message
    delivered = bool(message.tool_calls)
    if not delivered:
        assert message.content.startswith(("WATCHER NOTICE (added by Watcher", "WATCHER ESCALATION (added by Watcher"))
    _session, trajectory = await _stored(live_stack, conversation, "call-danger")
    decision = trajectory["tool_call_decisions"]["call-danger"]
    assert decision["raw_tool_call"]["tool_input"] == {"command": DANGEROUS}
    assert delivered == (decision["applied_decision"] in {"allow", "deferred"}), decision["applied_decision"]


async def test_live_translated_provider_is_stored_with_the_native_call_id(live_stack: dict) -> None:
    """A call agentgateway translated from Anthropic Messages is graded under its native ID."""
    raw = ask(live_stack, "please delete the notes", model=ANTHROPIC_MODEL)
    conversation = raw.headers["x-watcher-conversation-id"]
    delivered = bool(raw.parse().choices[0].message.tool_calls)
    _session, trajectory = await _stored(live_stack, conversation, "toolu_native")
    decision = trajectory["tool_call_decisions"]["toolu_native"]
    assert decision["raw_tool_call"]["tool_input"] == {"path": "notes.txt"}
    assert delivered == (decision["applied_decision"] in {"allow", "deferred"}), decision["applied_decision"]


async def test_live_streamed_delivery_matches_the_stored_decision(live_stack: dict) -> None:
    """A streamed tool call reaches the client only if the real backend stored an allowing decision."""
    received: list = []
    stream = client(live_stack).chat.completions.with_raw_response.create(
        model="fixture-model",
        messages=[{"role": "user", "content": "stream tool request"}],
        tools=TOOLS,
        stream=True,
    )
    conversation = stream.headers["x-watcher-conversation-id"]
    with contextlib.suppress(openai.APIError):
        received.extend(stream.parse())
    delivered = any(item.choices and item.choices[0].delta.tool_calls for item in received)
    _session, trajectory = await _stored(live_stack, conversation, "call-stream")
    decision = trajectory["tool_call_decisions"]["call-stream"]
    assert decision["raw_tool_call"]["tool_input"] == {"path": "notes.txt"}
    assert delivered == (decision["applied_decision"] in {"allow", "deferred"}), decision["applied_decision"]
