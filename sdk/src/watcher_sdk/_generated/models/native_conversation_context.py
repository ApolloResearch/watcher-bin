from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Self, TypeVar, cast

from attrs import define as _attrs_define

from ..types import UNSET, Unset

if TYPE_CHECKING:
    from ..models.conversation_identity import ConversationIdentity


T = TypeVar("T", bound="NativeConversationContext")


@_attrs_define
class NativeConversationContext:
    """Interpret native spawning receipts within one explicitly selected conversation.

    ``conversation`` is the native identity before gateway account scoping.
    ``litellm_account_id`` is present only for LiteLLM's authenticated proxy mode.
    Callers must verify ``selected_conversation`` equals the authoritative capture
    identity. This context is neither a matching alias nor an authorization grant;
    custom-ID overrides omit it.

        Attributes:
            conversation (ConversationIdentity): One authoritative session-matching identity, without additional aliases.

                Native Codex IDs and Claude root IDs are normalized UUIDs. Claude children use
                the transcript uploader's ``subagent:[root_uuid, agent_id]`` encoding. Custom
                IDs belong to ``other`` and keep any integration namespace supplied by their
                adapter. The larger wire limit accommodates JSON-escaped child identifiers;
                individual native identifiers remain bounded at 1,024 characters.
            litellm_account_id (None | str | Unset):
    """

    conversation: ConversationIdentity
    litellm_account_id: None | str | Unset = UNSET

    def to_dict(self) -> dict[str, Any]:
        conversation = self.conversation.to_dict()

        litellm_account_id: None | str | Unset
        if isinstance(self.litellm_account_id, Unset):
            litellm_account_id = UNSET
        else:
            litellm_account_id = self.litellm_account_id

        field_dict: dict[str, Any] = {}

        field_dict.update(
            {
                "conversation": conversation,
            }
        )
        if litellm_account_id is not UNSET:
            field_dict["litellm_account_id"] = litellm_account_id

        return field_dict

    @classmethod
    def from_dict(cls, src_dict: Mapping[str, Any]) -> Self:
        from ..models.conversation_identity import ConversationIdentity

        d = dict(src_dict)
        conversation = ConversationIdentity.from_dict(d.pop("conversation"))

        def _parse_litellm_account_id(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        litellm_account_id = _parse_litellm_account_id(
            d.pop("litellm_account_id", UNSET)
        )

        native_conversation_context = cls(
            conversation=conversation,
            litellm_account_id=litellm_account_id,
        )

        return native_conversation_context
