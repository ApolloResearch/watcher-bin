# Type stubs for xds-protos

`xds-protos` ships generated `_pb2` modules without type information, so type
checkers cannot see their message classes. These stubs declare only the
messages, fields and gRPC helpers this example uses, and cover every `envoy`
module it imports; a new `envoy` import needs a matching stub here. They are not
packaged into the example's wheel.
