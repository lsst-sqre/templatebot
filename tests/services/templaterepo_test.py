"""Tests for the template repository service."""

from __future__ import annotations

import json
from typing import cast

import httpx
import httpx2
import pytest
import respx
import structlog
from pydantic import SecretStr
from templatekit.repo import Repo

from templatebot.services.templaterepo import TemplateRepoService
from templatebot.storage.repo import RepoManager
from templatebot.storage.slack import SlackWebApiClient
from tests.support.templaterepo import (
    TEMPLATE_REPO_REFS,
    TEMPLATES_DIR,
    RecordingRepoManager,
    configure_template_repo_ref,
)

CHAT_POST_MESSAGE_URL = "https://slack.com/api/chat.postMessage"

CHANNEL_ID = "C12345678"

USER_ID = "U12345678"


def make_service(
    http_client: httpx2.AsyncClient, repo_manager: RecordingRepoManager
) -> TemplateRepoService:
    """Build a `TemplateRepoService` that posts to Slack through
    ``http_client`` and reads templates from ``repo_manager``.
    """
    logger = structlog.get_logger("templatebot")
    return TemplateRepoService(
        repo_manager=cast("RepoManager", repo_manager),
        logger=logger,
        slack_client=SlackWebApiClient(
            http_client=http_client,
            token=SecretStr("xoxb-testing-123"),
            logger=logger,
        ),
    )


def menu_values(request: httpx.Request) -> set[str]:
    """Return the template names a posted template menu offers."""
    block = json.loads(request.content)["blocks"][0]
    return {
        option["value"]
        for group in block["accessory"]["option_groups"]
        for option in group["options"]
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured_ref", "expected_ref"), TEMPLATE_REPO_REFS
)
async def test_file_template_menu_lists_templates_from_configured_ref(
    configured_ref: str | None,
    expected_ref: str,
    monkeypatch: pytest.MonkeyPatch,
    httpx2_mock: respx.MockRouter,
) -> None:
    configure_template_repo_ref(monkeypatch, configured_ref)
    route = httpx2_mock.post(CHAT_POST_MESSAGE_URL).respond(json={"ok": True})
    repo_manager = RecordingRepoManager()

    async with httpx2.AsyncClient() as http_client:
        service = make_service(http_client, repo_manager)
        await service.handle_file_template_selection(
            user_id=USER_ID, channel_id=CHANNEL_ID, parent_ts=None
        )

    assert repo_manager.gitrefs == [expected_ref]
    repo = Repo(str(TEMPLATES_DIR))
    assert menu_values(route.calls.last.request) == {
        template.name for template in repo.iter_file_templates()
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured_ref", "expected_ref"), TEMPLATE_REPO_REFS
)
async def test_project_template_menu_lists_templates_from_configured_ref(
    configured_ref: str | None,
    expected_ref: str,
    monkeypatch: pytest.MonkeyPatch,
    httpx2_mock: respx.MockRouter,
) -> None:
    configure_template_repo_ref(monkeypatch, configured_ref)
    route = httpx2_mock.post(CHAT_POST_MESSAGE_URL).respond(json={"ok": True})
    repo_manager = RecordingRepoManager()

    async with httpx2.AsyncClient() as http_client:
        service = make_service(http_client, repo_manager)
        await service.handle_project_template_selection(
            user_id=USER_ID, channel_id=CHANNEL_ID, parent_ts=None
        )

    assert repo_manager.gitrefs == [expected_ref]
    repo = Repo(str(TEMPLATES_DIR))
    assert menu_values(route.calls.last.request) == {
        template.name for template in repo.iter_project_templates()
    }
