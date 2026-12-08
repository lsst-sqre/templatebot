"""Tests for the Docverse API client."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import httpx2
import pytest
import pytest_asyncio
import respx
import structlog
from docverse.models import OrgRole, ProjectCreate, ProjectGitHubBindingCreate
from pydantic import SecretStr
from rubin.repertoire import DiscoveryClient

from templatebot.storage.docverseclient import (
    DocverseApiError,
    DocverseClient,
    DocverseNotDiscoveredError,
)
from templatebot.storage.retry import MAX_ATTEMPTS
from tests.support.docverse import (
    DOCVERSE_API_URL,
    REPERTOIRE_URL,
    mock_discovery,
    organization_json,
    organization_summary_json,
    project_json,
)

ORGS_URL = f"{DOCVERSE_API_URL}/orgs"
ORG_URL = f"{ORGS_URL}/rubin"
PROJECTS_URL = f"{ORG_URL}/projects"
PROJECT_URL = f"{PROJECTS_URL}/testn-001"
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
    async with httpx2.AsyncClient() as http_client:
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
    httpx2_mock: respx.MockRouter, client: DocverseClient
) -> None:
    """A project is created in its organization at the Docverse API that
    service discovery names, authenticated with templatebot's token.
    """
    mock_discovery(httpx2_mock)
    route = httpx2_mock.post(PROJECTS_URL).mock(
        return_value=created_response()
    )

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
    httpx2_mock: respx.MockRouter,
    client: DocverseClient,
) -> None:
    """A rejected project creation raises an error carrying Docverse's
    status code, error type and message, so an operator alert shows them.
    """
    mock_discovery(httpx2_mock)
    response = (
        httpx.Response(case.status_code, json=case.body)
        if case.body is not None
        else httpx.Response(case.status_code, text="<html>Bad gateway</html>")
    )
    httpx2_mock.post(PROJECTS_URL).mock(return_value=response)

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
    httpx2_mock: respx.MockRouter, client: DocverseClient
) -> None:
    """Creating a project is not idempotent, so even a transient failure is
    reported rather than retried: a retry could create the project twice or
    collide with the first attempt.
    """
    mock_discovery(httpx2_mock)
    route = httpx2_mock.post(PROJECTS_URL).mock(
        side_effect=[httpx.Response(503), created_response()]
    )

    with pytest.raises(DocverseApiError) as exc_info:
        await client.create_project(org="rubin", project=technote_project())

    assert exc_info.value.status_code == 503
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_get_organization_reads_the_discovered_url(
    httpx2_mock: respx.MockRouter, client: DocverseClient
) -> None:
    """The organization is read from the Docverse API that service
    discovery names, authenticated with templatebot's token.
    """
    mock_discovery(httpx2_mock)
    route = httpx2_mock.get(ORG_URL).mock(
        return_value=httpx.Response(200, json=organization_json(org="rubin"))
    )

    organization = await client.get_organization("rubin")

    assert route.call_count == 1
    request = route.calls[0].request
    assert request.headers["Authorization"] == "Bearer gt-token"
    assert organization.slug == "rubin"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
@pytest.mark.parametrize(
    ("status_code", "error_type", "message"),
    [
        pytest.param(
            404, "not_found", "Organization rubin not found", id="404-missing"
        ),
        pytest.param(
            403, "permission_denied", "No role in rubin", id="403-no-role"
        ),
    ],
)
async def test_get_organization_raises_a_typed_error(
    status_code: int,
    error_type: str,
    message: str,
    httpx2_mock: respx.MockRouter,
    client: DocverseClient,
) -> None:
    """A missing organization (404) or one templatebot has no role in (403)
    is a typed error carrying Docverse's status and error type, raised after
    a single request: a client error is never retried.
    """
    mock_discovery(httpx2_mock)
    route = httpx2_mock.get(ORG_URL).mock(
        return_value=httpx.Response(
            status_code,
            json={"detail": [{"msg": message, "type": error_type}]},
        )
    )

    with pytest.raises(DocverseApiError) as exc_info:
        await client.get_organization("rubin")

    assert exc_info.value.status_code == status_code
    assert exc_info.value.error_type == error_type
    assert exc_info.value.method == "GET"
    assert exc_info.value.url == ORG_URL
    assert message in str(exc_info.value)
    assert route.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["reader", "uploader", "admin"])
async def test_get_org_role_reads_the_callers_role(
    role: str, httpx2_mock: respx.MockRouter, client: DocverseClient
) -> None:
    """The caller's role in an organization is its entry in the listing of
    organizations the caller has a role in.
    """
    mock_discovery(httpx2_mock)
    route = httpx2_mock.get(ORGS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                organization_summary_json(org="other", role="admin"),
                organization_summary_json(org="rubin", role=role),
            ],
        )
    )

    org_role = await client.get_org_role("rubin")

    assert route.call_count == 1
    request = route.calls[0].request
    assert request.headers["Authorization"] == "Bearer gt-token"
    assert org_role == OrgRole(role)


@pytest.mark.asyncio
async def test_get_org_role_is_none_without_a_role(
    httpx2_mock: respx.MockRouter, client: DocverseClient
) -> None:
    """An organization missing from the listing is one templatebot has no
    role in.
    """
    mock_discovery(httpx2_mock)
    httpx2_mock.get(ORGS_URL).mock(
        return_value=httpx.Response(
            200, json=[organization_summary_json(org="other", role="admin")]
        )
    )

    assert await client.get_org_role("rubin") is None


@pytest.mark.asyncio
async def test_get_project_is_none_for_a_free_slug(
    httpx2_mock: respx.MockRouter, client: DocverseClient
) -> None:
    """A 404 for the project means its slug is free. Soft-deleted projects
    are asked for too, since Docverse never reuses their slugs.
    """
    mock_discovery(httpx2_mock)
    route = httpx2_mock.get(PROJECT_URL).mock(
        return_value=httpx.Response(
            404,
            json={
                "detail": [
                    {"msg": "Project testn-001 not found", "type": "not_found"}
                ]
            },
        )
    )

    project = await client.get_project(org="rubin", slug="testn-001")

    assert project is None
    assert route.call_count == 1
    request = route.calls[0].request
    assert request.headers["Authorization"] == "Bearer gt-token"
    assert request.url.params["include_deleted"] == "true"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "deleted", [False, True], ids=["live", "soft-deleted"]
)
async def test_get_project_returns_a_taken_slug(
    deleted: bool,  # noqa: FBT001
    httpx2_mock: respx.MockRouter,
    client: DocverseClient,
) -> None:
    """A project with the slug, live or soft-deleted, is returned, and a
    soft-deleted one carries its deletion date.
    """
    mock_discovery(httpx2_mock)
    httpx2_mock.get(PROJECT_URL, params={"include_deleted": "true"}).mock(
        return_value=httpx.Response(
            200,
            json=project_json(
                org="rubin",
                slug="testn-001",
                title="A technote",
                owner="lsst-sqre-testing",
                published_url=PUBLISHED_URL,
                deleted=deleted,
            ),
        )
    )

    project = await client.get_project(org="rubin", slug="testn-001")

    assert project is not None
    assert project.slug == "testn-001"
    assert (project.date_deleted is not None) is deleted


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_get_project_raises_other_errors(
    httpx2_mock: respx.MockRouter, client: DocverseClient
) -> None:
    """Only a 404 means the slug is free: any other rejection is a typed
    error, so a project templatebot cannot see is never taken for a free
    slug.
    """
    mock_discovery(httpx2_mock)
    httpx2_mock.get(PROJECT_URL).mock(
        return_value=httpx.Response(
            403,
            json={
                "detail": [
                    {"msg": "Permission denied", "type": "permission_denied"}
                ]
            },
        )
    )

    with pytest.raises(DocverseApiError) as exc_info:
        await client.get_project(org="rubin", slug="testn-001")

    assert exc_info.value.status_code == 403
    assert exc_info.value.error_type == "permission_denied"


def listed_project(slug: str, *, deleted: bool = False) -> dict[str, Any]:
    """Build an entry of the ``rubin`` organization's project listing."""
    return project_json(
        org="rubin",
        slug=slug,
        title=f"Document {slug}",
        owner="lsst-sqre-testing",
        published_url=None if deleted else f"https://{slug}.lsst.io/",
        deleted=deleted,
    )


