from collections.abc import Iterable, MutableSequence

from google.protobuf.message import Message

class HeaderValue(Message):
    key: str
    value: str
    raw_value: bytes
    def __init__(self, *, key: str = ..., value: str = ..., raw_value: bytes = ...) -> None: ...

class HeaderValueOption(Message):
    header: HeaderValue
    def __init__(self, *, header: HeaderValue | None = ...) -> None: ...

class HeaderMap(Message):
    headers: MutableSequence[HeaderValue]
    def __init__(self, *, headers: Iterable[HeaderValue] | None = ...) -> None: ...
