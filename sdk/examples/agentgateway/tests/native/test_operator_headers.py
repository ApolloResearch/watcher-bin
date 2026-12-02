"""An operator's OpenAI organization and project, set on the model, survive the processor; a client's never arrive.

The processor removes ``openai-organization`` and ``openai-project`` from the
client's request. The README tells operators to set their own values with the
model entry's ``requestHeaders``, which agentgateway v1.7.0 applies after the
route's ``extProc`` policy. These tests run the pinned binary with that
setting and check that the provider receives exactly the operator's values,
for buffered and streamed requests.
"""

import sys
from collections.abc import Iterator

import httpx
import pytest
from agw_support import (
    GATEWAY_KEY,
    PROVIDER_KEY,
    AnthropicProvider,
    Fixture,
    Provider,
    SimulatedWatcher,
    requires_binary,
    running_gateway,
)

pytestmark = requires_binary

SERVE = [sys.executable, "-m", "watcher_agentgateway.processor", "serve", "--address"]
OPERATOR = {"openai-organization": "operator-org-test", "openai-project": "operator-project-test"}
CLIENT = {"openai-organization": "client-org-test", "openai-project": "client-project-test"}


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict]:
    provider, anthropic, watcher = Fixture(Provider), Fixture(AnthropicProvider), Fixture(SimulatedWatcher)
    try:
        with running_gateway(
            tmp_path_factory.mktemp("operator-headers"),
            provider,
            anthropic,
            f"http://127.0.0.1:{watcher.server_port}",
            "fixture-watcher-key",
            SERVE,
            operator_headers=OPERATOR,
        ) as running:
            yield {**running, "provider": provider}
    finally:
        for server in (provider, anthropic, watcher):
            server.shutdown()


@pytest.mark.parametrize("stream", [False, True])
def test_provider_receives_the_operators_account_headers_not_the_clients(stack: dict, stream: bool) -> None:
    before = len(stack["provider"].requests)
    response = httpx.post(
        stack["base_url"] + "/v1/chat/completions",
        headers={"authorization": f"Bearer {GATEWAY_KEY}", **CLIENT},
        json={"model": "fixture-model", "messages": [{"role": "user", "content": "allow text"}], "stream": stream},
        timeout=60,
    )
    assert response.status_code == 200, response.text
    [(_path, headers, body)] = stack["provider"].requests[before:]
    assert body.get("stream", False) is stream
    assert {name: headers.get(name) for name in OPERATOR} == OPERATOR
    assert headers["authorization"] == f"Bearer {PROVIDER_KEY}"
