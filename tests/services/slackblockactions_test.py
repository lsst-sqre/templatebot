"""Tests for the Slack block actions service."""

from __future__ import annotations

import json
from typing import cast

import httpx2
import pytest
import respx
import structlog
from pydantic import SecretStr
from rubin.squarebot.models.kafka import SquarebotSlackBlockActionsValue
from rubin.squarebot.models.slack import (
    SlackBlockActionsMessage,
    SlackBlockActionsMessageContainer,
    SlackChannel,
    SlackPlainTextObject,
    SlackStaticSelectAction,
    SlackStaticSelectActionSelectedOption,
    SlackTeam,
    SlackUser,
)

from templatebot.constants import (
    SELECT_FILE_TEMPLATE_ACTION,
    SELECT_PROJECT_TEMPLATE_ACTION,
)
from templatebot.services.slackblockactions import SlackBlockActionsService
from templatebot.storage.repo import RepoManager
from templatebot.storage.slack import SlackWebApiClient
from templatebot.storage.slack.variablesmodal import (
    TemplateVariablesModalMetadata,
)
from tests.services.template_test import (
    CHANNEL_ID,
    MESSAGE_TS,
    OK,
    FakeGitHubClient,
)
from tests.services.template_test import make_service as make_template_service
from tests.support.templaterepo import (
    TEMPLATE_REPO_REFS,
    RecordingRepoManager,
    configure_template_repo_ref,
)

VIEWS_OPEN_URL = "https://slack.com/api/views.open"

TEAM_ID = "T12345678"

USER_ID = "U87654321"

TRIGGER_ID = "1234567890.123456789.abcdef"


def make_payload(
    *, action_id: str, template_name: str
) -> SquarebotSlackBlockActionsValue:
    """Build the block actions payload for selecting a template from one of
    the template menus.
    """
    return SquarebotSlackBlockActionsValue(
        type="block_actions",
        trigger_id=TRIGGER_ID,
        api_app_id="A12345678",
        user=SlackUser(id=USER_ID, username="someone", team_id=TEAM_ID),
        team=SlackTeam(id=TEAM_ID, domain="example"),
        channel=SlackChannel(id=CHANNEL_ID, name="templatebot"),
        container=SlackBlockActionsMessageContainer(
            type="message",
            message_ts=MESSAGE_TS,
            channel_id=CHANNEL_ID,
            is_ephemeral=False,
        ),
        message=SlackBlockActionsMessage(type="message", ts=MESSAGE_TS),
        actions=[
            SlackStaticSelectAction(
                type="static_select",
                action_id=action_id,
                block_id="template-menu",
                action_ts="1234567891.000000",
                selected_option=SlackStaticSelectActionSelectedOption(
                    text=SlackPlainTextObject(text=template_name),
                    value=template_name,
                ),
            )
        ],
        slack_interaction="{}",
    )


async def select_template(
    httpx2_mock: respx.MockRouter,
    *,
    action_id: str,
    template_name: str,
    repo_manager: RecordingRepoManager,
) -> TemplateVariablesModalMetadata:
    """Select a template from a template menu, returning the private
    metadata of the modal that opens for it.
    """
    route = httpx2_mock.post(VIEWS_OPEN_URL).respond(json=OK)
    async with httpx2.AsyncClient() as http_client:
        logger = structlog.get_logger("templatebot")
        service = SlackBlockActionsService(
            logger=logger,
            slack_client=SlackWebApiClient(
                http_client=http_client,
                token=SecretStr("xoxb-testing-123"),
                logger=logger,
            ),
            template_service=make_template_service(
                http_client, github_client=FakeGitHubClient()
            ),
            repo_manager=cast("RepoManager", repo_manager),
        )
        await service.handle_block_actions(
            make_payload(action_id=action_id, template_name=template_name)
        )
    view = json.loads(route.calls.last.request.content)["view"]
    return TemplateVariablesModalMetadata.model_validate_json(
        view["private_metadata"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured_ref", "expected_ref"), TEMPLATE_REPO_REFS
)
async def test_file_template_selection_uses_configured_ref(
    configured_ref: str | None,
    expected_ref: str,
    monkeypatch: pytest.MonkeyPatch,
    httpx2_mock: respx.MockRouter,
) -> None:
    """The modal's template comes from the configured ref, and the modal
    carries that ref on to the view submission.
    """
    configure_template_repo_ref(monkeypatch, configured_ref)
    repo_manager = RecordingRepoManager()

    metadata = await select_template(
        httpx2_mock,
        action_id=SELECT_FILE_TEMPLATE_ACTION,
        template_name="copyright",
        repo_manager=repo_manager,
    )

    assert repo_manager.gitrefs == [expected_ref]
    assert metadata.type == "file"
    assert metadata.template_name == "copyright"
    assert metadata.git_ref == expected_ref


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured_ref", "expected_ref"), TEMPLATE_REPO_REFS
)
async def test_project_template_selection_uses_configured_ref(
    configured_ref: str | None,
    expected_ref: str,
    monkeypatch: pytest.MonkeyPatch,
    httpx2_mock: respx.MockRouter,
) -> None:
    """The modal's template comes from the configured ref, and the modal
    carries that ref on to the view submission.
    """
    configure_template_repo_ref(monkeypatch, configured_ref)
    repo_manager = RecordingRepoManager()

    metadata = await select_template(
        httpx2_mock,
        action_id=SELECT_PROJECT_TEMPLATE_ACTION,
        template_name="safir_fastapi_app",
        repo_manager=repo_manager,
    )

    assert repo_manager.gitrefs == [expected_ref]
    assert metadata.type == "project"
    assert metadata.template_name == "safir_fastapi_app"
    assert metadata.git_ref == expected_ref
