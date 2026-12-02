from collections.abc import AsyncIterator, Iterable

import grpc
from envoy.service.ext_proc.v3.external_processor_pb2 import ProcessingRequest, ProcessingResponse

class ExternalProcessorStub:
    def __init__(self, channel: grpc.aio.Channel) -> None: ...
    def Process(  # noqa: N802
        self, request_iterator: Iterable[ProcessingRequest]
    ) -> AsyncIterator[ProcessingResponse]: ...

class ExternalProcessorServicer:
    def Process(self, request_iterator, context): ...  # noqa: N802

def add_ExternalProcessorServicer_to_server(servicer: ExternalProcessorServicer, server: grpc.aio.Server) -> None: ...  # noqa: N802
