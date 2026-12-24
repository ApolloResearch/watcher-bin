from http import HTTPStatus
from typing import Any

import httpx

from ... import errors
from ...client import AuthenticatedClient, Client
from ...models.agent_inventory_model_user_list_response import (
    AgentInventoryModelUserListResponse,
)
from ...models.http_validation_error import HTTPValidationError
from ...types import UNSET, Response, Unset


def _get_kwargs(
    *,
    model_id: str,
    limit: int | Unset = 50,
    offset: int | Unset = 0,
) -> dict[str, Any]:

    params: dict[str, Any] = {}

    params["model_id"] = model_id

    params["limit"] = limit

    params["offset"] = offset

    params = {k: v for k, v in params.items() if v is not UNSET and v is not None}

    _kwargs: dict[str, Any] = {
        "method": "get",
        "url": "/v1/agent-inventory/models/users",
        "params": params,
    }

    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> AgentInventoryModelUserListResponse | HTTPValidationError | None:
    if response.status_code == 200:
        response_200 = AgentInventoryModelUserListResponse.from_dict(response.json())

        return response_200

    if response.status_code == 422:
        response_422 = HTTPValidationError.from_dict(response.json())

        return response_422

    if client.raise_on_unexpected_status:
        raise errors.UnexpectedStatus(response.status_code, response.content)
    else:
        return None


def _build_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> Response[AgentInventoryModelUserListResponse | HTTPValidationError]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    *,
    client: AuthenticatedClient | Client,
    model_id: str,
    limit: int | Unset = 50,
    offset: int | Unset = 0,
) -> Response[AgentInventoryModelUserListResponse | HTTPValidationError]:
    """List Agent Inventory Model Users Endpoint

     List the people whose sessions named one model in the last 90 days, most recently seen first.

    Sessions that belong to no Watcher user are counted, not listed. Other people's email addresses are
    hidden
    unless you may read user emails. A model is named by its `model_id` rather than its name, which can
    carry your
    own deployment or routing labels and would otherwise be written to request logs. An unknown
    `model_id` lists
    nobody.

    Args:
        model_id (str): The model's `model_id` from `GET /v1/agent-inventory/models`.
        limit (int | Unset):  Default: 50.
        offset (int | Unset):  Default: 0.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[AgentInventoryModelUserListResponse | HTTPValidationError]
    """

    kwargs = _get_kwargs(
        model_id=model_id,
        limit=limit,
        offset=offset,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    *,
    client: AuthenticatedClient | Client,
    model_id: str,
    limit: int | Unset = 50,
    offset: int | Unset = 0,
) -> AgentInventoryModelUserListResponse | HTTPValidationError | None:
    """List Agent Inventory Model Users Endpoint

     List the people whose sessions named one model in the last 90 days, most recently seen first.

    Sessions that belong to no Watcher user are counted, not listed. Other people's email addresses are
    hidden
    unless you may read user emails. A model is named by its `model_id` rather than its name, which can
    carry your
    own deployment or routing labels and would otherwise be written to request logs. An unknown
    `model_id` lists
    nobody.

    Args:
        model_id (str): The model's `model_id` from `GET /v1/agent-inventory/models`.
        limit (int | Unset):  Default: 50.
        offset (int | Unset):  Default: 0.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        AgentInventoryModelUserListResponse | HTTPValidationError
    """

    return sync_detailed(
        client=client,
        model_id=model_id,
        limit=limit,
        offset=offset,
    ).parsed


async def asyncio_detailed(
    *,
    client: AuthenticatedClient | Client,
    model_id: str,
    limit: int | Unset = 50,
    offset: int | Unset = 0,
) -> Response[AgentInventoryModelUserListResponse | HTTPValidationError]:
    """List Agent Inventory Model Users Endpoint

     List the people whose sessions named one model in the last 90 days, most recently seen first.

    Sessions that belong to no Watcher user are counted, not listed. Other people's email addresses are
    hidden
    unless you may read user emails. A model is named by its `model_id` rather than its name, which can
    carry your
    own deployment or routing labels and would otherwise be written to request logs. An unknown
    `model_id` lists
    nobody.

    Args:
        model_id (str): The model's `model_id` from `GET /v1/agent-inventory/models`.
        limit (int | Unset):  Default: 50.
        offset (int | Unset):  Default: 0.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[AgentInventoryModelUserListResponse | HTTPValidationError]
    """

    kwargs = _get_kwargs(
        model_id=model_id,
        limit=limit,
        offset=offset,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    *,
    client: AuthenticatedClient | Client,
    model_id: str,
    limit: int | Unset = 50,
    offset: int | Unset = 0,
) -> AgentInventoryModelUserListResponse | HTTPValidationError | None:
    """List Agent Inventory Model Users Endpoint

     List the people whose sessions named one model in the last 90 days, most recently seen first.

    Sessions that belong to no Watcher user are counted, not listed. Other people's email addresses are
    hidden
    unless you may read user emails. A model is named by its `model_id` rather than its name, which can
    carry your
    own deployment or routing labels and would otherwise be written to request logs. An unknown
    `model_id` lists
    nobody.

    Args:
        model_id (str): The model's `model_id` from `GET /v1/agent-inventory/models`.
        limit (int | Unset):  Default: 50.
        offset (int | Unset):  Default: 0.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        AgentInventoryModelUserListResponse | HTTPValidationError
    """

    return (
        await asyncio_detailed(
            client=client,
            model_id=model_id,
            limit=limit,
            offset=offset,
        )
    ).parsed
