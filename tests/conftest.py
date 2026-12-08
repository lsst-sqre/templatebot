"""Test fixtures for unfurlbot tests."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx2
import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from faststream_fastapi import FastStreamAPI
from httpx2 import AsyncClient

from templatebot import main


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Let every test leave routes of the pytest-httpx2 mock uncalled.

    Unlike ``respx_mock``, ``httpx2_mock`` fails a test at teardown if any
    route was registered but not called. The Docverse, Gafaelfawr and LTD
    Keeper mock helpers each register every route of the creation flow they
    mock, and the tests of failed creations stop partway through that flow,
    so they never call the routes that come after the failure.
    """
    for item in items:
        item.add_marker(pytest.mark.httpx2(assert_all_called=False))


@pytest.fixture
def _no_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the retry helper's backoff instantaneous.

    Any test that drives a call through
    `~templatebot.storage.retry.retry_async` to exhaustion would otherwise
    wait out the real exponential backoff.
    """

    async def fake_sleep(delay: float) -> None:
        return

    monkeypatch.setattr("templatebot.storage.retry._sleep", fake_sleep)


@pytest.fixture
def _cookiecutter_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep real cookiecutter renders out of the user's home directory.

    Cookiecutter reads ``~/.cookiecutterrc`` and writes a replay file under
    ``~/.cookiecutter_replay`` on every render. Any test that renders a
    template for real points both at its own temporary directory instead.
    """
    config_path = tmp_path / "cookiecutterrc.yaml"
    # JSON is valid YAML, and json.dumps quotes the paths safely.
    config_path.write_text(
        json.dumps(
            {
                "cookiecutters_dir": str(tmp_path / "cookiecutters"),
                "replay_dir": str(tmp_path / "cookiecutter_replay"),
            }
        )
    )
    monkeypatch.setenv("COOKIECUTTER_CONFIG", str(config_path))


@pytest_asyncio.fixture
async def app() -> AsyncIterator[FastStreamAPI]:
    """Return a configured test application.

    Wraps the application in a lifespan manager so that startup and shutdown
    events are sent during test execution. This also starts and stops the
    Kafka broker, inside the app's own lifespan.
    """
    async with LifespanManager(main.app):
        yield main.app


@pytest_asyncio.fixture
async def client(app: FastStreamAPI) -> AsyncIterator[AsyncClient]:
    """Return an ``httpx2.AsyncClient`` configured to talk to the test app."""
    transport = httpx2.ASGITransport(app=app)
    async with AsyncClient(
        transport=transport, base_url="https://example.com/"
    ) as client:
        yield client
