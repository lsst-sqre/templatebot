"""Tests for the Slack view submission service."""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NoReturn, cast

import httpx
import httpx2
import pytest
import respx
import structlog
from pydantic import HttpUrl, SecretStr
from rubin.squarebot.models.kafka import SquarebotSlackViewSubmissionValue
from rubin.squarebot.models.slack import SlackTeam, SlackUser
from structlog.testing import capture_logs
from templatekit.repo import BaseTemplate, FileTemplate, ProjectTemplate

from templatebot.constants import TEMPLATE_VARIABLES_MODAL_CALLBACK_ID
from templatebot.services.creationprogress import (
    CreationStep,
    ProjectCreationError,
)
from templatebot.services.docsregistration import (
    DocverseAdminRoleMissingError,
    DocverseNotConfiguredError,
    DocverseOrganizationUnavailableError,
    UnusableDocsProjectError,
)
from templatebot.services.slackview import SlackViewService
from templatebot.services.template import (
    NoFreeSerialNumberError,
    TemplateRenderError,
    TemplateService,
)
from templatebot.storage.authordb import AuthorServiceError
from templatebot.storage.docverseclient import DocverseApiError
from templatebot.storage.repo import RepoManager
from templatebot.storage.slack import SlackWebApiClient
from templatebot.storage.slack.variablesmodal import (
    TemplateVariablesModalMetadata,
)
from templatebot.templateannotation import TemplateAnnotationError
from tests.services.template_test import (
    ALERT_WEBHOOK_URL,
    CHANNEL_ID,
    CHAT_UPDATE_URL,
    DOCVERSE_DOCUMENT_MODAL_VALUES,
    DOCVERSE_DOCUMENT_SLUG,
    DOCVERSE_MODAL_VALUES,
    DOCVERSE_PROJECTS_URL,
    DOCVERSE_PUBLISHED_URL,
    DOCVERSE_REPO_URL,
    DOCVERSE_SLUG,
    GAFAELFAWR_PROVISION_URL,
    GAFAELFAWR_USERNAME,
    LTD_MODAL_VALUES,
    LTD_REPO_URL,
    MESSAGE_TS,
    MODAL_VALUES,
    OK,
    TEMPLATES_DIR,
    FakeGitClone,
    FakeGitHubClient,
    FakeRenderer,
    alert_fields,
    make_alert_client,
    make_service,
    mock_docverse,
    mock_docverse_preflight,
    mock_docverse_slug,
    mock_gafaelfawr,
    mock_ltd_keeper,
    safir_error,
    taken_docverse_project,
)

CHAT_POST_MESSAGE_URL = "https://slack.com/api/chat.postMessage"
AUTHOR_LOOKUP_URL = "https://roundtable.lsst.cloud/ook/authors/nobody"

TEAM_ID = "T12345678"
USER_ID = "U87654321"

TECHNOTE_MODAL_VALUES = {
    "title": "A test technote",
    "description": "Testing the failure path.",
    "Series": "test",
}

AUTHOR_MODAL_VALUES = TECHNOTE_MODAL_VALUES | {"author_id": "nobody"}


class FakeRepoManager:
    """Serve a single template by name without cloning anything."""

    def __init__(self, template: BaseTemplate) -> None:
        self._template = template

    def get_repo(self, gitref: str) -> dict[str, BaseTemplate]:
        return {self._template.name: self._template}


def make_metadata(
    *,
    template_name: str,
    template_type: Literal["file", "project"],
    trigger_channel_id: str | None = CHANNEL_ID,
    trigger_message_ts: str | None = MESSAGE_TS,
) -> TemplateVariablesModalMetadata:
    """Build the private metadata Slack round-trips through the modal."""
    return TemplateVariablesModalMetadata(
        type=template_type,
        template_name=template_name,
        git_ref="main",
        repo_url=HttpUrl("https://github.com/lsst/templates"),
        trigger_message_ts=trigger_message_ts,
        trigger_channel_id=trigger_channel_id,
    )


def make_payload(
    *,
    metadata: TemplateVariablesModalMetadata,
    modal_values: dict[str, str],
) -> SquarebotSlackViewSubmissionValue:
    """Build a view submission payload carrying the given modal values."""
    return SquarebotSlackViewSubmissionValue(
        type="view_submission",
        team=SlackTeam(id=TEAM_ID, domain="example"),
        user=SlackUser(id=USER_ID, username="someone", team_id=TEAM_ID),
        api_app_id="A12345678",
        view={
            "callback_id": TEMPLATE_VARIABLES_MODAL_CALLBACK_ID,
            "private_metadata": metadata.model_dump_json(),
            "state": {
                "values": {
                    key: {key: {"type": "plain_text_input", "value": value}}
                    for key, value in modal_values.items()
                }
            },
        },
        slack_interaction="{}",
    )


async def submit_view(
    *,
    template: BaseTemplate,
    github_client: FakeGitHubClient,
    metadata: TemplateVariablesModalMetadata,
    modal_values: dict[str, str],
    alert_webhook: str | None = None,
    docverse: bool = False,
) -> None:
    """Drive ``handle_view_submission`` against the fakes.

    With ``docverse`` the template service is configured for Docverse
    registration, as in `~tests.services.template_test.make_service`. With
    ``alert_webhook`` both services post operator alerts to it, as the
    factory configures them.
    """
    logger = structlog.get_logger("templatebot")
    alert_client = make_alert_client(alert_webhook)
    async with httpx2.AsyncClient() as http_client:
        service = SlackViewService(
            logger=logger,
            slack_client=SlackWebApiClient(
                http_client=http_client,
                token=SecretStr("xoxb-testing-123"),
                logger=logger,
            ),
            repo_manager=cast("RepoManager", FakeRepoManager(template)),
            template_service=make_service(
                http_client,
                github_client=github_client,
                docverse=docverse,
                slack_alert_client=alert_client,
            ),
            slack_alert_client=alert_client,
        )
        await service.handle_view_submission(
            make_payload(metadata=metadata, modal_values=modal_values)
        )


async def submit_failing_technote(
    github_client: FakeGitHubClient,
    *,
    trigger_channel_id: str | None = CHANNEL_ID,
    trigger_message_ts: str | None = MESSAGE_TS,
    alert_webhook: str | None = None,
) -> None:
    """Submit a technote modal whose serial assignment is doomed to fail."""
    await submit_view(
        template=ProjectTemplate(
            str(TEMPLATES_DIR / "project_templates" / "technote_rst")
        ),
        github_client=github_client,
        metadata=make_metadata(
            template_name="technote_rst",
            template_type="project",
            trigger_channel_id=trigger_channel_id,
            trigger_message_ts=trigger_message_ts,
        ),
        modal_values=dict(TECHNOTE_MODAL_VALUES),
        alert_webhook=alert_webhook,
    )


