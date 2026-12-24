from __future__ import annotations

import datetime
from collections.abc import Mapping
from typing import Any, Self, TypeVar, cast
from uuid import UUID

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..models.agent_inventory_model_user_delivery_type_0 import (
    AgentInventoryModelUserDeliveryType0,
)

T = TypeVar("T", bound="AgentInventoryModelUser")


@_attrs_define
class AgentInventoryModelUser:
    """One person whose sessions named a model in the last 90 days.

    Attributes:
        user_id (UUID):
        user_name (None | str):
        user_email (None | str): Hidden unless you may read other people's email addresses.
        sessions (int): Their sessions that named the model.
        last_seen_at (datetime.datetime): Their newest message that named the model.
        agents (list[str]): The agent platforms of those sessions, sorted.
        delivery (AgentInventoryModelUserDeliveryType0 | None): How those sessions reached Watcher: `client` (the
            Watcher client on the person's machine), `gateway` (a gateway hook, the SDK or another API caller), `both`, or
            null when the sessions recorded no path.
    """

    user_id: UUID
    user_name: None | str
    user_email: None | str
    sessions: int
    last_seen_at: datetime.datetime
    agents: list[str]
    delivery: AgentInventoryModelUserDeliveryType0 | None
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        user_id = str(self.user_id)

        user_name: None | str
        user_name = self.user_name

        user_email: None | str
        user_email = self.user_email

        sessions = self.sessions

        last_seen_at = self.last_seen_at.isoformat()

        agents = self.agents

        delivery: None | str
        if isinstance(self.delivery, AgentInventoryModelUserDeliveryType0):
            delivery = self.delivery.value
        else:
            delivery = self.delivery

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "user_id": user_id,
                "user_name": user_name,
                "user_email": user_email,
                "sessions": sessions,
                "last_seen_at": last_seen_at,
                "agents": agents,
                "delivery": delivery,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls, src_dict: Mapping[str, Any]) -> Self:
        d = dict(src_dict)
        user_id = UUID(d.pop("user_id"))

        def _parse_user_name(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        user_name = _parse_user_name(d.pop("user_name"))

        def _parse_user_email(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        user_email = _parse_user_email(d.pop("user_email"))

        sessions = d.pop("sessions")

        last_seen_at = datetime.datetime.fromisoformat(d.pop("last_seen_at"))

        agents = cast(list[str], d.pop("agents"))

        def _parse_delivery(
            data: object,
        ) -> AgentInventoryModelUserDeliveryType0 | None:
            if data is None:
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                delivery_type_0 = AgentInventoryModelUserDeliveryType0(data)

                return delivery_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(AgentInventoryModelUserDeliveryType0 | None, data)

        delivery = _parse_delivery(d.pop("delivery"))

        agent_inventory_model_user = cls(
            user_id=user_id,
            user_name=user_name,
            user_email=user_email,
            sessions=sessions,
            last_seen_at=last_seen_at,
            agents=agents,
            delivery=delivery,
        )

        agent_inventory_model_user.additional_properties = d
        return agent_inventory_model_user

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
