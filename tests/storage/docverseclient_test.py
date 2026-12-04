"""Tests for the Docverse API client."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx
import structlog
from docverse.models import ProjectCreate, ProjectGitHubBindingCreate
from pydantic import SecretStr
from rubin.repertoire import DiscoveryClient

from templatebot.storage.docverseclient import (
    DocverseApiError,
    DocverseClient,
    DocverseNotDiscoveredError,
)
from tests.support.docverse import (
    DOCVERSE_API_URL,
    REPERTOIRE_URL,
    mock_discovery,
    project_json,
)

PROJECTS_URL = f"{DOCVERSE_API_URL}/orgs/rubin/projects"
PUBLISHED_URL = "https://testn-001.lsst.io/"


def technote_project() -> ProjectCreate:
    """Build the request to create a technote's Docverse project."""
    return ProjectCreate(
        slug="testn-001",
        title="A technote",
        github=ProjectGitHubBindingCreate(
            owner="lsst-sqre-testing", repo="testn-001"
        ),
    )


def created_response() -> httpx.Response:
    """Build Docverse's response to creating the technote's project."""
    return httpx.Response(
        201,
        headers={"Location": f"{PROJECTS_URL}/testn-001"},
        json=project_json(
            org="rubin",
            slug="testn-001",
            title="A technote",
            owner="lsst-sqre-testing",
            published_url=PUBLISHED_URL,
        ),
    )


@pytest_asyncio.fixture
async def client() -> AsyncIterator[DocverseClient]:
    """Return a Docverse client that discovers Docverse at the mocked
    Repertoire.
    """
    logger = structlog.get_logger("templatebot")
    async with httpx.AsyncClient() as http_client:
        yield DocverseClient(
            http_client=http_client,
            discovery_client=DiscoveryClient(
                http_client, base_url=REPERTOIRE_URL
            ),
            token=SecretStr("gt-token"),
            logger=logger,
        )


@pytest.mark.asyncio
async def test_create_project_posts_to_the_discovered_url(
    respx_mock: respx.MockRouter, client: DocverseClient
) -> None:
    """A project is created in its organization at the Docverse API that
    service discovery names, authenticated with templatebot's token.
    """
    mock_discovery(respx_mock)
    route = respx_mock.post(PROJECTS_URL).mock(return_value=created_response())

    project = await client.create_project(
        org="rubin", project=technote_project()
    )

    assert route.call_count == 1
    request = route.calls[0].request
    assert request.headers["Authorization"] == "Bearer gt-token"
    assert json.loads(request.content) == {
        "slug": "testn-001",
        "title": "A technote",
        "github": {"owner": "lsst-sqre-testing", "repo": "testn-001"},
    }
    assert project.slug == "testn-001"
    assert project.default_edition is not None
    assert project.default_edition.published_url == PUBLISHED_URL


@dataclass(frozen=True)
class ErrorCase:
    """A Docverse error response and what the typed error should carry."""

    status_code: int
    """The response's HTTP status."""

    body: dict[str, Any] | None
    """The JSON error body, or `None` for a body that isn't JSON."""

    error_type: str | None
    """The Docverse error type the typed error should carry."""

    message: str
    """Text the typed error's message should contain."""


ERROR_CASES = [
    pytest.param(
        ErrorCase(
            status_code=403,
            body={
                "detail": [
                    {
                        "msg": "Requires the admin role",
                        "type": "permission_denied",
                    }
                ]
            },
            error_type="permission_denied",
            message="Requires the admin role",
        ),
        id="403-permission-denied",
    ),
    pytest.param(
        ErrorCase(
            status_code=404,
            body={
                "detail": [
                    {
                        "msg": "Organization rubin not found",
                        "type": "not_found",
                    }
                ]
            },
            error_type="not_found",
            message="Organization rubin not found",
        ),
        id="404-unknown-org",
    ),
    pytest.param(
        ErrorCase(
            status_code=409,
            body={
                "detail": [
                    {
                        "msg": "Project testn-001 already exists",
                        "type": "conflict",
                    }
                ]
            },
            error_type="conflict",
            message="Project testn-001 already exists",
        ),
        id="409-conflict",
    ),
    pytest.param(
        ErrorCase(
            status_code=422,
            body={
                "detail": [
                    {
                        "loc": ["body", "slug"],
                        "msg": "String should match pattern",
                        "type": "string_pattern_mismatch",
                    }
                ]
            },
            error_type="string_pattern_mismatch",
            message="String should match pattern",
        ),
        id="422-validation",
    ),
    pytest.param(
        ErrorCase(
            status_code=502,
            body=None,
            error_type=None,
            message="502",
        ),
        id="502-not-json",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ERROR_CASES)
async def test_create_project_raises_a_typed_error(
    case: ErrorCase,
    respx_mock: respx.MockRouter,
    client: DocverseClient,
) -> None:
    """A rejected project creation raises an error carrying Docverse's
    status code, error type and message, so an operator alert shows them.
    """
    mock_discovery(respx_mock)
    response = (
        httpx.Response(case.status_code, json=case.body)
        if case.body is not None
        else httpx.Response(case.status_code, text="<html>Bad gateway</html>")
    )
    respx_mock.post(PROJECTS_URL).mock(return_value=response)

    with pytest.raises(DocverseApiError) as exc_info:
        await client.create_project(org="rubin", project=technote_project())

    assert exc_info.value.status_code == case.status_code
    assert exc_info.value.error_type == case.error_type
    assert exc_info.value.method == "POST"
    assert exc_info.value.url == PROJECTS_URL
    assert case.message in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_create_project_is_never_retried(
    respx_mock: respx.MockRouter, client: DocverseClient
) -> None:
    """Creating a project is not idempotent, so even a transient failure is
    reported rather than retried: a retry could create the project twice or
    collide with the first attempt.
    """
    mock_discovery(respx_mock)
    route = respx_mock.post(PROJECTS_URL).mock(
        side_effect=[httpx.Response(503), created_response()]
    )

    with pytest.raises(DocverseApiError) as exc_info:
        await client.create_project(org="rubin", project=technote_project())

    assert exc_info.value.status_code == 503
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_docverse_missing_from_discovery(
    respx_mock: respx.MockRouter, client: DocverseClient
) -> None:
    """If service discovery doesn't list Docverse, nothing is sent to it and
    the error says Docverse could not be found.
    """
    mock_discovery(respx_mock, docverse=False)
    route = respx_mock.post(PROJECTS_URL).mock(return_value=created_response())

    with pytest.raises(DocverseNotDiscoveredError) as exc_info:
        await client.create_project(org="rubin", project=technote_project())

    assert "docverse" in str(exc_info.value)
    assert route.call_count == 0