async def submit_author_lookup_technote(
    *,
    trigger_channel_id: str | None = CHANNEL_ID,
    trigger_message_ts: str | None = MESSAGE_TS,
    alert_webhook: str | None = None,
    modal_values: dict[str, str] | None = None,
) -> None:
    """Submit a technote modal naming an author ID.

    How the lookup of that ID turns out is the caller's to decide with a
    respx route on `AUTHOR_LOOKUP_URL`.
    """
    await submit_view(
        template=ProjectTemplate(
            str(TEMPLATES_DIR / "project_templates" / "technote_rst")
        ),
        github_client=FakeGitHubClient(),
        metadata=make_metadata(
            template_name="technote_rst",
            template_type="project",
            trigger_channel_id=trigger_channel_id,
            trigger_message_ts=trigger_message_ts,
        ),
        modal_values=dict(AUTHOR_MODAL_VALUES)
        if modal_values is None
        else modal_values,
        alert_webhook=alert_webhook,
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_unknown_author_id_is_answered_with_guidance(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A mistyped author ID is the user's to fix, so the seam replaces the
    trigger message with instructions -- exactly once, and without the
    generic apology -- and lets the submission end quietly.
    """
    httpx2_mock.get(AUTHOR_LOOKUP_URL).mock(return_value=httpx.Response(404))
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    await submit_author_lookup_technote()

    # The opening status update, then the guidance -- and nothing after it.
    assert route.call_count == 2
    report = route.calls[-1].request.content.decode()
    assert "nobody" in report
    # The author list spreadsheet and the lsst-texmf pull request.
    assert "1_zXLp7GaIJnzihKsyEAz298_xdbrgxRgZ1_86kwhGPY" in report
    assert "lsst/lsst-texmf" in report
    assert "authordb.yaml" in report
    # The submitted modal values, dumped for the user to paste into a retry.
    assert "A test technote" in report
    assert "Sorry, something went wrong" not in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_submitted_values_keep_non_ascii_characters(
    httpx2_mock: respx.MockRouter,
) -> None:
    """The values dump exists to be pasted back into a retry, so an accented
    name or a smart quote must come through as typed, not as a JSON unicode
    escape the user would paste back literally.
    """
    httpx2_mock.get(AUTHOR_LOOKUP_URL).mock(return_value=httpx.Response(404))
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    title = "Zo\u00eb\u2019s technote"

    await submit_author_lookup_technote(
        modal_values=AUTHOR_MODAL_VALUES | {"title": title}
    )

    report = json.loads(route.calls[-1].request.content)
    values_block = report["blocks"][-1]["text"]["text"]
    assert title in values_block
    assert "\\u00eb" not in values_block
    assert "\\u2019" not in values_block


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_unknown_author_id_alerts_the_operator_softly(
    httpx2_mock: respx.MockRouter,
) -> None:
    """The operator alert names the author ID without dressing a user's typo
    up as an incident: no exception block, no abandoned-creation wording.
    """
    httpx2_mock.get(AUTHOR_LOOKUP_URL).mock(return_value=httpx.Response(404))
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    await submit_author_lookup_technote(alert_webhook=ALERT_WEBHOOK_URL)

    assert alert_route.call_count == 1
    alert = alert_route.calls[-1].request.content.decode()
    assert "could not find author ID" in alert
    assert "nobody" in alert
    assert "technote_rst" in alert
    assert CHANNEL_ID in alert
    assert USER_ID in alert
    assert "Exception" not in alert
    assert "Abandoned" not in alert


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_unknown_author_id_logs_a_warning_not_an_incident(
    httpx2_mock: respx.MockRouter,
) -> None:
    """The marker log for a missing author ID is its own warning-level event,
    so an operator scanning for abandoned creations never trips over one.
    """
    httpx2_mock.get(AUTHOR_LOOKUP_URL).mock(return_value=httpx.Response(404))
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with capture_logs() as logs:
        await submit_author_lookup_technote()

    markers = [
        entry for entry in logs if entry["event"] == "author_id_not_found"
    ]
    assert len(markers) == 1
    assert markers[0]["log_level"] == "warning"
    assert markers[0]["author_id"] == "nobody"
    assert markers[0]["template"] == "technote_rst"
    assert markers[0]["template_type"] == "project"
    assert markers[0]["channel"] == CHANNEL_ID
    assert markers[0]["message_ts"] == MESSAGE_TS
    assert markers[0]["user"] == USER_ID
    assert not [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_author_guidance_falls_back_to_a_new_message(
    httpx2_mock: respx.MockRouter,
) -> None:
    """Guidance the user cannot see is no guidance, so a ``chat.update``
    that fails every retry falls back to a new message in the channel.
    """
    httpx2_mock.get(AUTHOR_LOOKUP_URL).mock(return_value=httpx.Response(404))
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        side_effect=httpx2.ReadTimeout("timed out")
    )
    post_route = httpx2_mock.post(CHAT_POST_MESSAGE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    await submit_author_lookup_technote()

    assert post_route.call_count == 1
    report = post_route.calls[-1].request.content.decode()
    assert CHANNEL_ID in report
    assert "nobody" in report


@pytest.mark.asyncio
@pytest.mark.httpx2(assert_all_called=False)
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_author_guidance_without_a_configured_webhook(
    httpx2_mock: respx.MockRouter,
) -> None:
    """Alerting is opt-in here too: with no webhook the user still gets their
    guidance and the operator still gets the log.
    """
    httpx2_mock.get(AUTHOR_LOOKUP_URL).mock(return_value=httpx.Response(404))
    update_route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    with capture_logs() as logs:
        await submit_author_lookup_technote()

    assert alert_route.call_count == 0
    # The opening status update, then the guidance.
    assert update_route.call_count == 2
    assert "nobody" in update_route.calls[-1].request.content.decode()
    assert [entry for entry in logs if entry["event"] == "author_id_not_found"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_author_service_outage_asks_the_user_to_try_again(
    httpx2_mock: respx.MockRouter,
) -> None:
    """An author database that never answers says nothing about the author
    ID, so the user is asked to try again later rather than sent off to
    check an ID that is probably fine.
    """
    httpx2_mock.get(AUTHOR_LOOKUP_URL).mock(return_value=httpx.Response(500))
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with pytest.raises(AuthorServiceError):
        await submit_author_lookup_technote()

    # The opening status update, then the report -- and nothing after it.
    assert route.call_count == 2
    report = route.calls[-1].request.content.decode()
    assert "author database" in report
    assert "try again later" in report
    # The submitted modal values, dumped for the user to paste into a retry.
    assert "A test technote" in report
    # None of the not-found guidance: there is nothing for the user to fix.
    assert "author ID" not in report
    assert "docs.google.com" not in report
    assert "lsst-texmf" not in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_author_service_outage_alerts_the_operator_fully(
    httpx2_mock: respx.MockRouter,
) -> None:
    """The gentler message to the user buys the operator nothing: an
    unreachable author database is a real incident and gets the full
    abandoned-creation alert, exception block and all.
    """
    httpx2_mock.get(AUTHOR_LOOKUP_URL).mock(return_value=httpx.Response(500))
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    with pytest.raises(AuthorServiceError):
        await submit_author_lookup_technote(alert_webhook=ALERT_WEBHOOK_URL)

    assert alert_route.call_count == 1
    alert = alert_route.calls[-1].request.content.decode()
    assert "Abandoned" in alert
    assert "Exception" in alert
    assert "AuthorServiceError" in alert
    assert "technote_rst" in alert
    assert CHANNEL_ID in alert
    assert USER_ID in alert


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_author_service_outage_is_logged_as_an_abandoned_creation(
    httpx2_mock: respx.MockRouter,
) -> None:
    """An outage loses a submission like any other terminal failure, so it
    keeps the error-level marker and propagates for FastStream's traceback.
    """
    httpx2_mock.get(AUTHOR_LOOKUP_URL).mock(return_value=httpx.Response(500))
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with capture_logs() as logs, pytest.raises(AuthorServiceError):
        await submit_author_lookup_technote()

    markers = [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]
    assert len(markers) == 1
    assert markers[0]["log_level"] == "error"
    assert markers[0]["error_type"] == "AuthorServiceError"
    assert markers[0]["template"] == "technote_rst"
    assert markers[0]["channel"] == CHANNEL_ID
    assert markers[0]["user"] == USER_ID
    # Nothing here says the author ID was wrong; it was never looked up.
    assert not [
        entry for entry in logs if entry["event"] == "author_id_not_found"
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_abandoned_project_is_reported_to_the_channel(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A failure inside ``_list_github_serial_numbers`` must reach the user
    as a ``chat.update`` on the trigger message, and must still propagate so
    FastStream logs the traceback.
    """
    github_client = FakeGitHubClient()
    github_client.getiter_error = RuntimeError("GitHub is down")
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with pytest.raises(RuntimeError, match="GitHub is down"):
        await submit_failing_technote(github_client)

    # The opening "I'm creating your new project..." update, then the report.
    assert route.call_count == 2
    report = route.calls[-1].request.content.decode()
    assert CHANNEL_ID in report
    assert MESSAGE_TS in report
    assert "technote_rst" in report
    # A failure with no better account of itself keeps the generic message.
    assert "Sorry, something went wrong" in report
    assert "RuntimeError" in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_abandoned_project_emits_marker_log(
    httpx2_mock: respx.MockRouter,
) -> None:
    """The marker log names the request that was lost, so an operator can
    find it and recreate the project by hand.
    """
    github_client = FakeGitHubClient()
    github_client.getiter_error = RuntimeError("GitHub is down")
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with capture_logs() as logs, pytest.raises(RuntimeError):
        await submit_failing_technote(github_client)

    markers = [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]
    assert len(markers) == 1
    assert markers[0]["template"] == "technote_rst"
    assert markers[0]["template_type"] == "project"
    assert markers[0]["channel"] == CHANNEL_ID
    assert markers[0]["message_ts"] == MESSAGE_TS
    assert markers[0]["user"] == USER_ID
    assert markers[0]["error_type"] == "RuntimeError"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_report_falls_back_to_a_new_message(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A broken ``chat.update`` is what caused this incident, so the report
    must not depend on one: it falls back to a new message in the channel.
    """
    github_client = FakeGitHubClient()
    github_client.getiter_error = RuntimeError("GitHub is down")
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        side_effect=[
            # The opening status update, swallowed by TemplateService.
            httpx2.ReadTimeout("timed out"),
            httpx2.ReadTimeout("timed out"),
            httpx2.ReadTimeout("timed out"),
            # The failure report, failing every retry too.
            httpx2.ReadTimeout("timed out"),
            httpx2.ReadTimeout("timed out"),
            httpx2.ReadTimeout("timed out"),
        ]
    )
    post_route = httpx2_mock.post(CHAT_POST_MESSAGE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with pytest.raises(RuntimeError, match="GitHub is down"):
        await submit_failing_technote(github_client)

    assert post_route.call_count == 1
    report = post_route.calls[-1].request.content.decode()
    assert CHANNEL_ID in report
    assert "technote_rst" in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_failed_report_does_not_mask_the_original_error(
    httpx2_mock: respx.MockRouter,
) -> None:
    """When Slack is unreachable altogether, the caller must still see the
    error that actually abandoned the project.
    """
    github_client = FakeGitHubClient()
    github_client.getiter_error = RuntimeError("GitHub is down")
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        side_effect=httpx2.ReadTimeout("timed out")
    )
    httpx2_mock.post(CHAT_POST_MESSAGE_URL).mock(
        side_effect=httpx2.ReadTimeout("timed out")
    )

    with capture_logs() as logs, pytest.raises(RuntimeError) as exc_info:
        await submit_failing_technote(github_client)

    assert str(exc_info.value) == "GitHub is down"
    assert [
        entry["event"]
        for entry in logs
        if entry["event"].startswith("slack_failure_report")
    ] == ["slack_failure_report_update_failed", "slack_failure_report_failed"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_abandoned_project_alerts_the_operator(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A configured webhook gets an alert naming the template, channel, and
    user, so an operator learns about the loss without reading the logs.
    """
    github_client = FakeGitHubClient()
    github_client.getiter_error = RuntimeError("GitHub is down")
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    with pytest.raises(RuntimeError, match="GitHub is down"):
        await submit_failing_technote(
            github_client, alert_webhook=ALERT_WEBHOOK_URL
        )

    assert alert_route.call_count == 1
    alert = alert_route.calls[-1].request.content.decode()
    assert "technote_rst" in alert
    assert CHANNEL_ID in alert
    assert USER_ID in alert
    assert "RuntimeError" in alert


@pytest.mark.asyncio
@pytest.mark.httpx2(assert_all_called=False)
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_no_alert_without_a_configured_webhook(
    httpx2_mock: respx.MockRouter,
) -> None:
    """Alerting is opt-in: with no webhook the failure path is unchanged."""
    github_client = FakeGitHubClient()
    github_client.getiter_error = RuntimeError("GitHub is down")
    update_route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    with pytest.raises(RuntimeError, match="GitHub is down"):
        await submit_failing_technote(github_client)

    assert alert_route.call_count == 0
    # The opening status update, then the user-facing report.
    assert update_route.call_count == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_failing_alert_does_not_affect_the_user_report(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A broken alert webhook must not cost the user their error message,
    nor mask the error that abandoned the project.
    """
    github_client = FakeGitHubClient()
    github_client.getiter_error = RuntimeError("GitHub is down")
    update_route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        side_effect=httpx2.ReadTimeout("timed out")
    )

    with pytest.raises(RuntimeError, match="GitHub is down"):
        await submit_failing_technote(
            github_client, alert_webhook=ALERT_WEBHOOK_URL
        )

    assert update_route.call_count == 2
    report = update_route.calls[-1].request.content.decode()
    assert "technote_rst" in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_abandoned_file_creation_is_reported(
    httpx2_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """File-template submissions run through the same seam as projects."""

    async def explode(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("rendering exploded")

    monkeypatch.setattr(TemplateService, "create_file_from_template", explode)
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with pytest.raises(RuntimeError, match="rendering exploded"):
        await submit_view(
            template=FileTemplate(
                str(TEMPLATES_DIR / "file_templates" / "copyright")
            ),
            github_client=FakeGitHubClient(),
            metadata=make_metadata(
                template_name="copyright", template_type="file"
            ),
            modal_values={},
        )

    assert route.call_count == 1
    report = route.calls[-1].request.content.decode()
    assert "copyright" in report
    assert "file" in report


async def submit_broken_technote(
    github_client: FakeGitHubClient,
    *,
    alert_webhook: str | None = None,
) -> None:
    """Submit a technote modal for a template that cannot render."""
    await submit_view(
        template=ProjectTemplate(
            str(TEMPLATES_DIR / "project_templates" / "technote_broken")
        ),
        github_client=github_client,
        metadata=make_metadata(
            template_name="technote_broken", template_type="project"
        ),
        modal_values={"title": "A broken technote", "Series": "test"},
        alert_webhook=alert_webhook,
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "_cookiecutter_config")
async def test_broken_template_tells_the_user_it_is_at_fault(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A template that fails to render is a template bug, so the user hears
    that nothing was created, that the template is at fault, and that
    retrying will not help -- and that operators already know.
    """
    github_client = FakeGitHubClient()
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    with pytest.raises(TemplateRenderError):
        await submit_broken_technote(
            github_client, alert_webhook=ALERT_WEBHOOK_URL
        )

    assert github_client.created == []
    # The opening status update, then the report -- and nothing after it.
    assert route.call_count == 2
    report = route.calls[-1].request.content.decode()
    assert "technote_broken" in report
    assert "failed to render" in report
    assert "No project was created" in report
    assert "won't help" in report
    assert "operators have been notified" in report
    # The submitted modal values, dumped for the user to paste back later.
    assert "A broken technote" in report
    assert "Sorry, something went wrong" not in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "_cookiecutter_config")
async def test_broken_template_without_a_webhook_asks_for_a_report(
    httpx2_mock: respx.MockRouter,
) -> None:
    """With no alert webhook nobody has been notified, so the message must
    not claim otherwise; it asks the user to report the problem instead.
    """
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with pytest.raises(TemplateRenderError):
        await submit_broken_technote(FakeGitHubClient())

    report = route.calls[-1].request.content.decode()
    assert "failed to render" in report
    assert "operators have been notified" not in report
    assert "#dm-square" in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "_cookiecutter_config")
async def test_broken_template_alerts_the_operator_with_the_exception(
    httpx2_mock: respx.MockRouter,
) -> None:
    """The operator gets the full abandoned-creation alert, with the render
    error and the cookiecutter error under it, so the template can be fixed.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    with pytest.raises(TemplateRenderError):
        await submit_broken_technote(
            FakeGitHubClient(), alert_webhook=ALERT_WEBHOOK_URL
        )

    assert alert_route.call_count == 1
    alert = alert_route.calls[-1].request.content.decode()
    assert "Abandoned" in alert
    assert "Exception" in alert
    assert "TemplateRenderError" in alert
    assert "TemplateSyntaxError" in alert
    assert "technote_broken" in alert
    assert CHANNEL_ID in alert
    assert USER_ID in alert


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "_cookiecutter_config")
async def test_broken_template_is_logged_as_an_abandoned_creation(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A broken template loses the submission like any other terminal
    failure: it keeps the error-level marker and propagates for FastStream's
    traceback, with the git ref from the modal reaching the render.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with capture_logs() as logs, pytest.raises(TemplateRenderError) as exc:
        await submit_broken_technote(FakeGitHubClient())

    assert exc.value.template_name == "technote_broken"
    assert exc.value.git_ref == "main"
    markers = [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]
    assert len(markers) == 1
    assert markers[0]["log_level"] == "error"
    assert markers[0]["error_type"] == "TemplateRenderError"
    assert markers[0]["template"] == "technote_broken"
    assert markers[0]["user"] == USER_ID


async def submit_project(
    template_name: str,
    *,
    github_client: FakeGitHubClient,
    modal_values: dict[str, str],
    alert_webhook: str | None = None,
) -> None:
    """Submit a project modal for a template from the test data."""
    await submit_view(
        template=ProjectTemplate(
            str(TEMPLATES_DIR / "project_templates" / template_name)
        ),
        github_client=github_client,
        metadata=make_metadata(
            template_name=template_name, template_type="project"
        ),
        modal_values=modal_values,
        alert_webhook=alert_webhook,
    )


async def submit_misannotated_technote(
    github_client: FakeGitHubClient, *, alert_webhook: str | None = None
) -> None:
    """Submit a technote modal for a template with an invalid annotation."""
    await submit_project(
        "technote_invalid_annotation",
        github_client=github_client,
        modal_values={"title": "A misannotated technote", "Series": "test"},
        alert_webhook=alert_webhook,
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_invalid_annotation_tells_the_user_the_template_is_misconfigured(
    httpx2_mock: respx.MockRouter,
) -> None:
    """An invalid ``templatebot`` block is a template bug found in preflight,
    so the user hears that the template is misconfigured, that nothing was
    created, and that retrying won't help -- and that operators know.
    """
    github_client = FakeGitHubClient()
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    with pytest.raises(TemplateAnnotationError):
        await submit_misannotated_technote(
            github_client, alert_webhook=ALERT_WEBHOOK_URL
        )

    assert github_client.created == []
    # The opening status update, then the report -- and nothing after it.
    assert route.call_count == 2
    report = route.calls[-1].request.content.decode()
    assert "technote_invalid_annotation" in report
    assert "misconfigured" in report
    assert "No project was created" in report
    assert "won't help" in report
    assert "operators have been notified" in report
    # The submitted modal values, dumped for the user to paste back later.
    assert "A misannotated technote" in report
    assert "Sorry, something went wrong" not in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_invalid_annotation_without_a_webhook_asks_for_a_report(
    httpx2_mock: respx.MockRouter,
) -> None:
    """With no alert webhook nobody has been notified, so the message asks
    the user to report the misconfigured template instead.
    """
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with pytest.raises(TemplateAnnotationError):
        await submit_misannotated_technote(FakeGitHubClient())

    report = route.calls[-1].request.content.decode()
    assert "misconfigured" in report
    assert "operators have been notified" not in report
    assert "#dm-square" in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_invalid_annotation_alerts_the_operator_with_the_exception(
    httpx2_mock: respx.MockRouter,
) -> None:
    """The operator gets the abandoned-creation alert carrying the
    validation error, so the annotation can be fixed.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    with capture_logs() as logs, pytest.raises(TemplateAnnotationError):
        await submit_misannotated_technote(
            FakeGitHubClient(), alert_webhook=ALERT_WEBHOOK_URL
        )

    assert alert_route.call_count == 1
    alert = alert_route.calls[-1].request.content.decode()
    assert "Abandoned" in alert
    assert "TemplateAnnotationError" in alert
    assert "hugo" in alert
    assert "technote_invalid_annotation" in alert
    assert CHANNEL_ID in alert
    assert USER_ID in alert
    markers = [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]
    assert len(markers) == 1
    assert markers[0]["error_type"] == "TemplateAnnotationError"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_docverse_not_configured_tells_the_user_nothing_was_created(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A Docverse-annotated template fails in preflight because Docverse
    registration isn't configured, which is a setup problem for operators:
    the user is told so, and that nothing was created.
    """
    github_client = FakeGitHubClient()
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    with pytest.raises(DocverseNotConfiguredError):
        await submit_project(
            "technote_docverse",
            github_client=github_client,
            modal_values={"title": "A Docverse technote", "Series": "test"},
            alert_webhook=ALERT_WEBHOOK_URL,
        )

    assert github_client.created == []
    assert route.call_count == 2
    report = route.calls[-1].request.content.decode()
    assert "technote_docverse" in report
    assert "Docverse" in report
    assert "isn't configured" in report
    assert "No project was created" in report
    assert "operators have been notified" in report
    assert "A Docverse technote" in report
    assert "Sorry, something went wrong" not in report
    assert alert_route.call_count == 1
    alert = alert_route.calls[-1].request.content.decode()
    assert "DocverseNotConfiguredError" in alert
    assert "technote_docverse" in alert


@pytest.fixture
def git_clone(monkeypatch: pytest.MonkeyPatch) -> FakeGitClone:
    """Replace cookiecutter and git with the template service tests' fakes,
    so a project template from the test data can be created end to end.

    Returns the git fake, so a test can make the push fail.
    """
    monkeypatch.setattr(TemplateService, "_render_template", FakeRenderer())
    fake = FakeGitClone()
    monkeypatch.setattr("templatebot.services.template.GitClone", fake)
    return fake


async def submit_docverse_technote(
    github_client: FakeGitHubClient,
    *,
    alert_webhook: str | None = None,
    modal_values: dict[str, str] = DOCVERSE_MODAL_VALUES,
) -> None:
    """Submit a technote modal for the Docverse-annotated template, with
    Docverse registration configured.
    """
    await submit_view(
        template=ProjectTemplate(
            str(TEMPLATES_DIR / "project_templates" / "technote_docverse")
        ),
        github_client=github_client,
        metadata=make_metadata(
            template_name="technote_docverse", template_type="project"
        ),
        modal_values=modal_values,
        alert_webhook=alert_webhook,
        docverse=True,
    )


SETUP_PROBLEM_CASES = [
    pytest.param(
        {"organization": safir_error(404, "not_found")},
        DocverseOrganizationUnavailableError,
        id="org-missing",
    ),
    pytest.param(
        {"role": "uploader"}, DocverseAdminRoleMissingError, id="not-admin"
    ),
]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
@pytest.mark.parametrize(("preflight", "error"), SETUP_PROBLEM_CASES)
async def test_docverse_org_setup_problem_is_not_the_users_to_fix(
    preflight: dict[str, Any],
    error: type[Exception],
    httpx2_mock: respx.MockRouter,
) -> None:
    """An organization templatebot can't create projects in fails preflight
    with a setup problem: the user hears that nothing was created, that it
    isn't theirs to fix, and that operators know, and the error propagates.
    """
    github_client = FakeGitHubClient()
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)
    mock_docverse_preflight(httpx2_mock, **preflight)

    with pytest.raises(error):
        await submit_docverse_technote(
            github_client, alert_webhook=ALERT_WEBHOOK_URL
        )

    assert github_client.created == []
    # The opening status update, then the report -- and nothing after it.
    assert route.call_count == 2
    report = route.calls[-1].request.content.decode()
    assert "technote_docverse" in report
    assert "`rubin` organization on Docverse" in report
    assert "No project was created" in report
    assert "not something you can fix" in report
    assert "operators have been notified" in report
    # The submitted modal values, dumped for the user to paste back later.
    assert "A Docverse technote" in report
    assert "Sorry, something went wrong" not in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_unavailable_docverse_org_alerts_the_operator(
    httpx2_mock: respx.MockRouter,
) -> None:
    """The operator gets the abandoned-creation alert naming the Docverse
    organization and Docverse's answer, and the marker log records it.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)
    mock_docverse_preflight(
        httpx2_mock, organization=safir_error(404, "not_found")
    )

    with (
        capture_logs() as logs,
        pytest.raises(DocverseOrganizationUnavailableError),
    ):
        await submit_docverse_technote(
            FakeGitHubClient(), alert_webhook=ALERT_WEBHOOK_URL
        )

    assert alert_route.call_count == 1
    alert = alert_route.calls[-1].request.content.decode()
    assert "Abandoned" in alert
    assert "DocverseOrganizationUnavailableError" in alert
    assert "organization rubin" in alert
    assert "404" in alert
    assert "technote_docverse" in alert
    assert USER_ID in alert
    markers = [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]
    assert len(markers) == 1
    assert markers[0]["error_type"] == "DocverseOrganizationUnavailableError"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_docverse_role_without_admin_alert_names_the_missing_role(
    httpx2_mock: respx.MockRouter,
) -> None:
    """The operator alert for a missing admin role names the organization,
    the admin role templatebot needs and the role it has.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)
    mock_docverse_preflight(httpx2_mock, role="uploader")

    with pytest.raises(DocverseAdminRoleMissingError):
        await submit_docverse_technote(
            FakeGitHubClient(), alert_webhook=ALERT_WEBHOOK_URL
        )

    assert alert_route.call_count == 1
    alert = alert_route.calls[-1].request.content.decode()
    assert "Abandoned" in alert
    assert "DocverseAdminRoleMissingError" in alert
    assert "admin role" in alert
    assert "organization rubin" in alert
    assert "uploader" in alert


async def submit_docverse_document(
    github_client: FakeGitHubClient,
    *,
    alert_webhook: str | None = None,
    modal_values: dict[str, str] = DOCVERSE_DOCUMENT_MODAL_VALUES,
) -> None:
    """Submit a document modal for the Docverse-annotated template whose
    repository name the user chooses, with Docverse registration
    configured.
    """
    await submit_view(
        template=ProjectTemplate(
            str(TEMPLATES_DIR / "project_templates" / "docverse_document")
        ),
        github_client=github_client,
        metadata=make_metadata(
            template_name="docverse_document", template_type="project"
        ),
        modal_values=modal_values,
        alert_webhook=alert_webhook,
        docverse=True,
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
@pytest.mark.parametrize(
    "deleted", [False, True], ids=["live", "soft-deleted"]
)
async def test_taken_docverse_slug_tells_the_user_the_name_is_in_use(
    deleted: bool,  # noqa: FBT001
    httpx2_mock: respx.MockRouter,
) -> None:
    """A slug the user chose that is already taken in Docverse, even by a
    soft-deleted project, stops the creation in preflight: the user hears
    that the document name is in use in Docverse and that nothing was
    created, and the submission ends without an error.
    """
    github_client = FakeGitHubClient()
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    mock_docverse_preflight(
        httpx2_mock,
        slug=DOCVERSE_DOCUMENT_SLUG,
        project=taken_docverse_project(
            slug=DOCVERSE_DOCUMENT_SLUG, deleted=deleted
        ),
    )

    await submit_docverse_document(github_client)

    assert github_client.created == []
    # The opening status update, then the report -- and nothing after it.
    assert route.call_count == 2
    report = route.calls[-1].request.content.decode()
    assert (
        f"`{DOCVERSE_DOCUMENT_SLUG}` is already in use in Docverse" in report
    )
    assert "`rubin` organization" in report
    assert ("deleted" in report) is deleted
    assert "No project was created" in report
    assert "Try again with a different name" in report
    assert "#dm-square" not in report
    assert "A Docverse document" in report
    assert "Sorry, something went wrong" not in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_taken_docverse_slug_logs_a_warning_without_an_alert(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A taken slug the user chose is logged as a warning naming the
    organization, the slug and whether its project is soft-deleted. It is no
    incident, so there is no operator alert and no abandoned-creation
    marker.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)
    mock_docverse_preflight(
        httpx2_mock,
        slug=DOCVERSE_DOCUMENT_SLUG,
        project=taken_docverse_project(
            slug=DOCVERSE_DOCUMENT_SLUG, deleted=True
        ),
    )

    with capture_logs() as logs:
        await submit_docverse_document(
            FakeGitHubClient(), alert_webhook=ALERT_WEBHOOK_URL
        )

    assert alert_route.call_count == 0
    events = [
        entry for entry in logs if entry["event"] == "docverse_slug_taken"
    ]
    assert len(events) == 1
    assert events[0]["log_level"] == "warning"
    assert events[0]["template"] == "docverse_document"
    assert events[0]["user"] == USER_ID
    assert events[0]["docverse_org"] == "rubin"
    assert events[0]["docverse_slug"] == DOCVERSE_DOCUMENT_SLUG
    assert events[0]["docverse_project_deleted"] is True
    assert not [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]


@dataclass(frozen=True)
class UnusableValueCase:
    """A repository name or title the user chose that the Docverse
    registration can't use.
    """

    modal_values: dict[str, str]
    """The modal values to submit for ``docverse_document``."""

    subject: str
    """How the user's message names what can't be used."""

    rule: str
    """Part of the rule the user's message states."""

    retry: str
    """What the user is asked to choose again."""

    fields: list[str]
    """The values the warning log names as unusable."""


UNUSABLE_VALUE_CASES = [
    pytest.param(
        UnusableValueCase(
            modal_values=DOCVERSE_DOCUMENT_MODAL_VALUES | {"name": "My_Docs"},
            subject="The repository name `My_Docs` can't be used",
            rule="lowercase letters, digits and hyphens",
            retry="different name",
            fields=["repository_name"],
        ),
        id="docverse-slug-pattern",
    ),
    pytest.param(
        UnusableValueCase(
            modal_values=DOCVERSE_DOCUMENT_MODAL_VALUES | {"name": "x"},
            subject="The repository name `x` can't be used",
            rule="2 to 128 characters",
            retry="different name",
            fields=["repository_name"],
        ),
        id="one-character-name",
    ),
    pytest.param(
        UnusableValueCase(
            modal_values=DOCVERSE_DOCUMENT_MODAL_VALUES | {"title": "x" * 300},
            subject="The title you entered can't be used",
            rule="title of 1 to 256 characters, and this one has 300",
            retry="different title",
            fields=["title"],
        ),
        id="long-title",
    ),
    pytest.param(
        UnusableValueCase(
            modal_values=DOCVERSE_DOCUMENT_MODAL_VALUES | {"name": "d" * 40},
            subject=f"The repository name `{'d' * 40}` can't be used",
            rule="repository name of at most 39 characters",
            retry="different name",
            fields=["repository_name"],
        ),
        id="long-gafaelfawr-username",
    ),
    pytest.param(
        UnusableValueCase(
            modal_values=DOCVERSE_DOCUMENT_MODAL_VALUES
            | {"name": "My_Docs", "title": "x" * 300},
            subject=(
                "The repository name `My_Docs` and the title you entered "
                "can't be used"
            ),
            rule="title of 1 to 256 characters",
            retry="different name and title",
            fields=["repository_name", "title"],
        ),
        id="name-and-title",
    ),
]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
@pytest.mark.parametrize("case", UNUSABLE_VALUE_CASES)
async def test_unusable_chosen_value_tells_the_user_the_rule(
    case: UnusableValueCase,
    httpx2_mock: respx.MockRouter,
) -> None:
    """A repository name or title the user chose that Docverse or Gafaelfawr
    can't use stops the creation in preflight: the user hears which value
    can't be used, the rule it breaks, and that nothing was created, and the
    submission ends without an error.
    """
    github_client = FakeGitHubClient()
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)

    await submit_docverse_document(
        github_client, modal_values=case.modal_values
    )

    assert github_client.created == []
    # The opening status update, then the report -- and nothing after it.
    assert route.call_count == 2
    blocks = checked_blocks(route.calls[-1].request)
    guidance = blocks[0]["text"]["text"]
    assert case.subject in guidance
    assert case.rule in guidance
    assert "No project was created" in guidance
    assert f"Try again with a {case.retry}" in guidance
    assert "#dm-square" not in guidance
    assert "Sorry, something went wrong" not in guidance
    # The submitted modal values, dumped for the user to paste back.
    assert "lsst-sqre-testing" in submitted_values_dump(blocks)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
@pytest.mark.parametrize("case", UNUSABLE_VALUE_CASES)
async def test_unusable_chosen_value_logs_a_warning_without_an_alert(
    case: UnusableValueCase,
    httpx2_mock: respx.MockRouter,
) -> None:
    """A repository name or title the user chose that can't be used is
    theirs to change, so it is logged as a warning naming the repository
    and the unusable values, without an operator alert or an
    abandoned-creation marker.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)

    with capture_logs() as logs:
        await submit_docverse_document(
            FakeGitHubClient(),
            alert_webhook=ALERT_WEBHOOK_URL,
            modal_values=case.modal_values,
        )

    assert alert_route.call_count == 0
    events = [
        entry for entry in logs if entry["event"] == "docs_project_unusable"
    ]
    assert len(events) == 1
    assert events[0]["log_level"] == "warning"
    assert events[0]["template"] == "docverse_document"
    assert events[0]["user"] == USER_ID
    assert events[0]["github_repo"] == (
        f"lsst-sqre-testing/{case.modal_values['name']}"
    )
    assert events[0]["unusable_fields"] == case.fields
    assert not [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_very_long_unusable_name_is_shortened_in_the_message(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A repository name too long to quote in full is shortened where the
    message names it, so the message stays within Slack's limits, and the
    name is still handed back in full with the submitted values.
    """
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    name = "d" * 3000

    await submit_docverse_document(
        FakeGitHubClient(),
        modal_values=DOCVERSE_DOCUMENT_MODAL_VALUES | {"name": name},
    )

    blocks = checked_blocks(route.calls[-1].request)
    guidance = blocks[0]["text"]["text"]
    assert "The repository name `ddd" in guidance
    assert name not in guidance
    assert "2 to 128 characters" in guidance
    assert "at most 39 characters" in guidance
    assert escaped(name) in submitted_values_dump(blocks)


def docverse_technote_with_series(
    tmp_path: Path, series: str
) -> ProjectTemplate:
    """Copy the ``technote_docverse`` test data, with its one series preset
    set to another series, under the same template name.
    """
    template_dir = tmp_path / "technote_docverse"
    shutil.copytree(
        TEMPLATES_DIR / "project_templates" / "technote_docverse",
        template_dir,
    )
    config = template_dir / "templatekit.yaml"
    config.write_text(
        config.read_text().replace('series: "TESTN"', f'series: "{series}"')
    )
    return ProjectTemplate(str(template_dir))


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_unusable_assigned_name_alerts_the_operator(
    httpx2_mock: respx.MockRouter,
    tmp_path: Path,
) -> None:
    """For an auto-numbered template the user can't change the repository
    name, so a name templatebot assigned that can't be used is an abandoned
    creation: the operators get the alert naming the problem, the marker log
    records it, the user hears the template is at fault, and the error
    propagates.
    """
    github_client = FakeGitHubClient()
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)
    # A series this long names repositories whose Gafaelfawr bot usernames
    # are longer than Gafaelfawr allows.
    series = "TESTN" * 8
    name = f"{series.lower()}-001"

    with (
        capture_logs() as logs,
        pytest.raises(UnusableDocsProjectError),
    ):
        await submit_view(
            template=docverse_technote_with_series(tmp_path, series),
            github_client=github_client,
            metadata=make_metadata(
                template_name="technote_docverse", template_type="project"
            ),
            modal_values=DOCVERSE_MODAL_VALUES,
            alert_webhook=ALERT_WEBHOOK_URL,
            docverse=True,
        )

    assert github_client.created == []
    assert alert_route.call_count == 1
    alert = alert_route.calls[-1].request.content.decode()
    assert "Abandoned" in alert
    assert "UnusableDocsProjectError" in alert
    assert f"bot-gh-lsst-sqre-testing-{name}" in alert
    markers = [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]
    assert len(markers) == 1
    assert markers[0]["error_type"] == "UnusableDocsProjectError"
    assert not [
        entry for entry in logs if entry["event"] == "docs_project_unusable"
    ]
    # The opening status update, then the report -- and nothing after it.
    assert route.call_count == 2
    report = route.calls[-1].request.content.decode()
    assert f"named your repository `{name}`" in report
    assert "at most" in report
    assert "No project was created" in report
    assert "won't help until the template is fixed" in report
    assert "operators have been notified" in report
    assert "A Docverse technote" in report
    assert "Sorry, something went wrong" not in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_unusable_title_of_an_auto_numbered_template_is_the_users(
    httpx2_mock: respx.MockRouter,
) -> None:
    """The user enters the title even when templatebot assigns the
    repository name, so a title that can't be used is theirs to change: a
    message saying so and a warning, without an operator alert.
    """
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)

    with capture_logs() as logs:
        await submit_docverse_technote(
            FakeGitHubClient(),
            alert_webhook=ALERT_WEBHOOK_URL,
            modal_values=DOCVERSE_MODAL_VALUES | {"title": "x" * 300},
        )

    assert alert_route.call_count == 0
    assert [
        entry for entry in logs if entry["event"] == "docs_project_unusable"
    ]
    report = route.calls[-1].request.content.decode()
    assert "The title you entered can't be used" in report
    assert "Try again with a different title" in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_github_project_is_requested_by_the_submitting_user(
    httpx2_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Gafaelfawr GitHub project of a Docverse-annotated project records
    the Slack user who submitted the modal as who requested it.
    """
    monkeypatch.setattr(TemplateService, "_render_template", FakeRenderer())
    monkeypatch.setattr(
        "templatebot.services.template.GitClone", FakeGitClone()
    )
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    gafaelfawr_route = mock_gafaelfawr(httpx2_mock)

    await submit_view(
        template=ProjectTemplate(
            str(TEMPLATES_DIR / "project_templates" / "technote_docverse")
        ),
        github_client=FakeGitHubClient(),
        metadata=make_metadata(
            template_name="technote_docverse", template_type="project"
        ),
        modal_values=DOCVERSE_MODAL_VALUES,
        docverse=True,
    )

    assert gafaelfawr_route.call_count == 1
    body = json.loads(gafaelfawr_route.calls[0].request.content)
    assert body["requested_by"] == f"slack:{USER_ID}"


async def submit_ltd_document(
    github_client: FakeGitHubClient, *, alert_webhook: str | None = None
) -> None:
    """Submit a document modal for the LTD-annotated template."""
    await submit_project(
        "ltd_annotated",
        github_client=github_client,
        modal_values=LTD_MODAL_VALUES,
        alert_webhook=alert_webhook,
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_gafaelfawr_failure_tells_the_user_what_already_exists(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A Gafaelfawr project template that doesn't exist fails the creation
    once the repository exists. The user hears which step failed and that
    the repository already exists -- never that nothing was created -- and
    that operators know.
    """
    github_client = FakeGitHubClient()
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)
    mock_gafaelfawr(httpx2_mock, response=safir_error(404, "not_found"))

    with pytest.raises(ProjectCreationError):
        await submit_docverse_technote(
            github_client, alert_webhook=ALERT_WEBHOOK_URL
        )

    assert [repo["name"] for repo in github_client.created] == [DOCVERSE_SLUG]
    # The opening status update, then the report -- and nothing after it.
    assert route.call_count == 2
    report = route.calls[-1].request.content.decode()
    assert "technote_docverse" in report
    assert CreationStep.provision_gafaelfawr_project.description in report
    assert DOCVERSE_REPO_URL in report
    assert "operators have been notified" in report
    assert "Nothing was created" not in report
    assert "No project was created" not in report
    # The submitted modal values, dumped in case the user is asked to retry.
    assert "A Docverse technote" in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_partial_creation_without_a_webhook_asks_for_a_report(
    httpx2_mock: respx.MockRouter,
) -> None:
    """With no alert webhook nobody has been notified of what was left
    behind, so the message asks the user to report it instead.
    """
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    mock_gafaelfawr(httpx2_mock, response=safir_error(404, "not_found"))

    with pytest.raises(ProjectCreationError):
        await submit_docverse_technote(FakeGitHubClient())

    report = route.calls[-1].request.content.decode()
    assert DOCVERSE_REPO_URL in report
    assert "operators have been notified" not in report
    assert "#dm-square" in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_gafaelfawr_failure_alert_names_the_step_and_error_type(
    httpx2_mock: respx.MockRouter,
) -> None:
    """The operator alert names the failed Gafaelfawr step, the repository
    that already exists, and Gafaelfawr's error type alongside the
    exception.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)
    mock_gafaelfawr(
        httpx2_mock, response=safir_error(409, "github_project_overlap")
    )

    with pytest.raises(ProjectCreationError):
        await submit_docverse_technote(
            FakeGitHubClient(), alert_webhook=ALERT_WEBHOOK_URL
        )

    assert alert_route.call_count == 1
    request = alert_route.calls[-1].request
    fields = alert_fields(request)
    assert fields["Template"] == "technote_docverse"
    assert fields["User"] == USER_ID
    assert fields["Failed step"] == (
        CreationStep.provision_gafaelfawr_project.description
    )
    assert fields["Repository"] == DOCVERSE_REPO_URL
    assert fields["Gafaelfawr error type"] == "github_project_overlap"
    assert "Gafaelfawr GitHub project" not in fields
    alert = request.content.decode()
    assert "Abandoned" in alert
    assert "GafaelfawrApiError" in alert
    assert "nothing was created" not in alert.lower()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_docverse_failure_reports_the_gafaelfawr_project(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A Docverse project that can't be created leaves the repository and
    the Gafaelfawr GitHub project behind, and the user hears about both.
    """
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock, response=safir_error(409, "conflict"))

    with pytest.raises(ProjectCreationError):
        await submit_docverse_technote(FakeGitHubClient())

    report = route.calls[-1].request.content.decode()
    assert CreationStep.create_docverse_project.description in report
    assert DOCVERSE_REPO_URL in report
    assert "42" in report
    assert GAFAELFAWR_USERNAME in report
    assert "No project was created" not in report
    assert "may exist" not in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_docverse_failure_alert_shows_the_docverse_error_type(
    httpx2_mock: respx.MockRouter,
) -> None:
    """The operator alert for a failed Docverse project names the Docverse
    step, the Gafaelfawr GitHub project already created, and Docverse's
    error type.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock, response=safir_error(409, "conflict"))

    with pytest.raises(ProjectCreationError):
        await submit_docverse_technote(
            FakeGitHubClient(), alert_webhook=ALERT_WEBHOOK_URL
        )

    request = alert_route.calls[-1].request
    fields = alert_fields(request)
    assert fields["Failed step"] == (
        CreationStep.create_docverse_project.description
    )
    assert fields["Repository"] == DOCVERSE_REPO_URL
    assert "42" in fields["Gafaelfawr GitHub project"]
    assert GAFAELFAWR_USERNAME in fields["Gafaelfawr GitHub project"]
    # Docverse refused the project, so it is not one that may exist.
    assert "Docverse project" not in fields
    assert "Docverse project (may exist)" not in fields
    assert fields["Docverse error type"] == "conflict"
    alert = request.content.decode()
    assert "DocverseApiError" in alert
    assert "may exist" not in alert


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_failed_docverse_push_reports_every_created_resource(
    httpx2_mock: respx.MockRouter,
    git_clone: FakeGitClone,
) -> None:
    """A push that fails after Docverse registration reports the repository,
    the Gafaelfawr GitHub project and the Docverse project, both to the user
    and in the operator alert.
    """
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)
    git_clone.push_error = RuntimeError("push failed")

    with pytest.raises(ProjectCreationError):
        await submit_docverse_technote(
            FakeGitHubClient(), alert_webhook=ALERT_WEBHOOK_URL
        )

    report = route.calls[-1].request.content.decode()
    assert CreationStep.push.description in report
    assert DOCVERSE_REPO_URL in report
    assert GAFAELFAWR_USERNAME in report
    assert f"`{DOCVERSE_SLUG}` in the `rubin` organization" in report
    assert DOCVERSE_PUBLISHED_URL in report
    fields = alert_fields(alert_route.calls[-1].request)
    assert fields["Failed step"] == CreationStep.push.description
    assert fields["Repository"] == DOCVERSE_REPO_URL
    assert GAFAELFAWR_USERNAME in fields["Gafaelfawr GitHub project"]
    assert DOCVERSE_SLUG in fields["Docverse project"]
    assert "rubin" in fields["Docverse project"]
    assert DOCVERSE_PUBLISHED_URL in fields["Docverse project"]
    assert "Gafaelfawr error type" not in fields
    assert "Docverse error type" not in fields


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_failed_ltd_push_reports_the_ltd_product(
    httpx2_mock: respx.MockRouter,
    git_clone: FakeGitClone,
) -> None:
    """A push that fails after LTD Keeper registration reports the
    repository and the LTD Keeper product, both to the user and in the
    operator alert.
    """
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_ltd_keeper(httpx2_mock, slug="testdoc")
    git_clone.push_error = RuntimeError("push failed")

    with pytest.raises(ProjectCreationError):
        await submit_ltd_document(
            FakeGitHubClient(), alert_webhook=ALERT_WEBHOOK_URL
        )

    report = route.calls[-1].request.content.decode()
    assert CreationStep.push.description in report
    assert LTD_REPO_URL in report
    assert "LSST the Docs product" in report
    assert "`testdoc`" in report
    assert "No project was created" not in report
    fields = alert_fields(alert_route.calls[-1].request)
    assert fields["Failed step"] == CreationStep.push.description
    assert fields["Repository"] == LTD_REPO_URL
    assert fields["LSST the Docs product"] == "`testdoc`"
    assert "Gafaelfawr GitHub project" not in fields
    assert "Docverse project" not in fields


async def submit_with_unconfirmed_resource(
    resource: str,
    httpx2_mock: respx.MockRouter,
    *,
    alert_webhook: str | None = None,
) -> None:
    """Submit a project whose creation fails on a request that was sent but
    whose outcome is unknown, so that its resource may exist.

    Parameters
    ----------
    resource
        Which request fails: ``docverse``, the Docverse project's, which
        times out; ``gafaelfawr``, the Gafaelfawr GitHub project's, which
        times out on every attempt; or ``ltd``, the request for the LTD
        Keeper product that LTD Keeper accepted, which fails.
    httpx2_mock
        The respx router.
    alert_webhook
        The operator alert webhook, if any.
    """
    timeout = httpx2.ReadTimeout("timed out")
    match resource:
        case "docverse":
            mock_docverse(httpx2_mock)
            httpx2_mock.post(DOCVERSE_PROJECTS_URL).mock(side_effect=timeout)
            await submit_docverse_technote(
                FakeGitHubClient(), alert_webhook=alert_webhook
            )
        case "gafaelfawr":
            mock_docverse(httpx2_mock)
            httpx2_mock.post(GAFAELFAWR_PROVISION_URL).mock(
                side_effect=timeout
            )
            await submit_docverse_technote(
                FakeGitHubClient(), alert_webhook=alert_webhook
            )
        case "ltd":
            mock_ltd_keeper(httpx2_mock, slug="testdoc")
            httpx2_mock.get("https://keeper.lsst.codes/products/testdoc").mock(
                return_value=httpx.Response(503)
            )
            await submit_ltd_document(
                FakeGitHubClient(), alert_webhook=alert_webhook
            )


UNCONFIRMED_RESOURCE_CASES = [
    pytest.param(
        "docverse",
        DOCVERSE_REPO_URL,
        "Docverse project",
        f"`{DOCVERSE_SLUG}` in the `rubin` organization",
        id="docverse",
    ),
    pytest.param(
        "gafaelfawr",
        DOCVERSE_REPO_URL,
        "Gafaelfawr GitHub project",
        f"bot user `{GAFAELFAWR_USERNAME}`",
        id="gafaelfawr",
    ),
    pytest.param(
        "ltd", LTD_REPO_URL, "LSST the Docs product", "`testdoc`", id="ltd"
    ),
]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
@pytest.mark.parametrize(
    ("resource", "repo_url", "heading", "description"),
    UNCONFIRMED_RESOURCE_CASES,
)
async def test_unconfirmed_resource_is_one_the_user_hears_may_exist(
    resource: str,
    repo_url: str,
    heading: str,
    description: str,
    httpx2_mock: respx.MockRouter,
) -> None:
    """A resource whose creation was requested but not confirmed is listed
    for the user apart from what was created, as one that may exist too.
    """
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with pytest.raises(ProjectCreationError):
        await submit_with_unconfirmed_resource(resource, httpx2_mock)

    report = route.calls[-1].request.content.decode()
    may_exist = report.index("may exist too")
    assert report.index(repo_url) < may_exist
    assert report.index(f"*{heading}:* {description}") > may_exist
    assert "No project was created" not in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
@pytest.mark.parametrize(
    ("resource", "repo_url", "heading", "description"),
    UNCONFIRMED_RESOURCE_CASES,
)
async def test_unconfirmed_resource_alert_asks_to_check_for_it(
    resource: str,
    repo_url: str,
    heading: str,
    description: str,
    httpx2_mock: respx.MockRouter,
) -> None:
    """The operator alert gives a resource whose creation was requested but
    not confirmed a field marked as one that may exist, and asks the
    operator to check for it.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    with pytest.raises(ProjectCreationError):
        await submit_with_unconfirmed_resource(
            resource, httpx2_mock, alert_webhook=ALERT_WEBHOOK_URL
        )

    request = alert_route.calls[-1].request
    fields = alert_fields(request)
    assert fields["Repository"] == repo_url
    assert fields[f"{heading} (may exist)"] == description
    assert heading not in fields
    assert "check for them" in request.content.decode()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_largest_partial_creation_alert_fits_slacks_field_limit(
    httpx2_mock: respx.MockRouter,
) -> None:
    """The partial creation with the most fields -- a Docverse server error,
    which leaves the repository and the Gafaelfawr GitHub project created,
    the Docverse project that may exist and Docverse's error type -- still
    fits the 10 fields Slack allows in the operator alert.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock, response=safir_error(500, "internal_error"))

    with pytest.raises(ProjectCreationError):
        await submit_docverse_technote(
            FakeGitHubClient(), alert_webhook=ALERT_WEBHOOK_URL
        )

    fields = alert_fields(alert_route.calls[-1].request)
    assert "Docverse project (may exist)" in fields
    assert fields["Docverse error type"] == "internal_error"
    assert len(fields) <= 10


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_partial_creation_is_logged_with_the_step_and_resources(
    httpx2_mock: respx.MockRouter,
    git_clone: FakeGitClone,
) -> None:
    """The abandoned-creation marker of a failure after the repository
    exists carries the failed step and every created resource, with the
    step's own error as the error.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    git_clone.push_error = RuntimeError("push failed")

    with capture_logs() as logs, pytest.raises(ProjectCreationError):
        await submit_docverse_technote(FakeGitHubClient())

    markers = [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]
    assert len(markers) == 1
    marker = markers[0]
    assert marker["log_level"] == "error"
    assert marker["template"] == "technote_docverse"
    assert marker["user"] == USER_ID
    assert marker["failed_step"] == "push"
    assert marker["error_type"] == "RuntimeError"
    assert marker["error"] == "push failed"
    assert marker["github_repo_url"] == DOCVERSE_REPO_URL
    assert marker["gafaelfawr_project_id"] == 42
    assert marker["gafaelfawr_username"] == GAFAELFAWR_USERNAME
    assert marker["docverse_org"] == "rubin"
    assert marker["docverse_slug"] == DOCVERSE_SLUG
    assert marker["docverse_published_url"] == DOCVERSE_PUBLISHED_URL
    assert "ltd_product_slug" not in marker


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_partial_creation_log_carries_the_service_error_type(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A Gafaelfawr failure's marker log carries Gafaelfawr's error type
    alongside the failed step and the repository.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    mock_gafaelfawr(
        httpx2_mock, response=safir_error(409, "github_project_overlap")
    )

    with capture_logs() as logs, pytest.raises(ProjectCreationError):
        await submit_docverse_technote(FakeGitHubClient())

    markers = [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]
    assert len(markers) == 1
    assert markers[0]["failed_step"] == "provision_gafaelfawr_project"
    assert markers[0]["error_type"] == "GafaelfawrApiError"
    assert markers[0]["gafaelfawr_error_type"] == "github_project_overlap"
    assert markers[0]["github_repo_url"] == DOCVERSE_REPO_URL
    assert "gafaelfawr_project_id" not in markers[0]
    # Gafaelfawr refused the project, so nothing may exist.
    assert not any(key.startswith("may_exist_") for key in markers[0])


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_partial_creation_log_names_what_may_exist(
    httpx2_mock: respx.MockRouter,
) -> None:
    """The abandoned-creation marker names a Docverse project whose request
    timed out apart from the created resources, as one that may exist.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with capture_logs() as logs, pytest.raises(ProjectCreationError):
        await submit_with_unconfirmed_resource("docverse", httpx2_mock)

    markers = [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]
    assert len(markers) == 1
    marker = markers[0]
    assert marker["failed_step"] == "create_docverse_project"
    assert marker["error_type"] == "ReadTimeout"
    assert marker["github_repo_url"] == DOCVERSE_REPO_URL
    assert marker["gafaelfawr_username"] == GAFAELFAWR_USERNAME
    assert marker["may_exist_docverse_org"] == "rubin"
    assert marker["may_exist_docverse_slug"] == DOCVERSE_SLUG
    assert "docverse_slug" not in marker
    assert "may_exist_gafaelfawr_username" not in marker


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_preflight_failure_still_says_nothing_was_created(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A Docverse outage in preflight is no partial creation: the user still
    hears that nothing was created, and neither the alert nor the marker
    log names a failed step.
    """
    github_client = FakeGitHubClient()
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)
    mock_docverse_preflight(httpx2_mock, organization=httpx.Response(503))

    with capture_logs() as logs, pytest.raises(DocverseApiError):
        await submit_docverse_technote(
            github_client, alert_webhook=ALERT_WEBHOOK_URL
        )

    assert github_client.created == []
    report = route.calls[-1].request.content.decode()
    assert "Nothing was created" in report
    assert "Failed step" not in alert_fields(alert_route.calls[-1].request)
    markers = [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]
    assert len(markers) == 1
    assert markers[0]["error_type"] == "DocverseApiError"
    assert "failed_step" not in markers[0]


