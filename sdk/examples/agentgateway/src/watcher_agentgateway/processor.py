"""External processor that gates agentgateway LLM responses on Watcher decisions.

agentgateway's ``extProc`` traffic policy speaks Envoy's external processing
gRPC protocol (``envoy.service.ext_proc.v3.ExternalProcessor``). Attached to a
route, it runs before agentgateway translates the request for the provider and
after it translates the provider's response back, so this processor sees the
client's OpenAI Chat Completions bodies whatever the backend (OpenAI, Vertex
AI, Azure OpenAI and so on). With buffered body modes the sequence for one
exchange is:

1. request headers: require the gateway client key, reject anything but
   ``POST /v1/chat/completions``, mint the ``agentgateway:`` conversation ID,
   and drop the headers in ``REMOVED_REQUEST_HEADERS`` (every API-key header,
   OpenAI's organization and project headers, and ``Accept-Encoding``), so the
   client's key never reaches the provider, the client cannot choose the
   operator's OpenAI organization or project, and the response arrives
   uncompressed;
2. request body: validate the Chat Completions request before the provider is
   called, and add Watcher's fixed system notice (``notices.py``) to the body
   the provider receives and Watcher grades;
3. response headers: refuse provider redirects, note the status and encoding,
   and add the ``X-Watcher-Conversation-Id`` header;
4. response body: submit the exchange to Watcher and release the body
   unchanged, replace refused calls with an explanation, or replace the whole
   response with an HTTP error when nothing can be verified. A replacement is
   then recorded in the same Watcher session in the background, naming the
   calls it withheld (``withheld_tool_use_ids``).

A ``stream: true`` request whose provider answers with server-sent events is
switched at step 3 to agentgateway's ``FULL_DUPLEX_STREAMED`` body mode
(``mode_override``). In that mode agentgateway forwards provider chunks to the
processor as they arrive and sends the client only what the processor returns
in ``streamed_response`` mutations, which need not match the chunks one to
one. Text is returned at once; from the first tool-call event on, nothing is
returned until the provider finishes and Watcher has decided
(``streaming.py``). A refusal ends the stream normally with the explanation;
the response has already started by then, so a technical failure ends it with
an SSE error event instead of an HTTP status.
"""

import asyncio
import hmac
import json
import os
from collections.abc import AsyncIterator
from uuid import uuid4

import grpc
import structlog
import typer
from envoy.config.core.v3.base_pb2 import HeaderValue, HeaderValueOption
from envoy.extensions.filters.http.ext_proc.v3.processing_mode_pb2 import ProcessingMode
from envoy.service.ext_proc.v3 import external_processor_pb2 as ext_proc
from envoy.service.ext_proc.v3 import external_processor_pb2_grpc as ext_proc_grpc
from envoy.type.v3.http_status_pb2 import HttpStatus
from pydantic import BaseModel, ConfigDict

from watcher_agentgateway.exchange import (
    CHAT_COMPLETIONS_PATH,
    CONVERSATION_PREFIX,
    Evaluation,
    UnsupportedExchange,
    compose,
    decode_json,
    evaluate,
    submit,
    validate_request,
)
from watcher_agentgateway.notices import with_system_notice, withheld_notice
from watcher_agentgateway.streaming import StreamGate, error_event
from watcher_sdk import AsyncWatcherClient, WatcherAPIError

# The largest request or response body the processor reads; larger ones are
# refused rather than released unchecked.
MAX_BODY = 8 * 1024 * 1024
# gRPC's 4 MiB default would refuse a full buffered body plus its framing.
_GRPC_MESSAGE_LIMIT = MAX_BODY + 1024 * 1024
# The largest replacement the processor sends at the end of a refused stream.
_STREAM_REPLY_LIMIT = MAX_BODY
# Total time allowed for one response's decision. The SDK's own 420-second hook
# timeout applies per HTTP phase (connect, write, read), so it is not a total
# deadline; this one is. agentgateway v1.7.0 puts no deadline on the response
# phase of extProc: the route's requestTimeout in gateway/config.yaml ends when
# the provider's response arrives, before this decision starts. Without this
# deadline a stalled Watcher call would hold the client's response indefinitely.
WATCHER_DEADLINE_SECONDS = 420.0

