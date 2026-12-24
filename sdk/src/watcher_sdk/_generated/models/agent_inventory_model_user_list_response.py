from __future__ import annotations

import datetime
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Self, TypeVar, cast

from attrs import define as _attrs_define
from attrs import field as _attrs_field

if TYPE_CHECKING:
    from ..models.agent_inventory_model_user import AgentInventoryModelUser


T = TypeVar("T", bound="AgentInventoryModelUserListResponse")


@_attrs_define
class AgentInventoryModelUserListResponse:
    """A page of the people whose sessions named one model in the last 90 days, most recently seen first.

    Attributes:
        model (None | str): The model `model_id` names; null when no session in the last 90 days named it.
        model_id (str): The model's identifier, as requested.
        since (datetime.date): The first UTC date counted.
        users (list[AgentInventoryModelUser]):
        unattributed_sessions (int): Sessions that named the model but belong to no Watcher user; they are not in
            `users`.
        total (int):
        limit (int):
        offset (int):
    """

    model: None | str
    model_id: str
    since: datetime.date
    users: list[AgentInventoryModelUser]
    unattributed_sessions: int
    total: int
    limit: int
    offset: int
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        model: None | str
        model = self.model

        model_id = self.model_id

        since = self.since.isoformat()

        users = []
        for users_item_data in self.users:
            users_item = users_item_data.to_dict()
            users.append(users_item)

        unattributed_sessions = self.unattributed_sessions

        total = self.total

        limit = self.limit

        offset = self.offset

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "model": model,
                "model_id": model_id,
                "since": since,
                "users": users,
                "unattributed_sessions": unattributed_sessions,
                "total": total,
                "limit": limit,
                "offset": offset,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls, src_dict: Mapping[str, Any]) -> Self:
        from ..models.agent_inventory_model_user import AgentInventoryModelUser

        d = dict(src_dict)

        def _parse_model(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        model = _parse_model(d.pop("model"))

        model_id = d.pop("model_id")

        since = datetime.date.fromisoformat(d.pop("since"))

        users = []
        _users = d.pop("users")
        for users_item_data in _users:
            users_item = AgentInventoryModelUser.from_dict(users_item_data)

            users.append(users_item)

        unattributed_sessions = d.pop("unattributed_sessions")

        total = d.pop("total")

        limit = d.pop("limit")

        offset = d.pop("offset")

        agent_inventory_model_user_list_response = cls(
            model=model,
            model_id=model_id,
            since=since,
            users=users,
            unattributed_sessions=unattributed_sessions,
            total=total,
            limit=limit,
            offset=offset,
        )

        agent_inventory_model_user_list_response.additional_properties = d
        return agent_inventory_model_user_list_response

    @property
    def additional_keys(self) -> list[str]:
        return list(self.additional_properties.keys())

    def __getitem__(self, key: str) -> Any:
        return self.additional_properties[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.additional_properties[key] = value

    def __delitem__(self, key: str) -> None:
        del self.additional_properties[key]

    def __contains__(self, key: str) -> bool:
        return key in self.additional_properties
