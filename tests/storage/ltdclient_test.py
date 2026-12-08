"""Tests for the LSST the Docs API client."""

from __future__ import annotations

import httpx2
import pytest
import structlog
from pydantic import SecretStr

from templatebot.storage.ltdclient import LtdClient


@pytest.mark.asyncio
async def test_get_token_uses_shared_client_timeout() -> None:
    """``get_token`` inherits the shared client's timeout rather than
    setting its own.
    """
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, json={"token": "ltd-token"})

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler),
        timeout=httpx2.Timeout(30.0, connect=10.0),
    ) as http_client:
        client = LtdClient(
            username="user",
            password=SecretStr("password"),
            http_client=http_client,
            logger=structlog.get_logger(__name__),
        )
        token = await client.get_token()

        assert token == "ltd-token"
        assert len(requests) == 1
        assert (
            requests[0].extensions["timeout"] == http_client.timeout.as_dict()
        )
