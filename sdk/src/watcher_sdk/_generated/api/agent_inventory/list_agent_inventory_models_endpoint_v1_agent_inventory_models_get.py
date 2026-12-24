from http import HTTPStatus
from typing import Any

import httpx

from ... import errors
from ...client import AuthenticatedClient, Client
from ...models.agent_inventory_model_list_response import (
    AgentInventoryModelListResponse,
)
from ...types import Response


def _get_kwargs() -> dict[str, Any]:

    _kwargs: dict[str, Any] = {
        "method": "get",
        "url": "/v1/agent-inventory/models",
    }

    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> AgentInventoryModelListResponse | None:
    if response.status_code == 200:
        response_200 = AgentInventoryModelListResponse.from_dict(response.json())

        return response_200

    if client.raise_on_unexpected_status:
        raise errors.UnexpectedStatus(response.status_code, response.content)
    else:
        return None


def _build_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> Response[AgentInventoryModelListResponse]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    *,
    client: AuthenticatedClient | Client,
) -> Response[AgentInventoryModelListResponse]:
    """List Agent Inventory Models Endpoint

     List the models your organization's sessions named in the last 90 days, most widely used first.

    Counts only; no names or email addresses. A model is listed when an assistant message in a session
    recorded
    it, whichever way the session reached Watcher. Model names show what the agent or the API response
    reported,
    not which endpoint served the request, so they cannot reveal every provider: a model reached through
    a
    third-party router can carry the same name as one served by its own vendor.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[AgentInventoryModelListResponse]
    """

    kwargs = _get_kwargs()

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    *,
    client: AuthenticatedClient | Client,
) -> AgentInventoryModelListResponse | None:
    """List Agent Inventory Models Endpoint

     List the models your organization's sessions named in the last 90 days, most widely used first.

    Counts only; no names or email addresses. A model is listed when an assistant message in a session
    recorded
    it, whichever way the session reached Watcher. Model names show what the agent or the API response
    reported,
    not which endpoint served the request, so they cannot reveal every provider: a model reached through
    a
    third-party router can carry the same name as one served by its own vendor.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        AgentInventoryModelListResponse
    """

    return sync_detailed(
        client=client,
    ).parsed


async def asyncio_detailed(
    *,
    client: AuthenticatedClient | Client,
) -> Response[AgentInventoryModelListResponse]:
    """List Agent Inventory Models Endpoint

     List the models your organization's sessions named in the last 90 days, most widely used first.

    Counts only; no names or email addresses. A model is listed when an assistant message in a session
    recorded
    it, whichever way the session reached Watcher. Model names show what the agent or the API response
    reported,
    not which endpoint served the request, so they cannot reveal every provider: a model reached through
    a
    third-party router can carry the same name as one served by its own vendor.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[AgentInventoryModelListResponse]
    """

    kwargs = _get_kwargs()

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    *,
    client: AuthenticatedClient | Client,
) -> AgentInventoryModelListResponse | None:
    """List Agent Inventory Models Endpoint

     List the models your organization's sessions named in the last 90 days, most widely used first.

    Counts only; no names or email addresses. A model is listed when an assistant message in a session
    recorded
    it, whichever way the session reached Watcher. Model names show what the agent or the API response
    reported,
    not which endpoint served the request, so they cannot reveal every provider: a model reached through
    a
    third-party router can carry the same name as one served by its own vendor.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        AgentInventoryModelListResponse
    """

    return (
        await asyncio_detailed(
            client=client,
        )
    ).parsed
