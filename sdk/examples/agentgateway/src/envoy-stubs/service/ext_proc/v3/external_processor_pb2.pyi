from collections.abc import Iterable, MutableSequence

from envoy.config.core.v3.base_pb2 import HeaderMap, HeaderValueOption
from envoy.extensions.filters.http.ext_proc.v3.processing_mode_pb2 import ProcessingMode
from envoy.type.v3.http_status_pb2 import HttpStatus
from google.protobuf.message import Message

class HttpHeaders(Message):
    headers: HeaderMap
    end_of_stream: bool
    def __init__(self, *, headers: HeaderMap | None = ..., end_of_stream: bool = ...) -> None: ...

class HttpBody(Message):
    body: bytes
    end_of_stream: bool
    def __init__(self, *, body: bytes = ..., end_of_stream: bool = ...) -> None: ...

class HttpTrailers(Message):
    trailers: HeaderMap
    def __init__(self, *, trailers: HeaderMap | None = ...) -> None: ...

class ProcessingRequest(Message):
    request_headers: HttpHeaders
    response_headers: HttpHeaders
    request_body: HttpBody
    response_body: HttpBody
    request_trailers: HttpTrailers
    response_trailers: HttpTrailers
    def __init__(
        self,
        *,
        request_headers: HttpHeaders | None = ...,
        response_headers: HttpHeaders | None = ...,
        request_body: HttpBody | None = ...,
        response_body: HttpBody | None = ...,
        request_trailers: HttpTrailers | None = ...,
        response_trailers: HttpTrailers | None = ...,
    ) -> None: ...

class HeaderMutation(Message):
    set_headers: MutableSequence[HeaderValueOption]
    remove_headers: MutableSequence[str]
    def __init__(
        self, *, set_headers: Iterable[HeaderValueOption] | None = ..., remove_headers: Iterable[str] | None = ...
    ) -> None: ...

class StreamedBodyResponse(Message):
    body: bytes
    end_of_stream: bool
    def __init__(self, *, body: bytes = ..., end_of_stream: bool = ...) -> None: ...

class BodyMutation(Message):
    body: bytes
    clear_body: bool
    streamed_response: StreamedBodyResponse
    def __init__(
        self, *, body: bytes = ..., clear_body: bool = ..., streamed_response: StreamedBodyResponse | None = ...
    ) -> None: ...

class CommonResponse(Message):
    header_mutation: HeaderMutation
    body_mutation: BodyMutation
    def __init__(
        self, *, header_mutation: HeaderMutation | None = ..., body_mutation: BodyMutation | None = ...
    ) -> None: ...

class HeadersResponse(Message):
    response: CommonResponse
    def __init__(self, *, response: CommonResponse | None = ...) -> None: ...

class BodyResponse(Message):
    response: CommonResponse
    def __init__(self, *, response: CommonResponse | None = ...) -> None: ...

class ImmediateResponse(Message):
    status: HttpStatus
    headers: HeaderMutation
    body: bytes
    def __init__(
        self, *, status: HttpStatus | None = ..., headers: HeaderMutation | None = ..., body: bytes = ...
    ) -> None: ...

class ProcessingResponse(Message):
    request_headers: HeadersResponse
    response_headers: HeadersResponse
    request_body: BodyResponse
    response_body: BodyResponse
    immediate_response: ImmediateResponse
    mode_override: ProcessingMode
    def __init__(
        self,
        *,
        request_headers: HeadersResponse | None = ...,
        response_headers: HeadersResponse | None = ...,
        request_body: BodyResponse | None = ...,
        response_body: BodyResponse | None = ...,
        immediate_response: ImmediateResponse | None = ...,
        mode_override: ProcessingMode | None = ...,
    ) -> None: ...