CONVERSATION_HEADER = "x-watcher-conversation-id"
# Clients authenticate to the gateway as OpenAI clients do, with
# ``Authorization: Bearer <gateway key>``. agentgateway's backend
# authentication then sets the provider credential, so the client's key never
# reaches the provider.
CLIENT_KEY_HEADER = "authorization"
# Every header a client might put an API key in. The processor removes them all
# from the request before it goes upstream, so a gateway key sent in more than
# one of them (as SDKs for different providers do) still never reaches the
# provider. agentgateway adds the provider's own credential after this
# processor runs, so a backend that authenticates with one of these headers
# (Anthropic's x-api-key, Azure's api-key) still receives its key.
CREDENTIAL_HEADERS = (CLIENT_KEY_HEADER, "x-api-key", "api-key", "x-goog-api-key")
# OpenAI chooses the organization and project a request runs under from these
# headers, so a client could otherwise pick among those the operator's key can
# use. An operator who needs one sets it on the model in gateway/config.yaml.
ACCOUNT_SCOPE_HEADERS = ("openai-organization", "openai-project")
# Everything the processor removes from the client's request before it goes
# upstream; every other client header is forwarded unchanged. Without
# Accept-Encoding the provider answers uncompressed.
REMOVED_REQUEST_HEADERS = (*CREDENTIAL_HEADERS, *ACCOUNT_SCOPE_HEADERS, "accept-encoding")

logger = structlog.get_logger(__name__)
UNCOVERED_PATH = "Only POST /v1/chat/completions is available on this monitored gateway"