@pytest.mark.asyncio
async def test_list_projects_includes_soft_deleted_projects(
    httpx2_mock: respx.MockRouter, client: DocverseClient
) -> None:
    """An organization's projects are listed with the soft-deleted ones,
    whose slugs Docverse never releases, each carrying its deletion date.
    """
    mock_discovery(httpx2_mock)
    route = httpx2_mock.get(PROJECTS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                listed_project("testn-001"),
                listed_project("testn-002", deleted=True),
            ],
        )
    )

    projects = await client.list_projects("rubin")

    assert route.call_count == 1
    request = route.calls[0].request
    assert request.headers["Authorization"] == "Bearer gt-token"
    assert request.url.params["include_deleted"] == "true"
    assert [
        (project.slug, project.date_deleted is not None)
        for project in projects
    ] == [("testn-001", False), ("testn-002", True)]


@pytest.mark.asyncio
async def test_list_projects_follows_every_page(
    httpx2_mock: respx.MockRouter, client: DocverseClient
) -> None:
    """A listing spread over several pages is read to its last page, by
    following each page's ``Link rel="next"`` URL.
    """
    mock_discovery(httpx2_mock)
    pages = {
        None: (["testn-001", "testn-002"], "page2"),
        "page2": (["testn-003", "testn-004"], "page3"),
        "page3": (["testn-005"], None),
    }

    def list_page(request: httpx.Request) -> httpx.Response:
        slugs, next_cursor = pages[request.url.params.get("cursor")]
        headers = {}
        if next_cursor is not None:
            next_url = request.url.copy_merge_params({"cursor": next_cursor})
            headers["Link"] = f'<{next_url}>; rel="next"'
        return httpx.Response(
            200,
            headers=headers,
            json=[listed_project(slug) for slug in slugs],
        )

    route = httpx2_mock.get(PROJECTS_URL).mock(side_effect=list_page)

    projects = await client.list_projects("rubin")

    assert [project.slug for project in projects] == [
        "testn-001",
        "testn-002",
        "testn-003",
        "testn-004",
        "testn-005",
    ]
    assert route.call_count == 3
    assert {call.request.headers["Authorization"] for call in route.calls} == {
        "Bearer gt-token"
    }
    assert {
        call.request.url.params["include_deleted"] for call in route.calls
    } == {"true"}


