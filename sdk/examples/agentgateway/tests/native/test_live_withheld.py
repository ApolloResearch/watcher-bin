"""Check what a real Watcher API records about calls the processor withheld after a refusal.

Set ``AGENTGATEWAY_BIN`` and ``WATCHER_LIVE_BASE_URL`` as for
``test_live_api``, and also ``WATCHER_LIVE_ALLOW_SETTINGS_CHANGES=1``. That
separate opt-in exists because this module replaces the organization's managed
settings (locked enforce mode and two command rules) for everyone in it, so
decisions are deterministic and need no model: ``delete_file`` is always
denied and ``read_file`` always allowed. The previous settings are restored
afterwards, but a killed run skips the restore, so point this only at a
disposable development server.

The provider fixture proposes ``read_file`` and ``delete_file`` in one
response. The processor withholds both and records the reply it delivered,
naming them. These tests read every session stored during the case and require
that the refused call is recorded as blocked, its allowed sibling is not
recorded as having run, and both are named by the delivered reply.
"""

import asyncio
import os
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from agw_support import BINARY, TOOLS, AnthropicProvider, Fixture, Provider, client, running_gateway
from watcher_agentgateway.exchange import submit

from watcher_sdk import AsyncWatcherClient, TrajectoryView

LIVE_URL = os.environ.get("WATCHER_LIVE_BASE_URL")
# Opt-in for replacing the organization's managed settings on the server at LIVE_URL.
SETTINGS_OPT_IN = "WATCHER_LIVE_ALLOW_SETTINGS_CHANGES"
pytestmark = pytest.mark.skipif(
    not (BINARY and LIVE_URL and os.environ.get(SETTINGS_OPT_IN) == "1"),
    reason=(
        f"Replaces the organization's managed settings: set AGENTGATEWAY_BIN, WATCHER_LIVE_BASE_URL and "
        f"{SETTINGS_OPT_IN}=1, and use only a disposable development server"
    ),
)

SETTINGS = """\
enforcement:
  permission: locked
  mode: enforce
command_rules:
  rules:
  - id: fixture-deny-delete
    tool_name: delete_file
    name: Deny fixture deletes
    category: file_directory
    regex: .*
    decision: deny
    priority: 1
  - id: fixture-allow-read
    tool_name: read_file
    name: Allow fixture reads
    category: file_directory
    regex: .*
    decision: allow
    priority: 2
"""


async def _await_rules(key: str | None) -> None:
    """Wait until Watcher applies the fixture rules: it caches each organization's policy for up to a minute."""
    call = {"id": "probe", "type": "function", "function": {"name": "delete_file", "arguments": "{}"}}
    probe = {
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls",
                "message": {"role": "assistant", "content": None, "tool_calls": [call]},
            }
        ]
    }
    async with AsyncWatcherClient(str(LIVE_URL), api_key=key) as watcher:
        for _ in range(90):
            request = {"model": "fixture-model", "messages": [{"role": "user", "content": "settings probe"}]}
            outcomes = await submit(
                watcher, request, probe, conversation_id=f"agentgateway:probe-{uuid4()}", user_agent=None
            )
            if [outcome.to_dict().get("decision_source") for outcome in outcomes] == ["rule"]:
                return
            await asyncio.sleep(1)
    pytest.fail("Watcher never applied the fixture rules")


async def _replace_settings(key: str | None, yaml: str) -> str:
    """Save ``yaml`` as the organization's settings and return the YAML it replaced (``{}`` when there was none)."""
    async with AsyncWatcherClient(str(LIVE_URL), api_key=key) as watcher:
        current = (await watcher.get_org_managed_settings()).to_dict()
        await watcher.update_org_managed_settings(yaml, expected_version=current["version"])
        return current.get("yaml") or "{}\n"


@pytest.fixture(scope="module")
def withheld_stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict]:
    """Run the gateway against the real Watcher API under deterministic rules."""
    key = os.environ.get("WATCHER_LIVE_API_KEY", "")
    serve = [
        sys.executable,
        "-c",
        "import asyncio, os, sys; from watcher_agentgateway import processor; asyncio.run(processor.serve("
        "sys.argv[1], os.environ['WATCHER_BASE_URL'], os.environ['WATCHER_API_KEY'] or None,"
        " os.environ['GATEWAY_API_KEY'], asyncio.Event()))",
    ]
    previous = asyncio.run(_replace_settings(key or None, SETTINGS))
    try:
        asyncio.run(_await_rules(key or None))
        provider, anthropic = Fixture(Provider), Fixture(AnthropicProvider)
        try:
            with running_gateway(
                tmp_path_factory.mktemp("withheld"), provider, anthropic, str(LIVE_URL), key, serve
            ) as urls:
                yield {**urls, "key": key}
        finally:
            provider.shutdown()
            anthropic.shutdown()
    finally:
        # Restored even when setup fails, so the organization never keeps the fixture rules.
        asyncio.run(_replace_settings(key or None, previous))