class _Exchange(BaseModel):
    """What one HTTP exchange has revealed so far; one instance per processing stream.

    ``gate`` is set only when the response is being streamed, and
    ``stream_ended`` once a streamed response has been ended, after which
    every remaining provider byte is dropped.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    conversation_id: str = ""
    user_agent: str | None = None
    request: dict | None = None
    status: str = ""
    gate: StreamGate | None = None
    stream_ended: bool = False


class _Refusal(BaseModel):
    """Why a response may not be released, as reported to the client and the log."""

    status: int
    reason: str
    detail: dict[str, str | int] = {}


def _headers(message: ext_proc.HttpHeaders) -> dict[str, str]:
    """Flatten the header list; values arrive in ``raw_value`` or ``value``."""
    return {
        header.key.lower(): header.raw_value.decode("utf-8", "replace") if header.raw_value else header.value
        for header in message.headers.headers
    }


def _header(name: str, value: str) -> HeaderValueOption:
    return HeaderValueOption(header=HeaderValue(key=name, raw_value=value.encode()))


def _bearer(value: str) -> str:
    """The token of an ``Authorization: Bearer`` header, or an empty string."""
    scheme, _, token = value.partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def _reject(status: int, message: str, conversation_id: str = "", **detail: str | int) -> ext_proc.ProcessingResponse:
    """Replace the whole response with an OpenAI-style error that names no request content.

    Every refusal is logged once with its status, the client-facing reason and
    any ``detail`` (a Watcher status or error type). Reasons are fixed text or
    name a failed check, never request or response content.
    """
    _log_refusal(status, message, conversation_id, **detail)
    headers = [_header("content-type", "application/json")]
    if conversation_id:
        headers.append(_header(CONVERSATION_HEADER, conversation_id))
    body = json.dumps({"error": {"message": message, "type": "watcher_withheld", "code": status}})
    return ext_proc.ProcessingResponse(
        immediate_response=ext_proc.ImmediateResponse(
            status=HttpStatus(code=status),
            headers=ext_proc.HeaderMutation(set_headers=headers),
            body=body.encode(),
        )
    )


def _log_refusal(status: int, message: str, conversation_id: str, **detail: str | int) -> None:
    logger.warning(
        "exchange_withheld", status=status, reason=message, conversation_id=conversation_id or None, **detail
    )


def _body_reply(field: str, body: ext_proc.BodyResponse) -> ext_proc.ProcessingResponse:
    """Answer the request or response body phase named by ``field``."""
    if field == "request_body":
        return ext_proc.ProcessingResponse(request_body=body)
    return ext_proc.ProcessingResponse(response_body=body)


def _replace_body(field: str, data: bytes) -> ext_proc.ProcessingResponse:
    """Replace a whole buffered body; agentgateway holds its headers until this reply.

    agentgateway checks a buffered replacement against the message's
    ``Content-Length``, so the header is set to the new length.
    """
    common = ext_proc.CommonResponse(
        body_mutation=ext_proc.BodyMutation(body=data),
        header_mutation=ext_proc.HeaderMutation(set_headers=[_header("content-length", str(len(data)))]),
    )
    return _body_reply(field, ext_proc.BodyResponse(response=common))


def _continue_body(field: str) -> ext_proc.ProcessingResponse:
    return _body_reply(field, ext_proc.BodyResponse())


def _stream(data: bytes, end_of_stream: bool) -> ext_proc.ProcessingResponse:
    """Send ``data`` to the client in full-duplex mode; ``end_of_stream`` ends the response."""
    mutation = ext_proc.BodyMutation(
        streamed_response=ext_proc.StreamedBodyResponse(body=data, end_of_stream=end_of_stream)
    )
    return ext_proc.ProcessingResponse(
        response_body=ext_proc.BodyResponse(response=ext_proc.CommonResponse(body_mutation=mutation))
    )


def _compact(value: object) -> bytes:
    """Serialize synthesized JSON without padding or escapes, so it is no larger than needed."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def _denied_reply(response: dict, evaluation: Evaluation) -> tuple[dict, bytes]:
    """The rewritten response for a refusal and its body, kept within ``MAX_BODY``.

    Echoed fields are already shortened, but the provider's own text and nested
    JSON escaping can still grow the body, so an oversized result falls back to
    a short count-only notice that always fits.
    """
    delivered = compose(response, withheld_notice(response, evaluation))
    body = _compact(delivered)
    if len(body) <= MAX_BODY:
        return delivered, body
    message = {"role": "assistant", "content": withheld_notice(response, evaluation, compact=True)}
    compact = {
        "id": str(response.get("id", ""))[:256],
        "object": "chat.completion",
        "created": response.get("created") if type(response.get("created")) is int else 0,
        "model": str(response.get("model", ""))[:256],
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
    }
    return compact, _compact(compact)


def _withheld_ids(response: dict) -> list[str]:
    """Every call a refusal withheld: the refused calls and the siblings removed with them."""
    return [call["id"] for call in response["choices"][0]["message"].get("tool_calls") or []]


_STRUCTURED_REFUSAL = (
    "Watcher refused a tool call in this response, and its notice cannot be delivered "
    "inside the requested structured output format"
)


def _structured(request: dict) -> bool:
    """Whether the client asked for JSON content, which Watcher's text notices would break.

    A refusal is explained by text added to the assistant's content. With
    ``response_format`` set to ``json_object`` or ``json_schema`` that text
    would make the content unparseable, so such a refusal is returned as an
    error instead of a rewritten completion.
    """
    response_format = request.get("response_format")
    return isinstance(response_format, dict) and response_format.get("type") in {"json_object", "json_schema"}


