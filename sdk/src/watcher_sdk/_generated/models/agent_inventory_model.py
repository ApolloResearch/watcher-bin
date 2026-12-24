from __future__ import annotations

import datetime
from collections.abc import Mapping
from typing import Any, Self, TypeVar, cast

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..models.agent_inventory_model_delivery_type_0 import (
    AgentInventoryModelDeliveryType0,
)

T = TypeVar("T", bound="AgentInventoryModel")


@_attrs_define
class AgentInventoryModel:
    """One model named by the organization's sessions in the last 90 days.

    A session names a model when one of its assistant messages records it; messages with no model name add
    nothing.

        Attributes:
            model (str): The model name as the session transcripts recorded it, with the prefix Watcher adds for the
                delivery path (for example `anthropic/claude-sonnet-4-5`, `openai/gpt-5`, `bedrock/<model ID>` or a provider's
                own `vendor/model` name), cut to 256 characters. Names come from the agent or the API response, not from the
                endpoint that served the request, so they cannot show every provider: a model reached through a third-party
                router can carry the same name as one served by its own vendor.
            model_id (str): Names this model in `GET /v1/agent-inventory/models/users`, so the name never travels in a URL.
            people (int): Watcher users with at least one session that named the model.
            sessions (int): Sessions that named the model, including sessions that belong to no user.
            unattributed_sessions (int): Of `sessions`, those that belong to no Watcher user, such as gateway traffic that
                named nobody.
            last_seen_at (datetime.datetime): The newest message that named the model.
            agents (list[str]): The agent platforms of those sessions, sorted.
            delivery (AgentInventoryModelDeliveryType0 | None): How those sessions reached Watcher: `client` (the Watcher
                client on the person's machine), `gateway` (a gateway hook, the SDK or another API caller), `both`, or null when
                the sessions recorded no path.
    """

    model: str
    model_id: str
    people: int
    sessions: int
    unattributed_sessions: int
    last_seen_at: datetime.datetime
    agents: list[str]
    delivery: AgentInventoryModelDeliveryType0 | None
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        model = self.model

        model_id = self.model_id

        people = self.people

        sessions = self.sessions

        unattributed_sessions = self.unattributed_sessions

        last_seen_at = self.last_seen_at.isoformat()

        agents = self.agents

        delivery: None | str
        if isinstance(self.delivery, AgentInventoryModelDeliveryType0):
            delivery = self.delivery.value
        else:
            delivery = self.delivery

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "model": model,
                "model_id": model_id,
                "people": people,
                "sessions": sessions,
                "unattributed_sessions": unattributed_sessions,
                "last_seen_at": last_seen_at,
                "agents": agents,
                "delivery": delivery,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls, src_dict: Mapping[str, Any]) -> Self:
        d = dict(src_dict)
        model = d.pop("model")

        model_id = d.pop("model_id")

        people = d.pop("people")

        sessions = d.pop("sessions")

        unattributed_sessions = d.pop("unattributed_sessions")

        last_seen_at = datetime.datetime.fromisoformat(d.pop("last_seen_at"))

        agents = cast(list[str], d.pop("agents"))

        def _parse_delivery(data: object) -> AgentInventoryModelDeliveryType0 | None:
            if data is None:
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                delivery_type_0 = AgentInventoryModelDeliveryType0(data)

                return delivery_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(AgentInventoryModelDeliveryType0 | None, data)

        delivery = _parse_delivery(d.pop("delivery"))

        agent_inventory_model = cls(
            model=model,
            model_id=model_id,
            people=people,
            sessions=sessions,
            unattributed_sessions=unattributed_sessions,
            last_seen_at=last_seen_at,
            agents=agents,
            delivery=delivery,
        )

        agent_inventory_model.additional_properties = d
        return agent_inventory_model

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
