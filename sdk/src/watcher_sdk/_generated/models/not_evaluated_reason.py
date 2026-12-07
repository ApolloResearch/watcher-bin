from enum import StrEnum


class NotEvaluatedReason(StrEnum):
    SAVED_RULE = "saved_rule"
    SESSION_POLICY = "session_policy"
    UNREVIEWED_MCP_CALL = "unreviewed_mcp_call"

    def __str__(self) -> str:
        return str(self.value)