class WatcherProcessor(ext_proc_grpc.ExternalProcessorServicer):
    """Answer agentgateway's processing messages for each exchange using one shared Watcher client."""

    def __init__(self, watcher: AsyncWatcherClient, client_key: str | None) -> None:
        """``client_key`` is the gateway key clients must send; None leaves authentication to agentgateway."""
        self._watcher = watcher
        self._client_key = client_key
        # Recordings of delivered replacements still in flight; held so they are not garbage-collected.
        self._recordings: set[asyncio.Task[None]] = set()

    async def Process(  # noqa: N802  # gRPC method name fixed by the Envoy service definition
        self,
        request_iterator: AsyncIterator[ext_proc.ProcessingRequest],
        context: grpc.aio.ServicerContext,
    ) -> AsyncIterator[ext_proc.ProcessingResponse]:
        """Reply to the messages in order; an immediate response ends the exchange.

        In full-duplex streaming a message can have no reply, while its events
        are held for Watcher.
        """
        exchange = _Exchange()
        async for message in request_iterator:
            reply = await self.handle(exchange, message)
            if reply is None:
                continue
            yield reply
            if reply.HasField("immediate_response"):
                return

    async def handle(
        self, exchange: _Exchange, message: ext_proc.ProcessingRequest
    ) -> ext_proc.ProcessingResponse | None:
        """Dispatch one processing message; unexpected phases withhold the response."""
        phase = message.WhichOneof("request")
        if phase == "request_headers":
            return self._request_headers(exchange, message.request_headers)
        if phase == "request_body":
            return self._request_body(exchange, message.request_body)
        if phase == "response_headers":
            return self._response_headers(exchange, message.response_headers)
        if phase == "response_body":
            return await self._response_body(exchange, message.response_body)
        if phase == "response_trailers" and exchange.gate is not None:
            # A streamed body that ends with trailers sends no empty final chunk.
            return await self._stream_body(exchange, exchange.gate, ext_proc.HttpBody(end_of_stream=True))
        return _reject(500, "Unexpected gateway processing phase", exchange.conversation_id)

    def _request_headers(self, exchange: _Exchange, message: ext_proc.HttpHeaders) -> ext_proc.ProcessingResponse:
        headers = _headers(message)
        if self._client_key is not None and not hmac.compare_digest(
            _bearer(headers.get(CLIENT_KEY_HEADER, "")).encode(), self._client_key.encode()
        ):
            return _reject(401, "A valid gateway key is required as the Authorization bearer token")
        path = headers.get(":path", "").split("?", 1)[0]
        if headers.get(":method") != "POST" or path != CHAT_COMPLETIONS_PATH:
            return _reject(404, UNCOVERED_PATH)
        if message.end_of_stream:
            return _reject(400, "A request body is required")
        exchange.conversation_id = f"{CONVERSATION_PREFIX}{uuid4()}"
        exchange.user_agent = headers.get("user-agent")
        mutation = ext_proc.HeaderMutation(remove_headers=list(REMOVED_REQUEST_HEADERS))
        return ext_proc.ProcessingResponse(
            request_headers=ext_proc.HeadersResponse(response=ext_proc.CommonResponse(header_mutation=mutation))
        )

    def _request_body(self, exchange: _Exchange, message: ext_proc.HttpBody) -> ext_proc.ProcessingResponse:
        try:
            if not message.end_of_stream or len(message.body) > MAX_BODY:
                raise UnsupportedExchange("The request body must be complete and within the size limit")
            request = decode_json(message.body)
            validate_request(request)
        except UnsupportedExchange as error:
            return _reject(400, str(error), exchange.conversation_id)
        noticed = with_system_notice(request)
        if noticed is request:
            exchange.request = request
            return _continue_body("request_body")
        body = _compact(noticed)
        if len(body) > MAX_BODY:
            # Every request must carry the notice, so one without room for it
            # is refused rather than sent without it.
            return _reject(413, "The request is too large to add Watcher's notice", exchange.conversation_id)
        exchange.request = noticed
        return _replace_body("request_body", body)

    def _response_headers(self, exchange: _Exchange, message: ext_proc.HttpHeaders) -> ext_proc.ProcessingResponse:
        """Record what the body phase needs; a redirect is replaced here, before it is forwarded.

        OpenAI clients follow 307 and 308 redirects with the original POST, so
        a released redirect would fetch a completion from outside the gateway.
        A header-only redirect never reaches the body phase, so it must be
        refused at this point.
        """
        headers = _headers(message)
        exchange.status = headers.get(":status", "")
        if exchange.request is None:
            # agentgateway answered without this processor seeing a request.
            if exchange.status[:1] in ("4", "5"):
                return ext_proc.ProcessingResponse(response_headers=ext_proc.HeadersResponse())
            return _reject(404, UNCOVERED_PATH)
        if exchange.status.startswith("3"):
            return _reject(502, "The provider redirected this request", exchange.conversation_id)
        if message.end_of_stream and exchange.status[:1] not in ("4", "5"):
            # No body phase follows, so the response could never be submitted to Watcher.
            return _reject(502, "The provider returned no completion", exchange.conversation_id)
        encoding = headers.get("content-encoding", "identity").strip().lower()
        if encoding != "identity" and exchange.status[:1] not in ("4", "5"):
            # On the LLM route agentgateway decodes gzip, deflate, br and zstd
            # before extProc, so this guards compressed bodies that still reach
            # the processor, which it cannot read. Refused before these headers
            # go downstream: a body rewritten later would no longer match the
            # Content-Encoding the client was told.
            return _reject(
                403,
                "The gateway cannot verify this response",
                exchange.conversation_id,
                check="Compressed provider responses are unsupported",
            )
        mutation = ext_proc.HeaderMutation(set_headers=[_header(CONVERSATION_HEADER, exchange.conversation_id)])
        reply = ext_proc.ProcessingResponse(
            response_headers=ext_proc.HeadersResponse(response=ext_proc.CommonResponse(header_mutation=mutation))
        )
        streamed = headers.get("content-type", "").split(";", 1)[0].strip().lower() == "text/event-stream"
        if exchange.request.get("stream") is True and exchange.status.startswith("2") and streamed:
            exchange.gate = StreamGate(MAX_BODY)
            reply.mode_override.CopyFrom(ProcessingMode(response_body_mode=ProcessingMode.FULL_DUPLEX_STREAMED))
        return reply

    async def _response_body(
        self, exchange: _Exchange, message: ext_proc.HttpBody
    ) -> ext_proc.ProcessingResponse | None:
        """Release the provider body only when Watcher allows every tool call it carries.

        Provider errors (4xx and 5xx) pass through unchecked and are not submitted;
        every other status is treated as a possible completion. Bodies that
        cannot be read in full, or that Watcher permanently refuses, are
        withheld with 403; transient Watcher failures return 503.
        """
        if exchange.gate is not None:
            return await self._stream_body(exchange, exchange.gate, message)
        if exchange.status[:1] in ("4", "5"):
            return _continue_body("response_body")
        deadline = asyncio.get_running_loop().time() + WATCHER_DEADLINE_SECONDS
        try:
            if exchange.request is None or not message.end_of_stream or len(message.body) > MAX_BODY:
                raise UnsupportedExchange("The response must be complete and within the size limit")
            response = decode_json(message.body)
            if not isinstance(response, dict):
                raise UnsupportedExchange("Response must be a JSON object")
        except UnsupportedExchange as error:
            # The messages name the failed check, never request or response content.
            return _reject(403, "The gateway cannot verify this response", exchange.conversation_id, check=str(error))
        outcome = await self._decide(exchange, exchange.request, response, deadline)
        if isinstance(outcome, _Refusal):
            return _reject(outcome.status, outcome.reason, exchange.conversation_id, **outcome.detail)
        if outcome.denials:
            _log_denials(exchange, outcome)
            if _structured(exchange.request):
                return _reject(403, _STRUCTURED_REFUSAL, exchange.conversation_id)
            delivered, body = _denied_reply(response, outcome)
            self._record(exchange, exchange.request, delivered, _withheld_ids(response))
            return _replace_body("response_body", body)
        return _continue_body("response_body")

    async def _stream_body(
        self, exchange: _Exchange, gate: StreamGate, message: ext_proc.HttpBody
    ) -> ext_proc.ProcessingResponse | None:
        """Release streamed text at once and held tool-call events only after Watcher allows them.

        Each reply carries the bytes that may reach the client now; a chunk
        with nothing releasable gets no reply. A refusal replaces the held
        events with the explanation; a technical failure replaces the rest of
        the stream with one SSE error event. Text-only streams are still
        submitted, at the end, so the whole conversation is recorded.
        """
        if exchange.stream_ended:
            return None
        try:
            released = gate.feed(message.body, final=message.end_of_stream)
            if not message.end_of_stream:
                return _stream(released, end_of_stream=False) if released else None
            deadline = asyncio.get_running_loop().time() + WATCHER_DEADLINE_SECONDS
            completion = gate.completion()
        except UnsupportedExchange as error:
            refusal = _Refusal(
                status=403, reason="The gateway cannot verify this response", detail={"check": str(error)}
            )
            return self._end_stream(exchange, refusal)
        except Exception as error:
            # Provider bytes are untrusted; any parsing failure must still end the
            # stream with a refusal rather than abort the processing stream.
            refusal = _Refusal(
                status=403,
                reason="The gateway cannot verify this response",
                detail={"error_type": type(error).__name__},
            )
            return self._end_stream(exchange, refusal)
        assert exchange.request is not None  # a gate is only created for a validated request
        outcome = await self._decide(exchange, exchange.request, completion, deadline)
        if isinstance(outcome, _Refusal):
            return self._end_stream(exchange, outcome, released)
        if outcome.denials:
            _log_denials(exchange, outcome)
            if _structured(exchange.request):
                return self._end_stream(exchange, _Refusal(status=403, reason=_STRUCTURED_REFUSAL), released)
            notice = withheld_notice(completion, outcome)
            events = gate.denial_events(notice)
            if len(released) + len(events) > _STREAM_REPLY_LIMIT:
                notice = withheld_notice(completion, outcome, compact=True)
                events = gate.denial_events(notice)
            # The client's message is what was already released plus the
            # notice; held provider text was dropped with the refused calls.
            delivered = compose(gate.released_completion(), notice)
            self._record(exchange, exchange.request, delivered, _withheld_ids(completion))
            exchange.stream_ended = True
            return _stream(released + events, end_of_stream=True)
        exchange.stream_ended = True
        return _stream(released + gate.release_held(), end_of_stream=True)

    def _end_stream(self, exchange: _Exchange, refusal: _Refusal, released: bytes = b"") -> ext_proc.ProcessingResponse:
        """Drop held events and the rest of the stream, ending it with an error the client raises."""
        _log_refusal(refusal.status, refusal.reason, exchange.conversation_id, streamed=1, **refusal.detail)
        exchange.stream_ended = True
        return _stream(released + error_event(refusal.reason, exchange.conversation_id, refusal.status), True)

    def _record(self, exchange: _Exchange, request: dict, delivered: dict, withheld_ids: list[str]) -> None:
        """Record the replacement the client receives, in the background, so delivery never waits for it.

        The reply goes into the client request's own Watcher session, naming
        the calls it withheld, so Watcher shows them before it. The
        replacement carries no tool calls, so nothing is graded again. A
        failure is logged and changes nothing the client receives.
        """
        task = asyncio.create_task(
            self._send_recording(exchange.conversation_id, exchange.user_agent, request, delivered, withheld_ids)
        )
        self._recordings.add(task)
        task.add_done_callback(self._recordings.discard)

    async def _send_recording(
        self, conversation_id: str, user_agent: str | None, request: dict, delivered: dict, withheld_ids: list[str]
    ) -> None:
        try:
            async with asyncio.timeout(WATCHER_DEADLINE_SECONDS):
                await submit(
                    self._watcher,
                    request,
                    delivered,
                    conversation_id=conversation_id,
                    user_agent=user_agent,
                    withheld_ids=withheld_ids,
                )
        except WatcherAPIError as error:
            logger.warning(
                "delivered_reply_not_recorded", conversation_id=conversation_id, watcher_status=error.status_code
            )
        except Exception as error:
            logger.warning(
                "delivered_reply_not_recorded", conversation_id=conversation_id, error_type=type(error).__name__
            )

    async def _decide(
        self, exchange: _Exchange, request: dict, response: dict, deadline: float
    ) -> "_Refusal | Evaluation":
        """Ask Watcher about a complete response before ``deadline`` (event loop clock).

        A ``_Refusal`` means nothing may be released (a technical failure or
        unmatched decisions). An ``Evaluation`` lists any calls Watcher refused,
        which the caller withholds while still delivering a normal response.
        """
        try:
            async with asyncio.timeout_at(deadline):
                evaluation = await evaluate(
                    self._watcher,
                    request,
                    response,
                    conversation_id=exchange.conversation_id,
                    user_agent=exchange.user_agent,
                )
        except UnsupportedExchange as error:
            return _Refusal(status=403, reason="The gateway cannot verify this response", detail={"check": str(error)})
        except WatcherAPIError as error:
            # A rejected exchange will not recover by retrying it unchanged.
            permanent = 400 <= error.status_code < 500 and error.status_code not in (408, 429)
            return _Refusal(
                status=403 if permanent else 503,
                reason="Watcher did not accept this exchange",
                detail={"watcher_status": error.status_code},
            )
        except Exception as error:
            return _Refusal(status=503, reason="Watcher is unavailable", detail={"error_type": type(error).__name__})
        if not evaluation.verified:
            return _Refusal(status=403, reason="Watcher's decisions do not match this response")
        return evaluation


