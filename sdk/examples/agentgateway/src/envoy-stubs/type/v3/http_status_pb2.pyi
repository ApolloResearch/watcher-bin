from google.protobuf.message import Message

class HttpStatus(Message):
    code: int
    def __init__(self, *, code: int = ...) -> None: ...
