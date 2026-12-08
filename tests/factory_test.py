"""Tests for the process context and factory."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
import structlog
from pydantic import SecretStr
from rubin.repertoire import DiscoveryClient

from templatebot.config import config
from templatebot.factory import Factory, ProcessContext
from templatebot.storage.docverseclient import DocverseClient
from templatebot.storage.gafaelfawrclient import GafaelfawrClient
from tests.support.docverse import REPERTOIRE_URL


@pytest.mark.asyncio
async def test_shared_client_default_timeout() -> None:
    context = await ProcessContext.create()
    try:
        timeout = context.http_client.timeout
        assert timeout.connect == 10.0
        assert timeout.read == 30.0
        assert timeout.write == 30.0
        assert timeout.pool == 30.0
    finally:
        await context.aclose()


@pytest.mark.asyncio
async def test_shared_client_configured_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "http_timeout", 45.5)
    context = await ProcessContext.create()
    try:
        timeout = context.http_client.timeout
        assert timeout.read == 45.5
        assert timeout.write == 45.5
        assert timeout.pool == 45.5
        assert timeout.connect == 10.0
    finally:
        await context.aclose()


@pytest_asyncio.fixture
async def factory() -> AsyncIterator[Factory]:
    """Return a factory backed by a real (unused) process context."""
    context = await ProcessContext.create()
    try:
        yield Factory(
            logger=structlog.get_logger("templatebot"),
            process_context=context,
        )
    finally:
        await context.aclose()


@pytest.mark.asyncio
async def test_no_alert_client_without_a_webhook(factory: Factory) -> None:
    """Operator alerting is opt-in, so an unset webhook disables it."""
    assert config.slack_alert_webhook is None
    assert factory.create_slack_alert_client() is None


@pytest.mark.asyncio
async def test_alert_client_from_configured_webhook(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        config,
        "slack_alert_webhook",
        SecretStr("https://hooks.slack.com/services/T000/B000/xxx"),
    )
    client = factory.create_slack_alert_client()
    assert client is not None


@pytest.mark.asyncio
async def test_view_service_gets_the_alert_client(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The view submission service is where alerts are raised, so it must be
    handed the client the factory builds.
    """
    assert factory.create_slack_view_service()._slack_alert_client is None

    monkeypatch.setattr(
        config,
        "slack_alert_webhook",
        SecretStr("https://hooks.slack.com/services/T000/B000/xxx"),
    )
    assert factory.create_slack_view_service()._slack_alert_client is not None


@pytest.mark.asyncio
async def test_template_service_gets_the_alert_client(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The template service alerts operators about a technote number it
    skips because its Docverse slug is taken, so it gets the alert client
    too, including through the view submission service.
    """
    assert factory.create_template_service()._slack_alert_client is None

    monkeypatch.setattr(
        config,
        "slack_alert_webhook",
        SecretStr("https://hooks.slack.com/services/T000/B000/xxx"),
    )
    assert factory.create_template_service()._slack_alert_client is not None
    view_service = factory.create_slack_view_service()
    assert view_service._template_service._slack_alert_client is not None


@pytest.mark.asyncio
async def test_no_discovery_without_repertoire_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Service discovery is optional: without ``REPERTOIRE_BASE_URL`` the
    process context starts without a discovery client.
    """
    monkeypatch.delenv("REPERTOIRE_BASE_URL", raising=False)
    context = await ProcessContext.create()
    try:
        assert context.discovery_client is None
    finally:
        await context.aclose()


@pytest.mark.asyncio
async def test_discovery_from_repertoire_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("REPERTOIRE_BASE_URL", REPERTOIRE_URL)
    context = await ProcessContext.create()
    try:
        assert isinstance(context.discovery_client, DiscoveryClient)
    finally:
        await context.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "base_url"),
    [
        pytest.param(None, REPERTOIRE_URL, id="no-token"),
        pytest.param("gt-token", None, id="no-discovery"),
        pytest.param(None, None, id="neither"),
    ],
)
async def test_no_docverse_client_without_token_and_discovery(
    token: str | None,
    base_url: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Docverse registration needs both the Gafaelfawr token and service
    discovery. Without either, the template service has no Docverse or
    Gafaelfawr client and Docverse-annotated templates fail in preflight.
    """
    if base_url is None:
        monkeypatch.delenv("REPERTOIRE_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("REPERTOIRE_BASE_URL", base_url)
    monkeypatch.setattr(
        config,
        "gafaelfawr_token",
        SecretStr(token) if token is not None else None,
    )
    context = await ProcessContext.create()
    try:
        factory = Factory(
            logger=structlog.get_logger("templatebot"),
            process_context=context,
        )
        assert factory.create_docverse_client() is None
        assert factory.create_gafaelfawr_client() is None
        service = factory.create_template_service()
        assert service._docverse_client is None
        assert service._gafaelfawr_client is None
    finally:
        await context.aclose()


@pytest.mark.asyncio
async def test_docverse_client_with_token_and_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("REPERTOIRE_BASE_URL", REPERTOIRE_URL)
    monkeypatch.setattr(config, "gafaelfawr_token", SecretStr("gt-token"))
    context = await ProcessContext.create()
    try:
        factory = Factory(
            logger=structlog.get_logger("templatebot"),
            process_context=context,
        )
        assert isinstance(factory.create_docverse_client(), DocverseClient)
        assert isinstance(factory.create_gafaelfawr_client(), GafaelfawrClient)
        service = factory.create_template_service()
        assert isinstance(service._docverse_client, DocverseClient)
        assert isinstance(service._gafaelfawr_client, GafaelfawrClient)
    finally:
        await context.aclose()