def _log_denials(exchange: _Exchange, evaluation: Evaluation) -> None:
    logger.info(
        "tool_calls_withheld",
        conversation_id=exchange.conversation_id,
        denied=len(evaluation.denials),
        escalated=sum(denial.is_escalation for denial in evaluation.denials),
    )


async def _check_ingestion(watcher: AsyncWatcherClient) -> None:
    permission = await watcher.check_permissions(["sessions:ingest"])
    if permission.granted is not True or permission.missing:
        raise PermissionError("Watcher credential requires sessions:ingest")


async def serve(address: str, api_url: str, api_key: str | None, client_key: str | None, ready: asyncio.Event) -> None:
    """Check the credential, then serve agentgateway until cancelled; ``ready`` is set once listening.

    ``api_key`` may be None only for a local development Watcher server that
    accepts unauthenticated requests.
    """
    async with AsyncWatcherClient(api_url, api_key=api_key) as watcher:
        await _check_ingestion(watcher)
        server = grpc.aio.server(
            options=[
                ("grpc.max_receive_message_length", _GRPC_MESSAGE_LIMIT),
                ("grpc.max_send_message_length", _GRPC_MESSAGE_LIMIT),
            ]
        )
        ext_proc_grpc.add_ExternalProcessorServicer_to_server(WatcherProcessor(watcher, client_key), server)
        server.add_insecure_port(address)
        await server.start()
        typer.echo(f"Watcher external processor listening on {address}", err=True)
        ready.set()
        try:
            await server.wait_for_termination()
        finally:
            await server.stop(grace=5)


