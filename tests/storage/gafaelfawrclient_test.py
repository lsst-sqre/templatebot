"""Tests for the Gafaelfawr GitHub project client."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx
import httpx2
import pytest
import pytest_asyncio
import respx
import structlog
from pydantic import SecretStr
from rubin.repertoire import DiscoveryClient

from templatebot.storage.gafaelfawrclient import (
    GafaelfawrApiError,
    GafaelfawrClient,
    GafaelfawrNotDiscoveredError,
    derive_github_bot_username,
)
from templatebot.storage.retry import MAX_ATTEMPTS
from tests.support.docverse import REPERTOIRE_URL, mock_discovery
from tests.support.gafaelfawr import GAFAELFAWR_API_URL, github_project_json

PROVISION_URL = (
    f"{GAFAELFAWR_API_URL}/github/project-templates/technote/projects"
)
REPOSITORY = "lsst-sqre-testing/testn-001"
REPOSITORY_ID = 1296269
OWNER_ID = 9919


def provisioned_response(status_code: int = 201) -> httpx.Response:
    """Build Gafaelfawr's response to provisioning the technote's project.

    Parameters
    ----------
    status_code
        201 if the project was created, 200 if it already existed.
    """
    headers = (
        {"Location": f"{GAFAELFAWR_API_URL}/github/projects/42"}
        if status_code == 201
        else {}
    )
    return httpx.Response(
        status_code,
        headers=headers,
        json=github_project_json(
            template="technote",
            repository=REPOSITORY,
            repository_id=REPOSITORY_ID,
            repository_owner_id=OWNER_ID,
            description="A technote",
            requested_by="slack:U12345678",
        ),
    )


async def provision(client: GafaelfawrClient) -> None:
    """Provision the technote's project, ignoring the result."""
    await client.provision_github_project(
        template="technote",
        repository=REPOSITORY,
        description="A technote",
        requested_by="slack:U12345678",
    )


@pytest_asyncio.fixture
async def client() -> AsyncIterator[GafaelfawrClient]:
    """Return a Gafaelfawr client that discovers Gafaelfawr at the mocked
    Repertoire.
    """
    logger = structlog.get_logger("templatebot")
    async with httpx2.AsyncClient() as http_client:
        yield GafaelfawrClient(
            http_client=http_client,
            discovery_client=DiscoveryClient(
                http_client, base_url=REPERTOIRE_URL
            ),
            token=SecretStr("gt-token"),
            logger=logger,
        )


@pytest.mark.asyncio
async def test_provision_posts_to_the_discovered_url(
    httpx2_mock: respx.MockRouter, client: GafaelfawrClient
) -> None:
    """A project is provisioned from its template at the Gafaelfawr API that
    service discovery names, authenticated with templatebot's token.
    """
    mock_discovery(httpx2_mock)
    route = httpx2_mock.post(PROVISION_URL).mock(
        return_value=provisioned_response()
    )

    provisioned = await client.provision_github_project(
        template="technote",
        repository=REPOSITORY,
        description="A technote",
        requested_by="slack:U12345678",
    )

    assert route.call_count == 1
    request = route.calls[0].request
    assert request.headers["Authorization"] == "Bearer gt-token"
    assert json.loads(request.content) == {
        "repository": REPOSITORY,
        "description": "A technote",
        "requested_by": "slack:U12345678",
    }
    assert provisioned.created is True
    project = provisioned.project
    assert project.id == 42
    assert project.template == "technote"
    assert project.username == "bot-gh-lsst-sqre-testing-testn-001"
    assert project.repository == REPOSITORY
    assert project.repository_id == REPOSITORY_ID
    assert project.repository_owner_id == OWNER_ID
    assert project.scopes == [
        "exec:docverse",
        "exec:linkcheck",
        "write:intersphinx",
    ]
    assert [group.name for group in project.groups] == ["g_docverse_uploaders"]


@pytest.mark.asyncio
async def test_provision_an_existing_project_is_success(
    httpx2_mock: respx.MockRouter, client: GafaelfawrClient
) -> None:
    """A 200 means the repository was already provisioned from the same
    template, which is success too, recorded as not created.
    """
    mock_discovery(httpx2_mock)
    route = httpx2_mock.post(PROVISION_URL).mock(
        return_value=provisioned_response(200)
    )

    provisioned = await client.provision_github_project(
        template="technote",
        repository=REPOSITORY,
        description="A technote",
        requested_by="slack:U12345678",
    )

    assert route.call_count == 1
    assert provisioned.created is False
    assert provisioned.project.id == 42
    assert provisioned.project.repository_id == REPOSITORY_ID


@dataclass(frozen=True)
class ErrorCase:
    """A Gafaelfawr error response and what the typed error should carry."""

    status_code: int
    """The response's HTTP status."""

    error_type: str | None
    """The Gafaelfawr error type in the response, or `None` for an error
    without one.
    """

    message: str
    """The error message in the response."""


def error_case(
    status_code: int, error_type: str | None, message: str
) -> ErrorCase:
    """Build an error case."""
    return ErrorCase(
        status_code=status_code, error_type=error_type, message=message
    )