@dataclass(frozen=True)
class GetCase:
    """A Docverse GET request and the response that answers it."""

    url: str
    """The URL of the request."""

    response: httpx.Response
    """A successful response to the request."""

    call: Callable[[DocverseClient], Awaitable[object]]
    """Send the request with the client."""


GET_CASES = [
    pytest.param(
        GetCase(
            url=ORG_URL,
            response=httpx.Response(200, json=organization_json(org="rubin")),
            call=lambda client: client.get_organization("rubin"),
        ),
        id="organization",
    ),
    pytest.param(
        GetCase(
            url=ORGS_URL,
            response=httpx.Response(
                200,
                json=[organization_summary_json(org="rubin", role="admin")],
            ),
            call=lambda client: client.get_org_role("rubin"),
        ),
        id="role",
    ),
    pytest.param(
        GetCase(
            url=PROJECT_URL,
            response=httpx.Response(404),
            call=lambda client: client.get_project(
                org="rubin", slug="testn-001"
            ),
        ),
        id="project",
    ),
    pytest.param(
        GetCase(
            url=PROJECTS_URL,
            response=httpx.Response(200, json=[]),
            call=lambda client: client.list_projects("rubin"),
        ),
        id="projects",
    ),
]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
@pytest.mark.parametrize("case", GET_CASES)
async def test_get_retries_a_server_error(
    case: GetCase, httpx2_mock: respx.MockRouter, client: DocverseClient
) -> None:
    """Reading from Docverse is safe to repeat, so a server error is retried
    and the answer from the retry is used.
    """
    mock_discovery(httpx2_mock)
    route = httpx2_mock.get(case.url).mock(
        side_effect=[httpx.Response(503), case.response]
    )

    await case.call(client)

    assert route.call_count == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
@pytest.mark.parametrize("case", GET_CASES)
async def test_get_raises_once_retries_are_exhausted(
    case: GetCase, httpx2_mock: respx.MockRouter, client: DocverseClient
) -> None:
    """If Docverse keeps failing, the typed error carries the last server
    error once every attempt has failed.
    """
    mock_discovery(httpx2_mock)
    route = httpx2_mock.get(case.url).mock(
        side_effect=[httpx.Response(503) for _ in range(MAX_ATTEMPTS)]
    )

    with pytest.raises(DocverseApiError) as exc_info:
        await case.call(client)

    assert route.call_count == MAX_ATTEMPTS
    assert exc_info.value.status_code == 503
    assert exc_info.value.method == "GET"


@pytest.mark.asyncio
async def test_docverse_missing_from_discovery(
    httpx2_mock: respx.MockRouter, client: DocverseClient
) -> None:
    """If service discovery doesn't list Docverse, nothing is sent to it and
    the error says Docverse could not be found.
    """
    mock_discovery(httpx2_mock, docverse=False)
    route = httpx2_mock.post(PROJECTS_URL).mock(
        return_value=created_response()
    )

    with pytest.raises(DocverseNotDiscoveredError) as exc_info:
        await client.create_project(org="rubin", project=technote_project())

    assert "docverse" in str(exc_info.value)
    assert route.call_count == 0