app = typer.Typer(invoke_without_command=True, no_args_is_help=True, pretty_exceptions_enable=False)


@app.command("serve")
def serve_command(
    address: str = typer.Option(
        "127.0.0.1:50051", help="gRPC listen address for agentgateway, such as 127.0.0.1:50051 or unix:/path/to.sock."
    ),
    allow_unauthenticated_clients: bool = typer.Option(
        False, help="Skip the gateway key check; only when an agentgateway policy already authenticates clients."
    ),
) -> None:
    """Serve the external processor; reads WATCHER_BASE_URL, WATCHER_API_KEY and GATEWAY_API_KEY."""
    api_url = os.environ.get("WATCHER_BASE_URL")
    api_key = os.environ.get("WATCHER_API_KEY")
    if not api_url or not api_key:
        raise typer.BadParameter("Set WATCHER_BASE_URL and WATCHER_API_KEY")
    client_key = None if allow_unauthenticated_clients else os.environ.get("GATEWAY_API_KEY") or None
    if client_key is None and not allow_unauthenticated_clients:
        # agentgateway injects the provider key, so an open gateway spends the operator's account.
        raise typer.BadParameter("Set GATEWAY_API_KEY, or pass --allow-unauthenticated-clients")
    asyncio.run(serve(address, api_url, api_key, client_key, asyncio.Event()))


@app.command("help", hidden=True)
def help_command(context: typer.Context) -> None:
    """Display processor command help."""
    typer.echo(context.parent.get_help() if context.parent else context.get_help())


def main() -> None:
    """Run the processor CLI; agentgateway remains the client endpoint."""
    app()


if __name__ == "__main__":
    main()