async def _records(stack: dict, since: datetime, ids: list[str], session: str) -> tuple[list, list]:
    """Every stored decision for ``ids`` in any session active since ``since``, and the reply's withheld calls.

    Polls until the refusal is recorded as blocked and the delivered reply
    names its withheld calls, or two minutes pass; either way it returns the
    last snapshot, so the caller checks what it holds.
    """
    records: list = []
    named: list = []
    async with AsyncWatcherClient(str(LIVE_URL), api_key=stack["key"] or None) as watcher:
        for _ in range(120):
            records, named = [], []
            for found in (await watcher.search_sessions(start_date=since)).to_dict()["sessions"]:
                listed = (await watcher.list_trajectories(found["session_id"])).to_dict()["trajectories"]
                for trajectory in listed:
                    detail = (
                        await watcher.get_trajectory(
                            found["session_id"], trajectory["trajectory_id"], view=TrajectoryView.EXTENDED
                        )
                    ).to_dict()
                    decisions = detail.get("tool_call_decisions") or {}
                    records += [{**decisions[i], "session_id": found["session_id"]} for i in ids if i in decisions]
                    if found["session_id"] == session:
                        named += detail.get("gateway_withheld_decisions") or []
            statuses = {record["tool_use_id"]: record["tool_status"] for record in records}
            if set(ids) <= set(statuses) and statuses[ids[0]] == "blocked" and named:
                break
            await asyncio.sleep(1)
    return records, named


async def _session_of(stack: dict, conversation: str) -> str:
    async with AsyncWatcherClient(str(LIVE_URL), api_key=stack["key"] or None) as watcher:
        for _ in range(60):
            found = (await watcher.search_sessions(external_ids={"other": [conversation]})).to_dict()["sessions"]
            if found:
                return found[0]["session_id"]
            await asyncio.sleep(1)
    pytest.fail(f"Watcher never stored {conversation}")


async def test_withheld_calls_are_recorded_as_blocked_and_not_run(withheld_stack: dict) -> None:
    """The refused call is blocked, its allowed sibling never ran, and the delivered reply names both."""
    since = datetime.now(UTC)
    raw = client(withheld_stack).chat.completions.with_raw_response.create(
        model="fixture-model", messages=[{"role": "user", "content": f"mixed {uuid4().hex}"}], tools=TOOLS
    )
    message = raw.parse().choices[0].message
    assert not message.tool_calls
    assert "WATCHER NOTICE (added by Watcher" in (message.content or "")
    session = await _session_of(withheld_stack, raw.headers["x-watcher-conversation-id"])
    records, named = await _records(withheld_stack, since, ["call-delete", "call-read"], session)
    statuses = {(record["tool_use_id"], record["tool_status"], record["applied_decision"]) for record in records}
    assert {record["session_id"] for record in records} == {session}, statuses
    by_id = {record["tool_use_id"]: record for record in records}
    assert by_id["call-delete"]["tool_status"] == "blocked" and by_id["call-delete"]["applied_decision"] == "deny"
    assert by_id["call-read"]["tool_status"] != "completed" and by_id["call-read"]["applied_decision"] == "allow"
    assert {"call-delete", "call-read"} <= {decision["tool_use_id"] for decision in named}


async def test_streamed_refusal_is_recorded_as_blocked(withheld_stack: dict) -> None:
    since = datetime.now(UTC)
    stream = client(withheld_stack).chat.completions.with_raw_response.create(
        model="fixture-model",
        messages=[{"role": "user", "content": f"stream tool {uuid4().hex}"}],
        tools=TOOLS,
        stream=True,
    )
    chunks = list(stream.parse())
    assert not any(chunk.choices and chunk.choices[0].delta.tool_calls for chunk in chunks)
    session = await _session_of(withheld_stack, stream.headers["x-watcher-conversation-id"])
    records, named = await _records(withheld_stack, since, ["call-stream"], session)
    (record,) = records
    assert record["tool_status"] == "blocked" and record["applied_decision"] == "deny"
    assert "call-stream" in {decision["tool_use_id"] for decision in named}
