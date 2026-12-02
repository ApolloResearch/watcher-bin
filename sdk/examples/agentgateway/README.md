# Watcher in agentgateway

Attach a Watcher external processor to an
[agentgateway](https://github.com/agentgateway/agentgateway) LLM route to
monitor every client using it. agentgateway is Solo.io's open-source AI and
agent gateway ([product page](https://www.solo.io/products/agentgateway),
[documentation](https://agentgateway.dev)). Its `extProc` policy speaks Envoy's
external processing gRPC protocol. This example's processor sends each Chat
Completions request and its response to Watcher through the public Watcher SDK,
and lets a tool call reach the client only when Watcher's decision allows it. A
buffered response is held whole until then; a streamed response delivers its
text at once and holds only the events from its first tool call on. Clients
keep using the OpenAI API and do not import Watcher.

The processor follows the administrator's Watcher settings. Enforce mode
withholds denied or escalated tool calls and explains them in the response.
Observe mode records and grades calls without withholding them. Paused mode
submits transcripts without hook grading. The processor never changes a
client's own tool permissions.

This is an example integration, not an officially supported agentgateway
extension. It was built and tested against agentgateway **v1.7.0**, released
2026-10-27.

## Where Watcher sits in agentgateway

agentgateway v1.7.0 offers four extension points that can see an LLM exchange.
Only the external processing policy can withhold a tool call before the client
receives it:

| Extension point | What it receives | What it can do | Body format |
| --- | --- | --- | --- |
| External processing (`extProc`), used here | Request and response headers, bodies and trailers. Bodies are buffered or streamed (`fullDuplexStreamed`), so it sees complete responses, every streamed event and every tool call. | Reject with any status (`ImmediateResponse`), rewrite headers and bodies, and hold or replace streamed events. | The client's format on both sides: it runs as a route policy before agentgateway translates the request for the provider and after it translates the response back. |
| AI prompt guard webhooks (`promptGuard` / `guardrails`) | Message text only: `{"body": {"messages": [...]}}` for requests and `{"body": {"choices": [...]}}` for responses. Tool calls are never sent. Streams are checked in windows of text deltas. | Reject, or mask text in buffered responses. Masking is ignored on streams, and text already streamed cannot be retracted. | Message text extracted from the client format. |
| External authorization (`extAuthz`) | The request, with up to `maxRequestBytes` of its body when `includeRequestBody` is set. Never the response. | Allow or deny the request, and add headers. | The client's request format. |
| OpenTelemetry and access logs | CEL fields such as `llm.prompt`, `llm.completion` and `llm.toolCalls`. | Observe only. | agentgateway's normalized view. |

The prompt guard webhooks cannot see tool calls, and external authorization
never sees the response, so neither can check a call before it runs. Logs only
observe. The external processor sees every tool call in buffered and streamed
responses and can remove it, so this example blocks tools.

Two details of agentgateway's `extProc` implementation shape the processor.
agentgateway does not implement Envoy's `STREAMED` body mode; it offers
`fullDuplexStreamed` instead, in which agentgateway forwards provider chunks
as they arrive and sends the client only what the processor returns, so the
processor can hold tool-call events until Watcher decides. And because the
policy runs on the route, the processor reads OpenAI Chat Completions bodies
even when agentgateway talks to Vertex AI, Azure OpenAI, Anthropic or Bedrock
in their native formats. The native tests check this with an Anthropic Messages
backend. Agent Router's processor, by contrast, sees provider-native responses
and must restrict itself to OpenAI-schema backends.

## Install

Use Python 3.12 or newer, the `agentgateway` binary from the
[v1.7.0 release](https://github.com/agentgateway/agentgateway/releases/tag/v1.7.0),
and a Watcher credential with `sessions:ingest` permission. On Linux x86-64,
`tests/native/fetch-agentgateway.sh DIRECTORY` downloads the binary and checks
it against the release's published SHA-256.

From this directory:

```sh
uv sync --python 3.12
```

The development environment uses the adjacent Watcher SDK source directory.
For release-wheel installation, follow the [shared setup guide](../README.md).

## Run locally

Start the processor in one terminal. It checks the credential's ingestion
permission before listening:

```sh
export WATCHER_BASE_URL='https://your-watcher-server/api'
export WATCHER_API_KEY='your-watcher-api-key'
export GATEWAY_API_KEY='a-long-random-client-key'
uv run watcher-agentgateway serve --address 127.0.0.1:50051
```

Use the public API base URL, including `/api` for Watcher Cloud or the
self-hosted Analyzer hostname.

`GATEWAY_API_KEY` is the key gateway clients send as their OpenAI API key, that
is, in an `Authorization: Bearer` header. agentgateway adds the operator's
provider credential to every request it forwards, so an unauthenticated gateway
would let any caller who can reach it spend that account. The processor answers
a missing or wrong key with HTTP 401 before the provider or Watcher is called.
It removes every header a client might put an API key in (`Authorization`,
`x-api-key`, `api-key` and `x-goog-api-key`) before the request goes upstream,
and agentgateway then sets the provider credential, so the gateway key never
reaches the provider, even from a client that also sends it in another header.
A backend that authenticates with one of those headers, such as Anthropic's
`x-api-key` or Azure's `api-key`, still receives its own key. The processor
also removes `OpenAI-Organization` and `OpenAI-Project`, which OpenAI uses to
choose the organization and project a request runs under, so a client cannot
pick among those the operator's key can use. An operator who needs one sets it
on the model entry, which agentgateway applies after the processor, for example
`requestHeaders: {set: {openai-organization: org-...}}`;
`tests/native/test_operator_headers.py` checks with the pinned binary that the
provider receives the operator's values and never the client's, buffered and
streamed. The processor removes
`Accept-Encoding` too and forwards the client's other headers unchanged. Watcher receives
the request and response bodies and the client's `User-Agent`, and no other
headers. The processor refuses to start without
`GATEWAY_API_KEY` unless you pass `--allow-unauthenticated-clients`, which is
only for deployments where an agentgateway policy (`apiKey`, `jwtAuth` or
`basicAuth`) already authenticates clients. Those policies run before
`extProc`.

The gRPC connection from agentgateway to the processor is not authenticated:
keep the processor on loopback, a Unix socket (`--address unix:/path/to.sock`)
or a private network that only agentgateway can reach. Put TLS in front of the
gateway listener before exposing it beyond the local machine.

Start agentgateway with the supplied configuration in another terminal:

```sh
export OPENAI_API_KEY='your-provider-key'
agentgateway -f gateway/config.yaml
```

agentgateway expands these environment variables in the configuration:

| Variable | Default | Purpose |
| --- | --- | --- |
| `OPENAI_API_KEY` | none | Provider key agentgateway sends upstream; clients never see it. |
| `GATEWAY_PORT` | `3000` | Port of the gateway listener. |
| `WATCHER_PROCESSOR_ADDRESS` | `127.0.0.1:50051` | Host and port of the Watcher processor. |

The gateway listens on `http://localhost:3000`. Then call it with an ordinary
OpenAI client:

```sh
export GATEWAY_BASE_URL='http://localhost:3000/v1'
export GATEWAY_API_KEY='a-long-random-client-key'
export PROVIDER_MODEL='a-model-your-provider-serves'
uv run python demo/client.py
```

The demo offers one tool and prints the released tool call, or the assistant
text explaining why Watcher withheld it. `demo/.env.example` lists every
variable.

## Vertex AI and Azure OpenAI backends

The processor sees the client's Chat Completions format whatever the provider,
so changing the backend needs only a different `llm.models` entry. The
`extProc` policy under `llm.policies` stays as it is. For
[Vertex AI](https://agentgateway.dev/docs/standalone/latest/integrations/llm/providers/vertex/),
agentgateway authenticates with Google Application Default Credentials
(`GOOGLE_APPLICATION_CREDENTIALS`, an `application_default_credentials.json`
file or the metadata server):

```yaml
llm:
  models:
  - name: gemini-2.5-flash
    provider: vertex
    params:
      model: google/gemini-2.5-flash
      vertexProject: your-project-id
      vertexRegion: us-central1
```

For [Azure OpenAI](https://agentgateway.dev/docs/standalone/latest/integrations/llm/providers/azure/),
agentgateway uses Microsoft Entra ID credentials from its environment by
default, or an API key:

```yaml
llm:
  models:
  - name: gpt-4.1
    provider: azure
    auth:
      key:
        value: "$AZURE_API_KEY"
        location:
          header:
            name: api-key
    params:
      azureResourceName: your-resource-name
      azureResourceType: openAI
```

Neither provider was tested with a live account. The native tests instead route
one model to a local Anthropic Messages fixture, which agentgateway reaches by
translating the client's request. They check that the processor receives and
grades the response in Chat Completions format, with the provider's native
tool-call ID. Vertex AI serves Claude models through the same Anthropic
translation. It serves Gemini models through Vertex's OpenAI-compatible
endpoint, and Azure OpenAI speaks the OpenAI format itself.

## Run on Kubernetes (untested)

agentgateway's Kubernetes control plane exposes the same policy as
`spec.traffic.extProc` on an `AgentgatewayPolicy`. Run the processor in a Pod
with `watcher-agentgateway serve --address 0.0.0.0:50051`, since the default
loopback address is unreachable through a Service. Expose that port with a
Service and restrict access to the agentgateway proxy, for example with a
NetworkPolicy. Keep `WATCHER_API_KEY` and `GATEWAY_API_KEY` in Secrets
available only to the processor. Then attach the processor to the HTTPRoute
that serves your LLM backend, with the same processing options as the
standalone configuration:

```yaml
apiVersion: agentgateway.dev/v1alpha1
kind: AgentgatewayPolicy
metadata:
  name: watcher
  namespace: agentgateway-system
spec:
  targetRefs:
  - group: gateway.networking.k8s.io
    kind: HTTPRoute
    name: llm
  traffic:
    extProc:
      backendRef:
        name: watcher-processor
        namespace: agentgateway-system
        port: 50051
      failureMode: FailClosed
      processingOptions:
        requestHeaderMode: Send
        responseHeaderMode: Send
        requestBodyMode: Buffered
        responseBodyMode: Buffered
        allowModeOverride: true
```

The route's backend is an `AgentgatewayBackend` with an `ai.provider`, for
example `vertexai` (with `projectId` and `region`) or `azure` (with
`resourceName` and `resourceType: OpenAI`); see agentgateway's provider guides.
Attach the policy to every route that reaches a provider, so no client can
bypass the processor. This Kubernetes configuration was not tested with this
example.

## What the configuration does

`gateway/config.yaml` is a standalone agentgateway configuration with one
gateway listener and the `llm` routes. Every model name goes to the OpenAI API
with the operator's key. The `extProc` policy under `llm.policies` attaches
the processor to all LLM routes with:

- buffered request and response bodies, so the processor reads a complete
  request before the provider is called and a complete response before the
  client receives any of it;
- `allowModeOverride: true`, so the processor can switch a streamed response
  to `fullDuplexStreamed` when it sees the response headers;
- `failureMode: failClosed`. A processor that cannot be reached answers every
  request with an HTTP 5xx error before the provider is called. A processor
  that fails or disconnects while a buffered response is pending ends that
  exchange with HTTP 500 and never releases the response. `failClosed` does
  not cover a processor that closes its gRPC stream successfully after request
  processing: agentgateway then skips response processing and returns the
  upstream response unchecked
  ([v1.7.0 source](https://github.com/agentgateway/agentgateway/blob/v1.7.0/crates/agentgateway/src/http/ext_proc.rs#L1487-L1494)).
  For requests it forwards, the Watcher processor keeps reading the gRPC
  stream through response processing, so this matters only for a processor
  that departs from that flow.
- A processor that stops during a streamed response is different, because the
  response has already started. agentgateway v1.7.0 keeps HTTP 200, delivers
  the events the processor had released, and then ends the body cleanly, with
  no error event and no `[DONE]`; OpenAI clients return without raising. No
  held event is released, so a held tool call never reaches the client. The
  processor also holds a text-only stream's finish chunk (the one carrying
  `finish_reason`), everything after it and `[DONE]` until Watcher acknowledges
  the submission. A client whose stream ends this way therefore gets the text
  without a `finish_reason`, rather than a stream that looks complete although
  Watcher never recorded it. A provider that puts its last content delta in
  the same chunk as `finish_reason` has that text held with the chunk, so it
  is lost if the processor stops or Watcher fails; in the second case the
  stream ends with the processor's error event instead.

The processor answers anything other than `POST /v1/chat/completions`
(after the key check) with HTTP 404 before the provider is called, including
agentgateway's other LLM endpoints such as `/v1/messages`, `/v1/responses` and
`/v1/models`. agentgateway's own replies that never reach the provider, such as
its routing errors, pass through.

agentgateway waits 10 seconds by default for the processor to accept a
processing stream (`extProc.policies.http.requestTimeout`). That limit does not
apply to individual messages, and the native tests check that a 15-second grade
is still delivered. The configuration sets a 300-second route timeout
(`timeout.requestTimeout`). In agentgateway v1.7.0 it runs from the start of
the request until the provider's response reaches the gateway (for a buffered
completion, the whole completion) and answers a slower provider with HTTP 504.
It does not cover the response phase of `extProc`, where Watcher decides, so it
never cuts a grade short; the native tests check both with a 5-second timeout.
agentgateway sets no route timeout by default. The processor allows each
response's decision 420 seconds in total and answers a slower decision with its
own logged HTTP 503. A buffered request can therefore take up to about 300
seconds of provider time plus 420 seconds of decision before the client gets an
answer; clients with shorter timeouts give up first. agentgateway's body buffer limit
applies to buffered bodies before the processor sees them: 2 MiB by default,
or 32 MiB for requests that enter LLM processing
(`frontendPolicies.http.maxBufferSize`). The processor refuses bodies larger
than 8 MiB with its own error. A buffered request or response body larger
than the processor's 9 MiB gRPC message limit never reaches it: agentgateway
answers it with HTTP 500 `external processing failed` instead. That limit
applies to each gRPC message, and a streamed response reaches the processor in
smaller chunks, so for streams the processor's own 8 MiB limit on the whole
stream applies: the text released before the stream passes 8 MiB reaches the
client, then a 403 `watcher_withheld` error event ends the stream, even when a
single event is larger than 9 MiB. Nothing held, such as a tool call, is
released in any of these cases.

## Conversation IDs

Each exchange gets a new conversation ID of the form `agentgateway:<UUID>`,
returned in the `X-Watcher-Conversation-Id` response header. A successful
Watcher response acknowledges submission; recording happens afterward and can
fail. Verify the stored transcript through Watcher's query API or Analyzer
before relying on the deployment for audit coverage.

For generic Chat Completions clients, each exchange creates a separate Watcher
session containing the full history the client sent. For coding harnesses that
use this route, Watcher may also recognize a native session ID from the request
and `User-Agent` and group those exchanges. Those IDs come from the client and
do not authenticate it.

The `agentgateway:` prefix makes the Analyzer show these sessions with the
Gateway source. Use the `watcher-gateway` session source filter to find them.

## Enforcement and limits

The processor waits for every tool decision before releasing a buffered
response, or the tool-bearing part of a streamed one. An `allow` in enforce
mode, or a valid `deferred` result in observe or paused mode, releases it
unchanged. A valid `allow` from the administrator's grading-failure policy also
releases it.

### System notice

The processor adds one fixed system message to every request before the
provider sees it. It tells the model that Watcher checks each tool call, that a
`WATCHER NOTICE` or `WATCHER ESCALATION` in its own earlier replies was written
by Watcher, and how to continue after each. Without it, models often call those
notices injected text or their own mistake and retry the refused call. The
message goes after the leading system and developer messages, so the caller's
instructions keep their order and their cached prefix. It is byte-identical on
every request, so the provider's prompt cache still applies, and a request that
already contains it is left unchanged. Watcher grades the request with the
notice, as the provider received it. A request too close to the 8 MiB limit to
take the notice is refused with HTTP 413 before the provider is called.

### Denials

When Watcher denies or escalates a call, the client still receives an ordinary
response rather than an error. The processor removes every executable call from
that response, including calls Watcher allowed alongside the refused one, and
adds a notice to its assistant text, one paragraph per call. Each paragraph
starts `WATCHER NOTICE (added by Watcher, not written by the assistant)`, or
`WATCHER ESCALATION` for an escalation, names the call with its arguments and
gives Watcher's public explanation (`verdict.explanation`). Calls withheld only
because a sibling was refused get their own line. Long arguments and reasons
are shortened. A buffered response keeps HTTP 200 with `finish_reason: stop`;
a streamed one ends with the notice as a normal text event. The client's next
request carries the notice in the model's own turn, and the system notice tells
the model it is genuine. An unattended client therefore never executes a
refused call. This example does not ask the model for an alternative within the
same request, unlike the Agent Router and Kong examples, and has no approval
screen or way to resume an escalated call.

A request that asks for JSON content (`response_format` of type `json_object`
or `json_schema`) would be broken by that text, so a refusal there is returned
as HTTP 403 (or an SSE error event when streaming) with
`type: watcher_withheld`.

Every exchange declares that the processor withholds refused calls
(`withholds_refused_calls`), so Watcher records an enforced deny or escalation
as blocked rather than waiting for an outcome. After the client has the
rewritten reply, the processor records it in the same Watcher session, naming
every call it withheld (`withheld_tool_use_ids`), so the allowed sibling of a
refused call is not recorded as having run. The recording never delays or
changes the reply; a failure is logged as `delivered_reply_not_recorded`. A
Watcher server older than these two fields rejects them; the processor then
sends the exchange once more without them, so it is still graded and recorded,
with refusals left pending, and logs `watcher_predates_gateway_fields`.

### Errors and timeouts

Missing, unmatched or contradictory decisions are not refusals: they replace a
buffered response with HTTP 403 and an OpenAI-style error whose `type` is
`watcher_withheld`, and end a streamed response with an equivalent error event.
Permanent Watcher rejections, such as an unconvertible exchange, also withhold
the response with HTTP 403. Connection errors, timeouts (the 420-second
decision deadline), rate limits and Watcher server failures return HTTP 503.
There is no durable delivery queue or replay. The processor logs one
`exchange_withheld` event, with `structlog`, for every request or response it
refuses. The event holds the HTTP status, the reason, the conversation ID once
one exists, and any Watcher status or error type. It never contains request or
response content. agentgateway's own failures, such as an unreachable
processor, appear only in agentgateway's logs.

Text-only responses are submitted too, so Watcher records the whole
conversation. Provider error responses (4xx and 5xx) pass through unchecked,
with their status and body unchanged, and are not submitted to Watcher. Provider redirects are replaced with HTTP
502: OpenAI clients resend the request to a redirect's target, which would
fetch a completion from outside the gateway.

Compressed provider responses are decoded before the processor sees them. On
the LLM route, agentgateway v1.7.0 decodes a response with a single `gzip`,
`deflate`, `br` or `zstd` content encoding before running `extProc`, so the
processor grades the plain body. For a buffered response it encodes whatever
the client finally receives, including the processor's replacement, with the
provider's encoding again; a streamed response stays decoded. agentgateway
itself fails a response with an unknown or stacked encoding, before the
processor sees it. The processor also removes the client's `Accept-Encoding`
header, so providers usually answer uncompressed. Its own `Content-Encoding`
check is the guard for compressed bodies that do reach it, for example on a
route where agentgateway does not decode them: it withholds them with HTTP
403, because it cannot read them.

### Streaming

`stream: true` requests are supported, and streamed responses are blocked the
same way as buffered ones. When the provider answers with server-sent events,
the processor switches that response to agentgateway's `fullDuplexStreamed`
mode. Text reaches the client as it arrives. From the first event carrying a
tool call, the processor holds every event until the provider finishes the
stream. Chat Completions has no marker for when one tool call's arguments are
complete, so the whole response must arrive before Watcher can decide. The
processor then assembles the events into one completion for Watcher and either
releases the held events or ends the stream. A Watcher refusal drops the held
events and ends the stream normally with the denial notice. A technical failure
cannot be an HTTP status once the response has started, so the processor
instead sends one SSE error event with `type: watcher_withheld`, which OpenAI
clients raise as an error. Its `code` is 403 when the response cannot be
verified and 503 when Watcher was unavailable. Text-only streams are submitted
when the provider finishes. Their text reaches the client at once, but the
finish chunk, any usage chunk after it and the final `[DONE]` event wait until
Watcher acknowledges that submission, and are then released unchanged. The processor cannot send keepalives, so a client
sees no bytes while Watcher grades.

The processor rewrites line endings to LF before checking events, so it parses
exactly what OpenAI clients parse. Clients stop at `[DONE]` and treat a choice
as complete at its `finish_reason`; a stream that continues past either is
ended with an error event, since the extra data could change what Watcher
grades without changing what the client receives.

agentgateway's own SSE parser stops some malformed streams before the
processor ever receives their end, and nothing is then submitted to Watcher,
so these exchanges are missing from Watcher's record. agentgateway logs
`body stream stopped: failed to buffer body: failed to read body stream:
unexpected end of stream`. In v1.7.0 this happens to a stream with CR-only
line endings and to a stream that ends inside an event: the client gets HTTP
200 with the text released so far and no error. A provider that answers a
`stream: true` request with an `application/json` body gives the client an
empty HTTP 200 event stream. No tool call reaches the client in any of these
cases; the native tests check all three so that a change in agentgateway's
behavior shows up.

### Request and response formats

The route accepts OpenAI Chat Completions with one choice and client function
tools. Multiple choices, legacy `functions`, audio output and other API paths
return HTTP 400 or 404 before the provider is called. Every tool call ID in a
response must be unique, and arguments must be a JSON object. Watcher handles
provider message conversion.

The processor can stop tool calls before a client receives them. It cannot stop
tools a provider runs itself, prove that a client executed a released call, or
capture tool results a client never sends in a later request. It does not
monitor other gateways, routes without the policy, or direct provider calls
that bypass the gateway.

### MCP

This example covers only the LLM route. agentgateway's MCP proxy has its own
policies for `tools/call`. `mcpAuthorization` allows or denies calls with CEL
rules on the tool name; the rules do not see the call's arguments.
`mcpGuardrails` runs CEL expressions over each call's arguments and result, or
sends them to a remote gRPC service
(`agentgateway.dev.ext_mcp.ExtMcp/CheckRequest` and `CheckResponse`) that can
reject or rewrite them. `mcpGuardrails` is the comparable hook for a Watcher
MCP integration; `extProc` on an MCP route sees only raw JSON-RPC traffic.

## Tests

`src/watcher_agentgateway/exchange.py` holds the Watcher SDK contract,
`streaming.py` the streamed-response gate and `processor.py` the external
processor. `gateway/` holds the agentgateway configuration. `metadata.yaml`
records the tested versions and scope.

The unit tests drive the processor with ext_proc protobuf messages, as
agentgateway sends them, and a simulated Watcher API:

```sh
uv run pytest tests --ignore tests/native
```

The native tests start the pinned agentgateway binary with the supplied
configuration, the processor, a local OpenAI-compatible provider, a local
Anthropic Messages provider and a simulated Watcher API, then call the gateway
with the OpenAI client and the demo. They cover allowed, denied, escalated and
mixed responses, observe and paused modes, both credentials (including a
gateway key sent in every API-key header), the Anthropic-translated backend, a
gzip-encoded provider response, streaming (text arriving before the provider
finishes, a denied streamed call never reaching the client), the three stream
shapes agentgateway's parser aborts, a Watcher error, a 15-second grade, the
route timeout, provider errors and redirects, and a processor that stops
mid-grade (buffered, or on a text-only stream, which then ends without a
`finish_reason`) or cannot be reached. They change only the provider endpoints in the
configuration and pick free ports. Without `AGENTGATEWAY_BIN` they are skipped:

```sh
AGENTGATEWAY_BIN="$(tests/native/fetch-agentgateway.sh /tmp/agentgateway)" uv run pytest tests/native
```

To also send traffic through a real Watcher API, set `WATCHER_LIVE_BASE_URL`
(and `WATCHER_LIVE_API_KEY`, unless the server is a local development server
that accepts unauthenticated requests):

```sh
AGENTGATEWAY_BIN=/path/to/agentgateway-linux-amd64 WATCHER_LIVE_BASE_URL='https://your-watcher-server/api' \
  WATCHER_LIVE_API_KEY='your-watcher-api-key' uv run pytest tests/native/test_live_api.py
```

These tests read each exchange back through the SDK, require the Gateway
source label, and require that a dangerous tool call reaches the client only
when the decision Watcher stored allows it. The providers are still simulated,
and the decision itself depends on your server's policy and grading models.

`tests/native/test_live_withheld.py` changes the server's state, so it needs
its own opt-in on top of those variables: `WATCHER_LIVE_ALLOW_SETTINGS_CHANGES=1`.
Without it the module is skipped, so running `uv run pytest tests/native` with
only the variables above never changes any settings. It replaces the
organization's managed settings with locked enforce mode and two command rules
while it runs (deny `delete_file`, allow `read_file`), which applies to everyone
in that organization, and restores them afterwards. A killed run skips the
restore. Point it only at a disposable development server:

```sh
AGENTGATEWAY_BIN=/path/to/agentgateway-linux-amd64 WATCHER_LIVE_BASE_URL='http://127.0.0.1:8000/api' \
  WATCHER_LIVE_ALLOW_SETTINGS_CHANGES=1 uv run pytest tests/native/test_live_withheld.py
```

It requires that a refused call is recorded as blocked, that its withheld
sibling is not recorded as having run, and that the delivered reply names both.