async def submit_technote(
    github_client: FakeGitHubClient, *, alert_webhook: str | None = None
) -> None:
    """Submit a technote modal for the unannotated ``technote_rst``
    template, which registers with LSST the Docs.
    """
    await submit_project(
        "technote_rst",
        github_client=github_client,
        modal_values=dict(TECHNOTE_MODAL_VALUES),
        alert_webhook=alert_webhook,
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_recovered_serial_number_race_alerts_no_one(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A technote number taken by another creation is an ordinary race:
    the technote is created with the next number and the user gets the
    usual reply, without an operator alert.
    """
    github_client = FakeGitHubClient()
    github_client.taken = {"testn-001"}
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_ltd_keeper(httpx2_mock, slug="testn-002")

    await submit_technote(github_client, alert_webhook=ALERT_WEBHOOK_URL)

    assert alert_route.call_count == 0
    report = route.calls[-1].request.content.decode()
    assert "Your new project is ready!" in report
    assert "https://github.com/lsst-sqre-testing/testn-002" in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_no_free_serial_number_tells_the_user_nothing_was_created(
    httpx2_mock: respx.MockRouter,
) -> None:
    """When every technote number tried is taken, the user hears that no
    free number was found, which numbers were tried, and that nothing was
    created, and the error propagates.
    """
    github_client = FakeGitHubClient()
    github_client.taken = {"testn-001", "testn-002", "testn-003"}
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    with pytest.raises(NoFreeSerialNumberError):
        await submit_technote(github_client, alert_webhook=ALERT_WEBHOOK_URL)

    assert github_client.created == []
    # The opening status update, then the report -- and nothing after it.
    assert route.call_count == 2
    report = route.calls[-1].request.content.decode()
    assert "free document number" in report
    assert "`testn-001`, `testn-002` and `testn-003`" in report
    assert "No project was created" in report
    assert "operators have been notified" in report
    assert "A test technote" in report
    assert "Sorry, something went wrong" not in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_no_free_serial_number_alerts_the_operator_with_the_numbers(
    httpx2_mock: respx.MockRouter,
) -> None:
    """The operator gets the abandoned-creation alert, with the serial
    numbers that were tried and why each was skipped, and the marker log
    records the error.
    """
    github_client = FakeGitHubClient()
    github_client.taken = {"testn-001", "testn-002", "testn-003"}
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    with capture_logs() as logs, pytest.raises(NoFreeSerialNumberError):
        await submit_technote(github_client, alert_webhook=ALERT_WEBHOOK_URL)

    assert alert_route.call_count == 1
    request = alert_route.calls[-1].request
    fields = alert_fields(request)
    assert fields["Template"] == "technote_rst"
    assert fields["Serial numbers tried"] == (
        "001: GitHub name conflict\n"
        "002: GitHub name conflict\n"
        "003: GitHub name conflict"
    )
    alert = request.content.decode()
    assert "Abandoned" in alert
    assert "NoFreeSerialNumberError" in alert
    assert "testn-001 (GitHub name conflict)" in alert
    markers = [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]
    assert len(markers) == 1
    assert markers[0]["error_type"] == "NoFreeSerialNumberError"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_taken_repository_name_tells_the_user_it_exists(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A repository name the user chose that already exists on GitHub stops
    the creation: the user hears that the name exists and that nothing was
    created, and the submission ends without an error.
    """
    github_client = FakeGitHubClient()
    github_client.taken = {"testapp"}
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    await submit_project(
        "safir_fastapi_app",
        github_client=github_client,
        modal_values=dict(MODAL_VALUES),
    )

    assert github_client.created == []
    # The opening status update, then the report -- and nothing after it.
    assert route.call_count == 2
    report = route.calls[-1].request.content.decode()
    assert "repository name `testapp` already exists" in report
    assert "`lsst-sqre`" in report
    assert "No project was created" in report
    assert "different name" in report
    assert "A test application." in report
    assert "Sorry, something went wrong" not in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_taken_repository_name_logs_a_warning_without_an_alert(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A taken name the user chose is theirs to change, so it is logged as
    a warning naming the repository, without an operator alert or an
    abandoned-creation marker.
    """
    github_client = FakeGitHubClient()
    github_client.taken = {"testapp"}
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    with capture_logs() as logs:
        await submit_project(
            "safir_fastapi_app",
            github_client=github_client,
            modal_values=dict(MODAL_VALUES),
            alert_webhook=ALERT_WEBHOOK_URL,
        )

    assert alert_route.call_count == 0
    events = [
        entry for entry in logs if entry["event"] == "github_repo_name_taken"
    ]
    assert len(events) == 1
    assert events[0]["log_level"] == "warning"
    assert events[0]["template"] == "safir_fastapi_app"
    assert events[0]["user"] == USER_ID
    assert events[0]["github_repo"] == "lsst-sqre/testapp"
    assert not [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_skipped_docverse_slug_alerts_the_operator_and_succeeds(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A technote number skipped because its Docverse slug is taken doesn't
    stop the creation: the user gets the usual reply for the next number,
    and the operators get an informational alert about the skipped slug,
    not an abandoned-creation alert.
    """
    github_client = FakeGitHubClient()
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)
    mock_docverse_preflight(
        httpx2_mock, project=taken_docverse_project(deleted=True)
    )
    mock_docverse_slug(httpx2_mock, "testn-002")

    await submit_docverse_technote(
        github_client, alert_webhook=ALERT_WEBHOOK_URL
    )

    report = route.calls[-1].request.content.decode()
    assert "Your new project is ready!" in report
    assert "https://github.com/lsst-sqre-testing/testn-002" in report
    assert alert_route.call_count == 1
    request = alert_route.calls[0].request
    alert = request.content.decode()
    assert "skipped serial number 001" in alert
    assert "soft-deleted project" in alert
    assert "Abandoned" not in alert
    assert alert_fields(request)["User"] == USER_ID


async def submit_docverse_technote_without_a_free_number(
    httpx2_mock: respx.MockRouter, *, alert_webhook: str | None = None
) -> None:
    """Submit a Docverse technote modal whose every number tried is taken:
    ``testn-001`` by a project in Docverse, ``testn-002`` by another
    creation on GitHub, and ``testn-003`` by a soft-deleted project in
    Docverse.
    """
    github_client = FakeGitHubClient()
    github_client.taken = {"testn-002"}
    mock_docverse(httpx2_mock)
    mock_docverse_preflight(httpx2_mock, project=taken_docverse_project())
    mock_docverse_slug(httpx2_mock, "testn-002")
    mock_docverse_slug(
        httpx2_mock,
        "testn-003",
        project=taken_docverse_project(slug="testn-003", deleted=True),
    )
    await submit_docverse_technote(github_client, alert_webhook=alert_webhook)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_no_free_serial_number_tells_the_user_why_each_was_taken(
    httpx2_mock: respx.MockRouter,
) -> None:
    """When numbers are skipped for Docverse slugs as well as GitHub names,
    the user hears, for each name tried, where it was already taken, and
    that nothing was created.
    """
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    with pytest.raises(NoFreeSerialNumberError):
        await submit_docverse_technote_without_a_free_number(
            httpx2_mock, alert_webhook=ALERT_WEBHOOK_URL
        )

    # The opening status update, then the report -- and nothing after it.
    assert route.call_count == 2
    report = json.loads(route.calls[-1].request.content)
    detail = report["blocks"][0]["text"]["text"]
    assert "free document number" in detail
    assert "`testn-001`, `testn-002` and `testn-003`" in detail
    assert (
        "`testn-001`: a project in the `rubin` organization on Docverse"
    ) in detail
    assert (
        "`testn-002`: a repository in the `lsst-sqre-testing` GitHub "
        "organization"
    ) in detail
    assert (
        "`testn-003`: a deleted project in the `rubin` organization on "
        "Docverse"
    ) in detail
    assert "No project was created" in detail
    assert "GitHub already had a repository with each" not in detail


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_no_free_serial_number_alert_says_why_each_was_skipped(
    httpx2_mock: respx.MockRouter,
) -> None:
    """Each number skipped for its Docverse slug gets its own informational
    alert, and the abandoned-creation alert lists every number tried with
    why it was skipped.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    with pytest.raises(NoFreeSerialNumberError):
        await submit_docverse_technote_without_a_free_number(
            httpx2_mock, alert_webhook=ALERT_WEBHOOK_URL
        )

    # One alert for each Docverse skip, then the abandoned creation.
    assert alert_route.call_count == 3
    skipped_slugs = [
        alert_fields(call.request)["Skipped slug"]
        for call in alert_route.calls[:2]
    ]
    assert skipped_slugs == ["testn-001", "testn-003"]
    request = alert_route.calls[-1].request
    assert "Abandoned" in request.content.decode()
    assert alert_fields(request)["Serial numbers tried"] == (
        "001: Docverse slug taken in rubin\n"
        "002: GitHub name conflict\n"
        "003: Docverse slug taken in rubin by a soft-deleted project"
    )


SLACK_SECTION_TEXT_LIMIT = 3000
"""Slack's limit on the text of a section block, in characters."""

SLACK_BLOCKS_LIMIT = 50
"""Slack's limit on the number of blocks in a message."""

LONG_VALUE = 'A "quoted" line, a back\\slash and a line break.\n' * 64
"""A textarea value over 3000 characters, even before JSON escapes its
quotes, backslashes and line breaks for the dump of submitted values.
"""


def checked_blocks(request: httpx.Request) -> list[dict[str, Any]]:
    """Get the blocks of a Slack message, checking that Slack accepts their
    number and the length of each one's text.
    """
    blocks: list[dict[str, Any]] = json.loads(request.content)["blocks"]
    assert len(blocks) <= SLACK_BLOCKS_LIMIT
    for block in blocks:
        assert len(block["text"]["text"]) <= SLACK_SECTION_TEXT_LIMIT
    return blocks


def submitted_values_dump(blocks: list[dict[str, Any]]) -> str:
    """Join the code blocks of a failure message back into the dump of the
    submitted values, without its line breaks.

    The dump may be split between lines or inside a line, so line breaks are
    dropped to compare what it says.
    """
    code = [
        text.removeprefix("```\n").removesuffix("\n```")
        for block in blocks
        if (text := block["text"]["text"]).startswith("```")
    ]
    return "".join(code).replace("\n", "")


def escaped(value: str) -> str:
    """Render a value as it appears in the dump of submitted values."""
    return json.dumps(value, ensure_ascii=False)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_long_values_still_report_a_partial_creation(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A submitted value too long for one Slack block doesn't cost the
    report of a creation that failed after its repository was created: the
    marker log and the operator alert name the repository, and the user's
    message carries every value, split across blocks Slack accepts.
    """
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)
    mock_gafaelfawr(httpx2_mock, response=safir_error(404, "not_found"))

    with capture_logs() as logs, pytest.raises(ProjectCreationError):
        await submit_docverse_technote(
            FakeGitHubClient(),
            alert_webhook=ALERT_WEBHOOK_URL,
            modal_values=DOCVERSE_MODAL_VALUES | {"description": LONG_VALUE},
        )

    markers = [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]
    assert len(markers) == 1
    assert markers[0]["failed_step"] == "provision_gafaelfawr_project"
    assert markers[0]["github_repo_url"] == DOCVERSE_REPO_URL
    assert alert_route.call_count == 1
    fields = alert_fields(alert_route.calls[-1].request)
    assert fields["Repository"] == DOCVERSE_REPO_URL
    # The opening status update, then the report.
    assert route.call_count == 2
    blocks = checked_blocks(route.calls[-1].request)
    assert DOCVERSE_REPO_URL in blocks[0]["text"]["text"]
    assert escaped(LONG_VALUE) in submitted_values_dump(blocks)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_long_values_still_report_a_preflight_failure(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A submitted value too long for one Slack block doesn't cost the
    report of a preflight failure: the marker log and the operator alert
    are there, and the user's message carries every value.
    """
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)
    mock_docverse_preflight(
        httpx2_mock, organization=safir_error(404, "not_found")
    )

    with (
        capture_logs() as logs,
        pytest.raises(DocverseOrganizationUnavailableError),
    ):
        await submit_docverse_technote(
            FakeGitHubClient(),
            alert_webhook=ALERT_WEBHOOK_URL,
            modal_values=DOCVERSE_MODAL_VALUES | {"description": LONG_VALUE},
        )

    markers = [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]
    assert len(markers) == 1
    assert markers[0]["error_type"] == "DocverseOrganizationUnavailableError"
    assert alert_route.call_count == 1
    # The opening status update, then the report.
    assert route.call_count == 2
    blocks = checked_blocks(route.calls[-1].request)
    assert "No project was created" in blocks[0]["text"]["text"]
    assert escaped(LONG_VALUE) in submitted_values_dump(blocks)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_long_values_still_report_a_taken_repository_name(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A submitted value too long for one Slack block doesn't cost the user
    the message that the repository name they chose is taken.
    """
    github_client = FakeGitHubClient()
    github_client.taken = {"testapp"}
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with capture_logs() as logs:
        await submit_project(
            "safir_fastapi_app",
            github_client=github_client,
            modal_values=MODAL_VALUES | {"summary": LONG_VALUE},
        )

    assert [
        entry for entry in logs if entry["event"] == "github_repo_name_taken"
    ]
    # The opening status update, then the report.
    assert route.call_count == 2
    blocks = checked_blocks(route.calls[-1].request)
    assert "`testapp` already exists" in blocks[0]["text"]["text"]
    assert escaped(LONG_VALUE) in submitted_values_dump(blocks)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_long_values_still_report_a_taken_docverse_slug(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A submitted value too long for one Slack block doesn't cost the user
    the message that the document name they chose is taken in Docverse.
    """
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    mock_docverse_preflight(
        httpx2_mock,
        slug=DOCVERSE_DOCUMENT_SLUG,
        project=taken_docverse_project(slug=DOCVERSE_DOCUMENT_SLUG),
    )

    with capture_logs() as logs:
        await submit_docverse_document(
            FakeGitHubClient(),
            modal_values=DOCVERSE_DOCUMENT_MODAL_VALUES
            | {"description": LONG_VALUE},
        )

    assert [entry for entry in logs if entry["event"] == "docverse_slug_taken"]
    # The opening status update, then the report.
    assert route.call_count == 2
    blocks = checked_blocks(route.calls[-1].request)
    assert "already in use in Docverse" in blocks[0]["text"]["text"]
    assert escaped(LONG_VALUE) in submitted_values_dump(blocks)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_long_values_still_report_an_unknown_author_id(
    httpx2_mock: respx.MockRouter,
) -> None:
    """A submitted value too long for one Slack block doesn't cost the user
    their guidance for an unknown author ID, nor the operator the alert.
    """
    httpx2_mock.get(AUTHOR_LOOKUP_URL).mock(return_value=httpx.Response(404))
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )

    with capture_logs() as logs:
        await submit_author_lookup_technote(
            alert_webhook=ALERT_WEBHOOK_URL,
            modal_values=AUTHOR_MODAL_VALUES | {"description": LONG_VALUE},
        )

    assert [entry for entry in logs if entry["event"] == "author_id_not_found"]
    assert alert_route.call_count == 1
    # The opening status update, then the guidance.
    assert route.call_count == 2
    blocks = checked_blocks(route.calls[-1].request)
    assert "authordb.yaml" in blocks[0]["text"]["text"]
    assert escaped(LONG_VALUE) in submitted_values_dump(blocks)


SLACK_MESSAGE_BLOCKS_TEXT_BUDGET = 12_000
"""How much text the blocks of one message may add up to, in characters.

Slack refuses a message whose blocks add up to too much text
(``msg_blocks_too_long``) without documenting where the limit is; it has
been seen at around 13,200 characters.
"""


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_too_many_long_values_are_visibly_cut_off(
    httpx2_mock: respx.MockRouter,
) -> None:
    """Values too long to show in one Slack message, even split across
    blocks, are cut off with a note saying so, and the message stays small
    enough for Slack to accept.
    """
    github_client = FakeGitHubClient()
    github_client.taken = {"testapp"}
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    long_values = {f"field_{i:02d}": LONG_VALUE for i in range(20)}

    await submit_project(
        "safir_fastapi_app",
        github_client=github_client,
        modal_values=MODAL_VALUES | long_values,
    )

    blocks = checked_blocks(route.calls[-1].request)
    texts = [block["text"]["text"] for block in blocks]
    assert sum(len(text) for text in texts) <= SLACK_MESSAGE_BLOCKS_TEXT_BUDGET
    assert "`testapp` already exists" in texts[0]
    # The values that fit are still there, starting from the first.
    assert escaped("A test application.") in submitted_values_dump(blocks)
    assert "too long to show in full" in texts[-1]


def explode(*args: Any, **kwargs: Any) -> NoReturn:
    """Stand in for a user-message formatter with a bug."""
    raise RuntimeError("formatting exploded")


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_failing_user_message_leaves_the_log_and_the_alert(
    httpx2_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bug building the user's message costs the operator neither the
    marker log nor the alert, and doesn't mask the error that abandoned the
    creation: it is logged as an error of its own.
    """
    monkeypatch.setattr(
        SlackViewService, "_format_partial_creation_message", explode
    )
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)
    mock_gafaelfawr(httpx2_mock, response=safir_error(404, "not_found"))

    with (
        capture_logs() as logs,
        pytest.raises(ProjectCreationError) as exc_info,
    ):
        await submit_docverse_technote(
            FakeGitHubClient(), alert_webhook=ALERT_WEBHOOK_URL
        )

    assert exc_info.value.step is CreationStep.provision_gafaelfawr_project
    markers = [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]
    assert len(markers) == 1
    assert markers[0]["failed_step"] == "provision_gafaelfawr_project"
    assert markers[0]["github_repo_url"] == DOCVERSE_REPO_URL
    assert alert_route.call_count == 1
    fields = alert_fields(alert_route.calls[-1].request)
    assert fields["Repository"] == DOCVERSE_REPO_URL
    failures = [
        entry
        for entry in logs
        if entry["event"] == "slack_failure_report_format_failed"
    ]
    assert len(failures) == 1
    assert failures[0]["log_level"] == "error"
    assert failures[0]["template"] == "technote_docverse"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_failing_user_message_falls_back_to_a_generic_one(
    httpx2_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the user's message can't be built, they still hear that
    something went wrong, rather than being left with "I'm creating your new
    project...", and nothing in it claims that nothing was created.
    """
    monkeypatch.setattr(
        SlackViewService, "_format_partial_creation_message", explode
    )
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    mock_gafaelfawr(httpx2_mock, response=safir_error(404, "not_found"))

    with pytest.raises(ProjectCreationError):
        await submit_docverse_technote(FakeGitHubClient())

    # The opening status update, then the fallback report.
    assert route.call_count == 2
    blocks = checked_blocks(route.calls[-1].request)
    report = blocks[0]["text"]["text"]
    assert "Sorry, something went wrong" in report
    assert "technote_docverse" in report
    assert "#dm-square" in report
    assert "othing was created" not in report
    assert "No project was created" not in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_failing_user_message_for_a_taken_name_is_logged(
    httpx2_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bug building the message for a taken repository name leaves its
    warning in place and ends the submission without an error, as a taken
    name always does, with the bug logged as an error of its own.
    """
    monkeypatch.setattr(
        SlackViewService, "_format_github_repo_name_taken_message", explode
    )
    github_client = FakeGitHubClient()
    github_client.taken = {"testapp"}
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with capture_logs() as logs:
        await submit_project(
            "safir_fastapi_app",
            github_client=github_client,
            modal_values=dict(MODAL_VALUES),
        )

    events = [entry["event"] for entry in logs]
    assert "github_repo_name_taken" in events
    assert "slack_failure_report_format_failed" in events
    # The opening status update, then the fallback report.
    assert route.call_count == 2
    report = route.calls[-1].request.content.decode()
    assert "Sorry, something went wrong" in report


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_unexpected_delivery_error_does_not_mask_the_original_error(
    httpx2_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unexpected error delivering the user's message, beyond the Slack
    failures the fallback to a new message handles, is logged as an error
    and swallowed, so the error that abandoned the creation still
    propagates, after its marker log and operator alert.
    """

    async def broken_post(*args: Any, **kwargs: Any) -> NoReturn:
        raise RuntimeError("delivery exploded")

    monkeypatch.setattr(
        SlackWebApiClient, "send_chat_post_message", broken_post
    )
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        side_effect=httpx2.ReadTimeout("timed out")
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)
    mock_gafaelfawr(httpx2_mock, response=safir_error(404, "not_found"))

    with capture_logs() as logs, pytest.raises(ProjectCreationError):
        await submit_docverse_technote(
            FakeGitHubClient(), alert_webhook=ALERT_WEBHOOK_URL
        )

    markers = [
        entry
        for entry in logs
        if entry["event"] == "project_creation_abandoned"
    ]
    assert len(markers) == 1
    assert markers[0]["github_repo_url"] == DOCVERSE_REPO_URL
    assert alert_route.call_count == 1
    errors = [
        entry
        for entry in logs
        if entry["event"] == "slack_failure_report_error"
    ]
    assert len(errors) == 1
    assert errors[0]["log_level"] == "error"