ERROR_CASES = [
    pytest.param(
        error_case(403, "permission_denied", "Permission denied"),
        id="403-permission-denied",
    ),
    pytest.param(
        error_case(404, "not_found", "Template technote not found"),
        id="404-template-missing",
    ),
    pytest.param(
        error_case(404, None, "Not Found"),
        id="404-exchange-not-configured",
    ),
    pytest.param(
        error_case(409, "template_disabled", "Template is disabled"),
        id="409-template-disabled",
    ),
    pytest.param(
        error_case(409, "github_project_overlap", "Overlaps project 7"),
        id="409-github-project-overlap",
    ),
    pytest.param(
        error_case(409, "duplicate_username", "Username already used"),
        id="409-duplicate-username",
    ),
    pytest.param(
        error_case(422, "unknown_repository", "Repository not found"),
        id="422-unknown-repository",
    ),
    pytest.param(
        error_case(422, "repository_not_allowed", "Owner not allowed"),
        id="422-repository-not-allowed",
    ),
    pytest.param(
        error_case(422, "invalid_username", "Invalid username"),
        id="422-invalid-username",
    ),
]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
@pytest.mark.parametrize("case", ERROR_CASES)
async def test_provision_raises_a_typed_error(
    case: ErrorCase,
    httpx2_mock: respx.MockRouter,
    client: GafaelfawrClient,
) -> None:
    """A rejected provisioning raises an error carrying Gafaelfawr's status
    code, error type and message, so an operator alert shows them. A client
    error is never retried.
    """
    mock_discovery(httpx2_mock)
    detail: str | list[dict[str, str]] = (
        [{"msg": case.message, "type": case.error_type}]
        if case.error_type is not None
        else case.message
    )
    route = httpx2_mock.post(PROVISION_URL).mock(
        return_value=httpx.Response(case.status_code, json={"detail": detail})
    )

    with pytest.raises(GafaelfawrApiError) as exc_info:
        await provision(client)

    assert exc_info.value.status_code == case.status_code
    assert exc_info.value.error_type == case.error_type
    assert exc_info.value.method == "POST"
    assert exc_info.value.url == PROVISION_URL
    assert case.message in str(exc_info.value)
    if case.error_type is not None:
        assert case.error_type in str(exc_info.value)
    assert route.call_count == 1


def github_unavailable() -> httpx.Response:
    """Build Gafaelfawr's response when it cannot reach GitHub."""
    return httpx.Response(
        502,
        json={
            "detail": [
                {
                    "msg": "GitHub lookup failed, retry later",
                    "type": "github_unavailable",
                }
            ]
        },
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_provision_retries_github_unavailable(
    httpx2_mock: respx.MockRouter, client: GafaelfawrClient
) -> None:
    """Provisioning is idempotent, so a 502 ``github_unavailable`` is
    retried, and the project from the retry is returned.
    """
    mock_discovery(httpx2_mock)
    route = httpx2_mock.post(PROVISION_URL).mock(
        side_effect=[github_unavailable(), provisioned_response()]
    )

    provisioned = await client.provision_github_project(
        template="technote",
        repository=REPOSITORY,
        description="A technote",
        requested_by="slack:U12345678",
    )

    assert route.call_count == 2
    assert provisioned.created is True
    assert provisioned.project.id == 42


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_provision_retries_a_transport_error(
    httpx2_mock: respx.MockRouter, client: GafaelfawrClient
) -> None:
    """A request that timed out may have provisioned the project, which the
    retry then gets back with a 200.
    """
    mock_discovery(httpx2_mock)
    route = httpx2_mock.post(PROVISION_URL).mock(
        side_effect=[
            httpx2.ReadTimeout("timed out"),
            provisioned_response(200),
        ]
    )

    provisioned = await client.provision_github_project(
        template="technote",
        repository=REPOSITORY,
        description="A technote",
        requested_by="slack:U12345678",
    )

    assert route.call_count == 2
    assert provisioned.created is False


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_provision_raises_once_retries_are_exhausted(
    httpx2_mock: respx.MockRouter, client: GafaelfawrClient
) -> None:
    """If GitHub stays unavailable, the typed error carries the 502 and
    Gafaelfawr's error type once every attempt has failed.
    """
    mock_discovery(httpx2_mock)
    route = httpx2_mock.post(PROVISION_URL).mock(
        side_effect=[github_unavailable() for _ in range(MAX_ATTEMPTS)]
    )

    with pytest.raises(GafaelfawrApiError) as exc_info:
        await provision(client)

    assert route.call_count == MAX_ATTEMPTS
    assert exc_info.value.status_code == 502
    assert exc_info.value.error_type == "github_unavailable"
    assert "GitHub lookup failed" in str(exc_info.value)


@pytest.mark.asyncio
async def test_gafaelfawr_missing_from_discovery(
    httpx2_mock: respx.MockRouter, client: GafaelfawrClient
) -> None:
    """If service discovery doesn't list version v1 of Gafaelfawr's API,
    nothing is sent to it and the error says Gafaelfawr could not be found.
    """
    mock_discovery(httpx2_mock, gafaelfawr=False)
    route = httpx2_mock.post(PROVISION_URL).mock(
        return_value=provisioned_response()
    )

    with pytest.raises(GafaelfawrNotDiscoveredError) as exc_info:
        await provision(client)

    assert "gafaelfawr" in str(exc_info.value)
    assert route.call_count == 0


@pytest.mark.parametrize(
    ("repository", "username"),
    [
        ("lsst-sqre-testing/testn-001", "bot-gh-lsst-sqre-testing-testn-001"),
        ("LSST-SQRE/My_Docs", "bot-gh-lsst-sqre-my-docs"),
        ("lsst/pipe_tasks", "bot-gh-lsst-pipe-tasks"),
        ("lsst-sqre/x..y--z", "bot-gh-lsst-sqre-x-y-z"),
        ("lsst-sqre/.github", "bot-gh-lsst-sqre-github"),
        ("lsst-sqre/docs-", "bot-gh-lsst-sqre-docs"),
    ],
)
def test_github_bot_username_is_derived_as_gafaelfawr_does(
    repository: str, username: str
) -> None:
    """The bot username is ``bot-gh-`` and the repository lowercased, with
    each run of characters other than letters and digits a single hyphen,
    and none at either end.
    """
    assert derive_github_bot_username(repository) == username
