from typing import ClassVar

from google.protobuf.message import Message

class ProcessingMode(Message):
    NONE: ClassVar[int]
    STREAMED: ClassVar[int]
    BUFFERED: ClassVar[int]
    BUFFERED_PARTIAL: ClassVar[int]
    FULL_DUPLEX_STREAMED: ClassVar[int]
    response_body_mode: int
    def __init__(self, *, response_body_mode: int = ...) -> None: ...
