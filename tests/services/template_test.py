"""Tests for the template service."""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any, Self, cast

import httpx
import httpx2
import pytest
import respx
import structlog
from cookiecutter.exceptions import FailedHookException
from docverse.models import OrgRole
from gidgethub import BadRequest
from jinja2 import TemplateSyntaxError
from pydantic import SecretStr
from rubin.repertoire import DiscoveryClient
from safir.slack.webhook import SlackWebhookClient
from structlog.testing import capture_logs
from templatekit.repo import FileTemplate, ProjectTemplate

from templatebot.services.creationprogress import (
    CreatedResources,
    CreationStep,
    PossibleResources,
    ProjectCreationError,
)
from templatebot.services.docsregistration import (
    DocsProjectField,
    DocverseAdminRoleMissingError,
    DocverseNotConfiguredError,
    DocverseOrganizationUnavailableError,
    DocverseSlugTakenError,
    GitHubProjectMismatchError,
    UnusableDocsProjectError,
)
from templatebot.services.template import (
    MAX_SERIAL_ATTEMPTS,
    NoFreeSerialNumberError,
    SerialNumberSkipReason,
    TemplateRenderError,
    TemplateService,
)
from templatebot.storage.authordb import AuthorNotFoundError
from templatebot.storage.docverseclient import DocverseApiError, DocverseClient
from templatebot.storage.gafaelfawrclient import (
    GafaelfawrApiError,
    GafaelfawrClient,
)
from templatebot.storage.githubappclientfactory import GitHubAppClientFactory
from templatebot.storage.githubrepo import GitHubRepoNameConflictError
from templatebot.storage.ltdclient import LtdClient
from templatebot.storage.retry import MAX_ATTEMPTS
from templatebot.storage.slack import SlackWebApiClient
from templatebot.templateannotation import TemplateAnnotationError
from tests.support.docverse import (
    DOCVERSE_API_URL,
    REPERTOIRE_URL,
    mock_discovery,
    organization_json,
    organization_summary_json,
    project_json,
)
from tests.support.gafaelfawr import GAFAELFAWR_API_URL, github_project_json
from tests.support.github import (
    NAME_EXISTS_BODY,
    github_error,
    github_error_body,
)

CHANNEL_ID = "C12345678"
MESSAGE_TS = "1234567890.123456"

CHAT_UPDATE_URL = "https://slack.com/api/chat.update"

MODAL_VALUES = {
    "name": "testapp",
    "summary": "A test application.",
    "github_org": "lsst-sqre",
    "flavor": "Default",
    "copyright_holder": "California Institute of Technology",
}

OK = {"ok": True}

TEMPLATES_DIR = Path(__file__).parent.parent / "data" / "templates"

GIT_REF = "main"

GAFAELFAWR_TOKEN = "gt-testing-token"

DOCVERSE_MODAL_VALUES = {"title": "A Docverse technote", "Series": "test"}
"""Modal values for the ``technote_docverse`` template."""

DOCVERSE_SLUG = "testn-001"
"""The repository name and Docverse slug ``technote_docverse`` gets."""

DOCVERSE_REPO_URL = f"https://github.com/lsst-sqre-testing/{DOCVERSE_SLUG}"

DOCVERSE_ORGS_URL = f"{DOCVERSE_API_URL}/orgs"
"""Docverse's listing of the organizations templatebot has a role in."""

DOCVERSE_ORG_URL = f"{DOCVERSE_ORGS_URL}/rubin"
"""The ``technote_docverse`` annotation's Docverse organization."""

DOCVERSE_PROJECTS_URL = f"{DOCVERSE_ORG_URL}/projects"
"""Where projects of the ``technote_docverse`` annotation's org are made."""

DOCVERSE_PUBLISHED_URL = "https://testn-001.docs.example.org/"
"""The published URL Docverse reports for the new project."""

GAFAELFAWR_PROVISION_URL = (
    f"{GAFAELFAWR_API_URL}/github/project-templates/technote/projects"
)
"""Where the ``technote_docverse`` annotation's Gafaelfawr GitHub project
template provisions projects.
"""

GAFAELFAWR_USERNAME = f"bot-gh-lsst-sqre-testing-{DOCVERSE_SLUG}"
"""The bot username of the Gafaelfawr GitHub project `mock_gafaelfawr`
provisions for the ``technote_docverse`` repository.
"""

GITHUB_REPO_ID = 1296269
"""The GitHub ID of every repository `FakeGitHubClient` creates."""

GITHUB_OWNER_ID = 9919
"""The GitHub ID of the owner of every repository `FakeGitHubClient`
creates.
"""

SLACK_USER_ID = "U12345678"
"""The Slack ID of the user who submits the template's modal."""

ALERT_WEBHOOK_URL = "https://hooks.slack.com/services/T000/B000/testing"
"""The Slack webhook operator alerts are posted to, when configured."""

DOCVERSE_DOCUMENT_SLUG = "testdocverse"
"""The repository name, and so the Docverse slug, the user chooses for the
``docverse_document`` template.
"""

DOCVERSE_DOCUMENT_MODAL_VALUES = {
    "name": DOCVERSE_DOCUMENT_SLUG,
    "title": "A Docverse document",
    "github_org": "lsst-sqre-testing",
}
"""Modal values for the ``docverse_document`` template, a Docverse-annotated
template whose repository name the user chooses.
"""


@dataclass(frozen=True)
class BrokenTemplateCase:
    """A deliberately broken project template from the test data."""

    template_name: str
    """The template's name, which is its directory name."""

    modal_values: dict[str, str]
    """The modal values to submit for it."""

    cause: type[Exception]
    """The error cookiecutter raises rendering it."""


BROKEN_TEMPLATE_CASES = [
    # Registers with LSST the Docs by the legacy technote_* name rule.
    pytest.param(
        BrokenTemplateCase(
            template_name="technote_broken",
            modal_values={"title": "A broken technote", "Series": "test"},
            cause=TemplateSyntaxError,
        ),
        id="ltd-registered-jinja-error",
    ),
    # Gets no documentation registration at all.
    pytest.param(
        BrokenTemplateCase(
            template_name="broken_hook",
            modal_values={"name": "brokenapp", "github_org": "lsst-sqre"},
            cause=FailedHookException,
        ),
        id="no-docs-failing-hook",
    ),
]


class FakeGitHubClient:
    """Stand-in for a gidgethub installation client.

    Only the calls the service makes are implemented: the
    ``POST /orgs/{org}/repos`` behind `GitHubRepo.create_repo`, the
    ``PATCH /repos/{owner}/{repo}`` behind `GitHubRepo.update_homepage`, and
    the paginated ``GET /orgs/{org}/repos`` listing that
    ``TemplateService._list_github_serial_numbers`` walks. Each walk of the
    listing is counted in ``listings``.

    A name in ``taken`` is one another creation took after the listing:
    it is not listed, but GitHub refuses to create a repository with it,
    answering as it does for a name that already exists.
    """

    oauth_token = "gh-token"

    def __init__(self) -> None:
        self.error: Exception | None = None
        self.patch_error: Exception | None = None
        self.getiter_error: Exception | None = None
        self.repos: list[str] = []
        self.taken: set[str] = set()
        self.created: list[dict[str, Any]] = []
        self.refused: list[str] = []
        self.patched: list[dict[str, Any]] = []
        self.steps: list[str] = []
        self.listings = 0

    async def post(
        self, url: str, *, url_vars: dict[str, str], data: dict[str, Any]
    ) -> dict[str, Any]:
        if data["name"] in self.taken:
            self.refused.append(data["name"])
            raise github_error(422, NAME_EXISTS_BODY)
        if self.error is not None:
            self.refused.append(data["name"])
            raise self.error
        self.created.append(data)
        self.steps.append("create_repo")
        org = url_vars["org_name"]
        return {
            "id": GITHUB_REPO_ID,
            "name": data["name"],
            "owner": {"login": org, "id": GITHUB_OWNER_ID},
            "html_url": f"https://github.com/{org}/{data['name']}",
        }

    async def patch(
        self, url: str, *, url_vars: dict[str, str], data: dict[str, Any]
    ) -> dict[str, Any]:
        self.steps.append("update_homepage")
        if self.patch_error is not None:
            raise self.patch_error
        self.patched.append({"url_vars": url_vars, "data": data})
        return {}

    async def getiter(
        self, url: str, *, url_vars: dict[str, str]
    ) -> AsyncIterator[dict[str, Any]]:
        self.listings += 1
        if self.getiter_error is not None:
            raise self.getiter_error
        for name in self.repos:
            yield {"name": name}


class FakeGitHubClientFactory:
    """Hand out a `FakeGitHubClient` for any organization."""

    def __init__(self, client: FakeGitHubClient) -> None:
        self._client = client

    async def create_installation_client_for_org(
        self, owner: str
    ) -> FakeGitHubClient:
        return self._client


class FakeGitClone:
    """Record commits and pushes instead of touching git or the network.

    An instance stands in for the `~templatebot.storage.gitclone.GitClone`
    class itself, since the service only ever reaches it through
    ``GitClone.init_repo``. With a ``probe``, each git operation checks
    that the event loop is free. Each push calls ``on_push``, if set, before
    it is recorded.
    """

    def __init__(self) -> None:
        self.push_error: Exception | None = None
        self.probe: EventLoopProbe | None = None
        self.on_push: Callable[[], None] | None = None
        self.paths: list[Path] = []
        self.commits: list[str] = []
        self.pushes: list[str] = []
        self.steps: list[str] = []
        self.repo = FakeGitPythonRepo(on_call=self._check_event_loop)

    def init_repo(
        self,
        *,
        path: Path,
        github_client: Any,
        default_branch: str = "main",
    ) -> Self:
        self._check_event_loop()
        self.paths.append(path)
        return self

    def commit(self, message: str) -> None:
        self._check_event_loop()
        self.commits.append(message)

    def push(self, *, remote_url: str, branch: str = "main") -> None:
        self._check_event_loop()
        if self.on_push is not None:
            self.on_push()
        if self.push_error is not None:
            raise self.push_error
        self.pushes.append(remote_url)
        self.steps.append("push")

    def _check_event_loop(self) -> None:
        if self.probe is not None:
            self.probe.check()


class FakeGitPythonRepo:
    """Stand in for the GitPython ``Repo`` behind `FakeGitClone.repo`,
    recording the submodules added to it.

    Parameters
    ----------
    on_call
        Called on every operation, before it is recorded.
    """

    def __init__(self, *, on_call: Callable[[], None]) -> None:
        self._on_call = on_call
        self.submodules: list[dict[str, str]] = []

    def create_submodule(self, **kwargs: str) -> None:
        self._on_call()
        self.submodules.append(kwargs)


class EventLoopProbe:
    """Tell whether the event loop stays free while blocking work runs.

    Blocking work calls `check` from whatever thread runs it. That asks the
    event loop to run a callback, and waits for it. In a worker thread the
    loop runs the callback straight away. On the event loop's own thread it
    can't until the work returns, so the wait times out.

    Create the probe inside the test's event loop.
    """

    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.results: list[bool] = []
        """Whether the event loop ran the callback, for each check."""

    def check(self) -> None:
        """Check, from blocking work, that the event loop is still free."""
        ran = threading.Event()
        self._loop.call_soon_threadsafe(ran.set)
        self.results.append(ran.wait(timeout=5))


class FakeRenderer:
    """Stand in for cookiecutter with an empty project directory.

    Every render is recorded, so a test can count them and match the
    directory that was pushed to the render that produced it. With a
    ``probe``, each render checks that the event loop is free.
    """

    def __init__(self) -> None:
        self.error: Exception | None = None
        self.probe: EventLoopProbe | None = None
        self.calls: list[dict[str, Any]] = []
        self.project_dirs: list[Path] = []

    def __call__(
        self,
        *,
        template: ProjectTemplate,
        template_values: dict[str, Any],
        tmp_dir: Path,
    ) -> Path:
        self.calls.append(
            {"template": template, "template_values": dict(template_values)}
        )
        if self.probe is not None:
            self.probe.check()
        if self.error is not None:
            raise self.error
        project_dir = tmp_dir / "project"
        project_dir.mkdir()
        self.project_dirs.append(project_dir)
        return project_dir


@pytest.fixture
def file_template() -> FileTemplate:
    """Return a file template from test data."""
    return FileTemplate(str(TEMPLATES_DIR / "file_templates" / "copyright"))


@pytest.fixture
def github_client() -> FakeGitHubClient:
    return FakeGitHubClient()


@pytest.fixture
def git_clone(monkeypatch: pytest.MonkeyPatch) -> FakeGitClone:
    """Replace the module-level ``GitClone`` with a recording fake."""
    fake = FakeGitClone()
    monkeypatch.setattr("templatebot.services.template.GitClone", fake)
    return fake


@pytest.fixture
def renderer(monkeypatch: pytest.MonkeyPatch) -> FakeRenderer:
    """Replace cookiecutter rendering with a stub."""
    fake = FakeRenderer()
    monkeypatch.setattr(TemplateService, "_render_template", fake)
    return fake


def make_alert_client(alert_webhook: str | None) -> SlackWebhookClient | None:
    """Build the operator alert client for a webhook, or `None` without one,
    as the factory does.
    """
    if alert_webhook is None:
        return None
    return SlackWebhookClient(
        hook_url=alert_webhook,
        application="templatebot",
        logger=structlog.get_logger("templatebot"),
    )


def alert_fields(request: httpx.Request) -> dict[str, str]:
    """Map the headings of an operator alert's fields to their text."""
    fields: dict[str, str] = {}
    for block in json.loads(request.content)["blocks"]:
        for field in block.get("fields", []):
            heading, text = field["text"].split("\n", 1)
            fields[heading.strip("*")] = text
    return fields


def make_service(
    http_client: httpx2.AsyncClient,
    *,
    github_client: FakeGitHubClient,
    docverse: bool = False,
    slack_alert_client: SlackWebhookClient | None = None,
) -> TemplateService:
    """Build a `TemplateService` wired to fakes for everything but Slack.

    With ``docverse`` the service can register projects with Docverse and
    provision their Gafaelfawr GitHub projects, discovering both through
    Repertoire at `REPERTOIRE_URL`. Without it, the service is configured
    as if the Gafaelfawr token or ``REPERTOIRE_BASE_URL`` were unset.
    Operator alerts go to ``slack_alert_client``, if any.
    """
    logger = structlog.get_logger("templatebot")
    docverse_client: DocverseClient | None = None
    gafaelfawr_client: GafaelfawrClient | None = None
    if docverse:
        discovery_client = DiscoveryClient(
            http_client, base_url=REPERTOIRE_URL
        )
        docverse_client = DocverseClient(
            http_client=http_client,
            discovery_client=discovery_client,
            token=SecretStr(GAFAELFAWR_TOKEN),
            logger=logger,
        )
        gafaelfawr_client = GafaelfawrClient(
            http_client=http_client,
            discovery_client=discovery_client,
            token=SecretStr(GAFAELFAWR_TOKEN),
            logger=logger,
        )
    return TemplateService(
        logger=logger,
        http_client=http_client,
        slack_client=SlackWebApiClient(
            http_client=http_client,
            token=SecretStr("xoxb-testing-123"),
            logger=logger,
        ),
        github_client_factory=cast(
            "GitHubAppClientFactory", FakeGitHubClientFactory(github_client)
        ),
        ltd_client=LtdClient(
            username="user",
            password=SecretStr("password"),
            http_client=http_client,
            logger=logger,
        ),
        docverse_client=docverse_client,
        gafaelfawr_client=gafaelfawr_client,
        slack_alert_client=slack_alert_client,
    )


def mock_ltd_keeper(
    httpx2_mock: respx.MockRouter, *, slug: str
) -> respx.Route:
    """Mock the LTD Keeper calls behind ``LtdClient.register_ltd_product``.

    Returns
    -------
    respx.Route
        The product registration route, whose requests carry the product's
        slug, title, repository and main mode.
    """
    product_url = f"https://keeper.lsst.codes/products/{slug}"
    httpx2_mock.get("https://keeper.lsst.codes/token").mock(
        return_value=httpx.Response(200, json={"token": "ltd-token"})
    )
    route = httpx2_mock.post("https://keeper.lsst.codes/products/").mock(
        return_value=httpx.Response(201, headers={"Location": product_url})
    )
    httpx2_mock.get(product_url).mock(
        return_value=httpx.Response(200, json={"slug": slug})
    )
    return route


def mock_gafaelfawr(
    httpx2_mock: respx.MockRouter,
    *,
    response: httpx.Response | None = None,
    repository_id: int = GITHUB_REPO_ID,
    repository_owner_id: int = GITHUB_OWNER_ID,
    steps: list[str] | None = None,
) -> respx.Route:
    """Mock Gafaelfawr's provisioning of GitHub projects from the
    ``technote_docverse`` annotation's project template.

    By default the provisioned project is created (201) for the requested
    repository, bound to the repository and owner IDs `FakeGitHubClient`
    creates repositories with. Calling this again replaces the behaviour of
    the route, since respx reuses a route with the same pattern.

    Parameters
    ----------
    httpx2_mock
        The respx router.
    response
        A response to return instead of the provisioned project.
    repository_id
        The repository ID the provisioned project is bound to.
    repository_owner_id
        The repository owner ID the provisioned project is bound to.
    steps
        A step log to record the provisioning in.

    Returns
    -------
    respx.Route
        The provisioning route.
    """

    def provision(request: httpx.Request) -> httpx.Response:
        if steps is not None:
            steps.append("provision_gafaelfawr_project")
        if response is not None:
            return response
        body = json.loads(request.content)
        return httpx.Response(
            201,
            headers={"Location": f"{GAFAELFAWR_API_URL}/github/projects/42"},
            json=github_project_json(
                template="technote",
                repository=body["repository"],
                repository_id=repository_id,
                repository_owner_id=repository_owner_id,
                description=body["description"],
                requested_by=body["requested_by"],
            ),
        )

    return httpx2_mock.post(GAFAELFAWR_PROVISION_URL).mock(
        side_effect=provision
    )


@dataclass(frozen=True)
class DocversePreflightRoutes:
    """The Docverse requests of a Docverse-annotated template's preflight."""

    organization: respx.Route
    """``GET /orgs/{org}``: the annotation's organization."""

    role: respx.Route
    """``GET /orgs``: the organizations templatebot has a role in."""

    project: respx.Route
    """``GET /orgs/{org}/projects/{slug}?include_deleted=true``: whether
    the new project's slug is taken.
    """

    listing: respx.Route
    """``GET /orgs/{org}/projects?include_deleted=true``: every project in
    the organization, which an auto-numbered template lists once to rule
    out the numbers whose slugs are taken. It lists none.
    """


def safir_error(status_code: int, error_type: str) -> httpx.Response:
    """Build an error response in the Safir format of Docverse and
    Gafaelfawr.
    """
    return httpx.Response(
        status_code,
        json={"detail": [{"msg": f"Error {error_type}", "type": error_type}]},
    )


def taken_docverse_project(
    *, slug: str = DOCVERSE_SLUG, deleted: bool = False
) -> httpx.Response:
    """Build Docverse's answer for a slug an earlier project in the ``rubin``
    organization has taken.

    Parameters
    ----------
    slug
        The taken slug.
    deleted
        Whether the earlier project is soft-deleted.
    """
    return httpx.Response(
        200,
        json=project_json(
            org="rubin",
            slug=slug,
            title="An earlier document",
            owner="lsst-sqre-testing",
            published_url=None if deleted else DOCVERSE_PUBLISHED_URL,
            deleted=deleted,
        ),
    )


def mock_docverse_slug(
    httpx2_mock: respx.MockRouter,
    slug: str,
    *,
    project: httpx.Response | None = None,
    steps: list[str] | None = None,
) -> respx.Route:
    """Mock Docverse's answer to whether a slug is taken in the ``rubin``
    organization.

    Parameters
    ----------
    httpx2_mock
        The respx router.
    slug
        The slug to answer for.
    project
        A response to return instead of a 404, such as
        `taken_docverse_project`. The route only matches a request that
        asks for soft-deleted projects too.
    steps
        A step log to record the check in.

    Returns
    -------
    respx.Route
        The route of the slug's project.
    """

    def get_project(request: httpx.Request) -> httpx.Response:
        if steps is not None:
            steps.append("get_docverse_project")
        if project is not None:
            return project
        return safir_error(404, "not_found")

    return httpx2_mock.get(
        f"{DOCVERSE_PROJECTS_URL}/{slug}", params={"include_deleted": "true"}
    ).mock(side_effect=get_project)


def listed_docverse_project(
    slug: str, *, deleted: bool = False
) -> dict[str, Any]:
    """Build an entry of the ``rubin`` organization's project listing.

    Parameters
    ----------
    slug
        The project's slug.
    deleted
        Whether the project is soft-deleted.
    """
    return project_json(
        org="rubin",
        slug=slug,
        title="An earlier document",
        owner="lsst-sqre-testing",
        published_url=None if deleted else f"https://{slug}.lsst.io/",
        deleted=deleted,
    )


def mock_docverse_listing(
    httpx2_mock: respx.MockRouter,
    *,
    projects: Sequence[dict[str, Any]] = (),
    response: httpx.Response | None = None,
    steps: list[str] | None = None,
) -> respx.Route:
    """Mock Docverse's listing of the ``rubin`` organization's projects,
    soft-deleted ones included, on a single page.

    `mock_docverse_preflight` mocks an empty listing, so call this after it
    for anything else.

    Parameters
    ----------
    httpx2_mock
        The respx router.
    projects
        The listed projects, such as `listed_docverse_project` builds.
    response
        A response to return instead of the listing. The route only matches
        a request that asks for soft-deleted projects too.
    steps
        A step log to record the listing in.

    Returns
    -------
    respx.Route
        The route of the listing.
    """

    def list_projects(request: httpx.Request) -> httpx.Response:
        if steps is not None:
            steps.append("list_docverse_projects")
        if response is not None:
            return response
        return httpx.Response(200, json=list(projects))

    return httpx2_mock.get(
        DOCVERSE_PROJECTS_URL, params={"include_deleted": "true"}
    ).mock(side_effect=list_projects)


def mock_docverse_preflight(
    httpx2_mock: respx.MockRouter,
    *,
    organization: httpx.Response | None = None,
    role: str | None = "admin",
    slug: str = DOCVERSE_SLUG,
    project: httpx.Response | None = None,
    steps: list[str] | None = None,
) -> DocversePreflightRoutes:
    """Mock the Docverse checks in the preflight of the
    ``technote_docverse`` annotation.

    By default every check passes: the organization exists, templatebot is
    an admin of it, the organization lists no projects, and the new
    project's slug is free. Calling this again replaces the behaviour of
    the routes, since respx reuses a route with the same pattern.

    Parameters
    ----------
    httpx2_mock
        The respx router.
    organization
        A response to return instead of the organization.
    role
        Templatebot's role in the organization, or `None` for no role.
    slug
        The new project's slug.
    project
        A response to return for the new project's slug instead of a 404,
        as for `mock_docverse_slug`.
    steps
        A step log to record the checks in.

    Returns
    -------
    DocversePreflightRoutes
        The routes of the checks.
    """

    def record(step: str) -> None:
        if steps is not None:
            steps.append(step)

    def get_organization(request: httpx.Request) -> httpx.Response:
        record("get_docverse_org")
        if organization is not None:
            return organization
        return httpx.Response(200, json=organization_json(org="rubin"))

    def get_role(request: httpx.Request) -> httpx.Response:
        record("get_docverse_role")
        orgs = [organization_summary_json(org="other", role="admin")]
        if role is not None:
            orgs.append(organization_summary_json(org="rubin", role=role))
        return httpx.Response(200, json=orgs)

    return DocversePreflightRoutes(
        organization=httpx2_mock.get(DOCVERSE_ORG_URL).mock(
            side_effect=get_organization
        ),
        role=httpx2_mock.get(DOCVERSE_ORGS_URL).mock(side_effect=get_role),
        project=mock_docverse_slug(
            httpx2_mock, slug, project=project, steps=steps
        ),
        listing=mock_docverse_listing(httpx2_mock, steps=steps),
    )


def mock_docverse(
    httpx2_mock: respx.MockRouter,
    *,
    published_url: str | None = DOCVERSE_PUBLISHED_URL,
    response: httpx.Response | None = None,
    steps: list[str] | None = None,
) -> respx.Route:
    """Mock service discovery, Docverse's preflight checks, Gafaelfawr's
    provisioning and Docverse's project creation for the
    ``technote_docverse`` annotation.

    The preflight checks pass as `mock_docverse_preflight` makes them by
    default, and Gafaelfawr provisions the project as `mock_gafaelfawr`
    does by default; call either afterwards for anything else.

    Parameters
    ----------
    httpx2_mock
        The respx router.
    published_url
        The published URL of the created project's default edition.
    response
        A response to return instead of the created project.
    steps
        A step log to record the preflight checks, the provisioning and the
        project creation in.

    Returns
    -------
    respx.Route
        The project creation route.
    """
    mock_discovery(httpx2_mock)
    mock_docverse_preflight(httpx2_mock, steps=steps)
    mock_gafaelfawr(httpx2_mock, steps=steps)

    def create(request: httpx.Request) -> httpx.Response:
        if steps is not None:
            steps.append("create_docverse_project")
        if response is not None:
            return response
        body = json.loads(request.content)
        return httpx.Response(
            201,
            headers={"Location": f"{DOCVERSE_PROJECTS_URL}/{body['slug']}"},
            json=project_json(
                org="rubin",
                slug=body["slug"],
                title=body["title"],
                owner=body["github"]["owner"],
                published_url=published_url,
            ),
        )

    return httpx2_mock.post(DOCVERSE_PROJECTS_URL).mock(side_effect=create)


async def create_project(
    *,
    github_client: FakeGitHubClient,
    modal_values: dict[str, str] | None,
    template: ProjectTemplate | str = "safir_fastapi_app",
    git_ref: str = GIT_REF,
    docverse: bool = False,
    alert_webhook: str | None = None,
) -> None:
    """Run ``create_project_from_template`` against the fakes.

    The template is either a `ProjectTemplate` or the name of one in the
    test data's ``project_templates`` directory. With ``docverse`` the
    service is configured for Docverse registration, as in `make_service`.
    With ``alert_webhook`` the service posts operator alerts to it.
    """
    if isinstance(template, str):
        template = ProjectTemplate(
            str(TEMPLATES_DIR / "project_templates" / template)
        )
    async with httpx2.AsyncClient() as http_client:
        service = make_service(
            http_client,
            github_client=github_client,
            docverse=docverse,
            slack_alert_client=make_alert_client(alert_webhook),
        )
        await service.create_project_from_template(
            template=template,
            git_ref=git_ref,
            modal_values=modal_values or dict(MODAL_VALUES),
            trigger_message_ts=MESSAGE_TS,
            trigger_channel_id=CHANNEL_ID,
            user_id=SLACK_USER_ID,
        )


def copy_template(tmp_path: Path, name: str) -> ProjectTemplate:
    """Copy the ``technote_rst`` test data to a template with another name.

    The ``technote_rst`` test data has no annotation and every variable the
    document templates read, so it stands in for the templates whose
    handling depends on their name.
    """
    template_dir = tmp_path / name
    shutil.copytree(
        TEMPLATES_DIR / "project_templates" / "technote_rst", template_dir
    )
    return ProjectTemplate(str(template_dir))


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
async def test_failed_opening_status_update_does_not_abort_creation(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """A ``chat.update`` that fails every attempt while posting the opening
    status message must not discard the project the user asked for.
    """
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        side_effect=[
            # The opening "I'm creating your new project..." update, failing
            # on every retry.
            httpx2.ReadTimeout("timed out"),
            httpx2.ReadTimeout("timed out"),
            httpx2.ReadTimeout("timed out"),
            # The final "Your new project is ready!" summary.
            httpx.Response(200, json=OK),
        ]
    )

    await create_project(github_client=github_client, modal_values=None)

    # The repository was created and pushed despite the failed status update.
    assert [repo["name"] for repo in github_client.created] == ["testapp"]
    assert git_clone.pushes == ["https://github.com/lsst-sqre/testapp"]

    # The final summary was posted on the fourth call.
    assert route.call_count == 4
    assert (
        "Your new project is ready!"
        in route.calls[-1].request.content.decode()
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_failed_status_update_is_logged(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """A swallowed status-update failure still names the Slack method and the
    underlying error, so the operator can find it.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        side_effect=[
            httpx2.ReadTimeout("timed out"),
            httpx2.ReadTimeout("timed out"),
            httpx2.ReadTimeout("timed out"),
            httpx.Response(200, json=OK),
        ]
    )

    with capture_logs() as logs:
        await create_project(github_client=github_client, modal_values=None)

    failures = [
        entry
        for entry in logs
        if entry["event"] == "slack_status_update_failed"
    ]
    assert len(failures) == 1
    assert failures[0]["slack_method"] == "chat.update"
    assert failures[0]["channel"] == CHANNEL_ID
    assert failures[0]["message_ts"] == MESSAGE_TS
    assert failures[0]["error_type"] == "ReadTimeout"
    assert "timed out" in failures[0]["error"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
async def test_failed_final_summary_does_not_abort_creation(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """The final summary is cosmetic too: losing it leaves the repository in
    place rather than raising out of the job.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        side_effect=[
            httpx.Response(200, json=OK),
            httpx2.ReadTimeout("timed out"),
            httpx2.ReadTimeout("timed out"),
            httpx2.ReadTimeout("timed out"),
        ]
    )

    await create_project(github_client=github_client, modal_values=None)

    assert [repo["name"] for repo in github_client.created] == ["testapp"]
    assert git_clone.pushes == ["https://github.com/lsst-sqre/testapp"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_lost_final_summary_logs_the_repository_url(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """A lost final summary is the one swallowed failure that costs the user
    something: the repository exists but its URL never reaches Slack. The log
    event has to carry the URL so an operator can hand it over.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        side_effect=[
            httpx.Response(200, json=OK),
            httpx2.ReadTimeout("timed out"),
            httpx2.ReadTimeout("timed out"),
            httpx2.ReadTimeout("timed out"),
        ]
    )

    with capture_logs() as logs:
        await create_project(github_client=github_client, modal_values=None)

    failures = [
        entry
        for entry in logs
        if entry["event"] == "slack_status_update_failed"
    ]
    assert len(failures) == 1
    assert (
        failures[0]["github_repo_url"]
        == "https://github.com/lsst-sqre/testapp"
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_unknown_author_propagates_without_a_slack_message(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """An unknown author ID leaves this service silent.

    The view-service seam owns the user-facing failure message, so a second
    writer here would only race it for the same trigger message. All this
    service does is let the typed exception through untouched, after the
    opening status update it had already posted.
    """
    httpx2_mock.get("https://roundtable.lsst.cloud/ook/authors/nobody").mock(
        return_value=httpx.Response(404)
    )
    route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    modal_values = dict(MODAL_VALUES) | {"author_id": "nobody"}
    with pytest.raises(AuthorNotFoundError) as exc_info:
        await create_project(
            github_client=github_client, modal_values=modal_values
        )

    assert exc_info.value.author_id == "nobody"
    assert github_client.created == []
    # Only the opening "I'm creating your new project..." update was posted.
    assert route.call_count == 1
    assert (
        "I'm creating your new project"
        in route.calls[0].request.content.decode()
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_create_file_from_template_survives_failed_update(
    httpx2_mock: respx.MockRouter,
    file_template: FileTemplate,
    github_client: FakeGitHubClient,
) -> None:
    """``create_file_from_template``'s only Slack call is a status update, so
    it must not raise either.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        side_effect=[
            httpx2.ReadTimeout("timed out"),
            httpx2.ReadTimeout("timed out"),
            httpx2.ReadTimeout("timed out"),
        ]
    )

    async with httpx2.AsyncClient() as http_client:
        service = make_service(http_client, github_client=github_client)
        await service.create_file_from_template(
            template=file_template,
            modal_values={},
            trigger_message_ts=MESSAGE_TS,
            trigger_channel_id=CHANNEL_ID,
        )


@pytest.mark.asyncio
@pytest.mark.usefixtures("git_clone")
@pytest.mark.parametrize("failure", ["github", "render"])
async def test_real_failures_still_propagate(
    failure: str,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    renderer: FakeRenderer,
) -> None:
    """Only cosmetic Slack updates are swallowed: the steps that do the real
    work still fail the job. A failure before the repository exists
    propagates as it is, since nothing was created.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    error = RuntimeError(f"{failure} failed")
    if failure == "github":
        github_client.error = error
    else:
        renderer.error = error

    with pytest.raises(RuntimeError, match=f"{failure} failed"):
        await create_project(github_client=github_client, modal_values=None)


LSSTDOC_MODAL_VALUES = {
    "title": "The Data Releases of the Legacy Survey of Space and Time",
    "Document series": "RDO",
    "serial_number": "171",
    "author_id": "sickj",
}
"""What the ``latex_lsstdoc`` dialog submits: the series comes from the
"Document series" preset menu and the serial number is its own field. There is
no ``handle`` field.
"""


def mock_author(httpx2_mock: respx.MockRouter) -> None:
    """Mock the author database's record for ``sickj``."""
    httpx2_mock.get("https://roundtable.lsst.cloud/ook/authors/sickj").mock(
        return_value=httpx.Response(
            200,
            json={
                "internal_id": "sickj",
                "family_name": "Sick",
                "given_name": "Jonathan",
                "orcid": "https://orcid.org/0000-0003-3001-676X",
                "affiliations": [
                    {"name": "Rubin Observatory", "internal_id": "RubinObs"}
                ],
            },
        )
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
async def test_failed_push_without_docs_reports_the_repository(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """A template with no documentation registration has only its
    repository to lose when the push fails: the creation error names the
    push step and the repository, chaining the push's error.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    git_clone.push_error = RuntimeError("push failed")

    with pytest.raises(ProjectCreationError) as exc_info:
        await create_project(github_client=github_client, modal_values=None)

    assert exc_info.value.step == CreationStep.push
    assert exc_info.value.created == CreatedResources(
        github_repo_url="https://github.com/lsst-sqre/testapp"
    )
    assert exc_info.value.cause is git_clone.push_error
    assert exc_info.value.__cause__ is git_clone.push_error


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "_cookiecutter_config")
@pytest.mark.parametrize("case", BROKEN_TEMPLATE_CASES)
async def test_broken_template_fails_before_anything_is_created(
    case: BrokenTemplateCase,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """A template that cookiecutter cannot render is found in preflight,
    while nothing exists yet: no GitHub repository, no LSST the Docs
    product, and nothing pushed.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with pytest.raises(TemplateRenderError) as exc_info:
        await create_project(
            template=case.template_name,
            github_client=github_client,
            modal_values=case.modal_values,
        )

    assert exc_info.value.template_name == case.template_name
    assert exc_info.value.git_ref == GIT_REF
    assert isinstance(exc_info.value.__cause__, case.cause)
    assert github_client.created == []
    assert git_clone.pushes == []
    # The opening status update is the only HTTP request: in particular,
    # nothing reached LSST the Docs.
    assert {call.request.url.host for call in httpx2_mock.calls} == {
        "slack.com"
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
@pytest.mark.parametrize(
    "serial_number",
    [
        pytest.param("171", id="digits"),
        pytest.param(" 171 ", id="surrounding-space"),
    ],
)
async def test_latex_lsstdoc_is_named_for_its_series_and_serial_number(
    serial_number: str,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """A ``latex_lsstdoc`` project is named for the series and serial number
    its dialog submits. The dialog has no ``handle`` field: the template
    derives the handle from those two values when it is rendered, which this
    test does for real.
    """
    mock_author(httpx2_mock)
    ltd_route = mock_ltd_keeper(httpx2_mock, slug="rdo-171")
    slack_route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    await create_project(
        github_client=github_client,
        modal_values=LSSTDOC_MODAL_VALUES | {"serial_number": serial_number},
        template="latex_lsstdoc",
    )

    assert len(github_client.created) == 1
    created = github_client.created[0]
    assert created["name"] == "rdo-171"
    assert created["homepage"] == "https://rdo-171.lsst.io/"
    assert created["description"] == LSSTDOC_MODAL_VALUES["title"]

    ltd_product = json.loads(ltd_route.calls[0].request.content)
    assert ltd_product["slug"] == "rdo-171"
    assert ltd_product["title"] == LSSTDOC_MODAL_VALUES["title"]
    assert ltd_product["doc_repo"] == "https://github.com/lsst/rdo-171"
    assert ltd_product["main_mode"] == "lsst_doc"

    # The rendered project directory is named with the template's handle.
    assert [path.name for path in git_clone.paths] == ["RDO-171"]
    assert git_clone.pushes == ["https://github.com/lsst/rdo-171"] * 2
    assert [m["name"] for m in git_clone.repo.submodules] == ["lsst-texmf"]

    assert (
        "Your new project is ready!"
        in slack_route.calls[-1].request.content.decode()
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
@pytest.mark.parametrize(
    "serial_number",
    [
        pytest.param("RDO-171", id="whole-handle"),
        pytest.param("171 draft", id="trailing-text"),
        pytest.param("171-a", id="trailing-suffix"),
        pytest.param("one", id="not-a-number"),
        pytest.param("  ", id="blank"),
    ],
)
async def test_latex_lsstdoc_serial_number_must_be_a_number(
    serial_number: str,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    renderer: FakeRenderer,
) -> None:
    """A ``latex_lsstdoc`` serial number that is not all digits is rejected
    before anything is created, since it would otherwise become part of the
    repository name and the documentation slug.
    """
    mock_author(httpx2_mock)
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with pytest.raises(ValueError, match="serial number"):
        await create_project(
            github_client=github_client,
            modal_values=LSSTDOC_MODAL_VALUES
            | {"serial_number": serial_number},
            template="latex_lsstdoc",
        )

    assert github_client.created == []
    assert renderer.calls == []
    # Nothing reached LTD Keeper.
    assert "keeper.lsst.codes" not in {
        call.request.url.host for call in httpx2_mock.calls
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_preflight_render_is_the_tree_that_is_pushed(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
    renderer: FakeRenderer,
) -> None:
    """On the success path the template is rendered exactly once, and the
    pushed tree is that preflight render.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    await create_project(github_client=github_client, modal_values=None)

    assert len(renderer.calls) == 1
    assert renderer.calls[0]["template_values"]["name"] == "testapp"
    assert git_clone.paths == renderer.project_dirs


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_render_is_logged_with_template_and_git_ref(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    renderer: FakeRenderer,
    git_clone: FakeGitClone,
) -> None:
    """A successful render is a structured event naming the template and the
    git ref it came from.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with capture_logs() as logs:
        await create_project(
            github_client=github_client,
            modal_values=None,
            git_ref="tickets/DM-00000",
        )

    events = [
        entry
        for entry in logs
        if entry["event"] == "template_render_succeeded"
    ]
    assert len(events) == 1
    assert events[0]["template"] == "safir_fastapi_app"
    assert events[0]["git_ref"] == "tickets/DM-00000"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "_cookiecutter_config")
async def test_render_failure_is_logged_with_template_and_git_ref(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """A failed render is a structured event too, carrying the cookiecutter
    error alongside the template and git ref.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with capture_logs() as logs, pytest.raises(TemplateRenderError):
        await create_project(
            template="broken_hook",
            github_client=github_client,
            modal_values={"name": "brokenapp", "github_org": "lsst-sqre"},
            git_ref="tickets/DM-00000",
        )

    events = [
        entry for entry in logs if entry["event"] == "template_render_failed"
    ]
    assert len(events) == 1
    assert events[0]["log_level"] == "warning"
    assert events[0]["template"] == "broken_hook"
    assert events[0]["git_ref"] == "tickets/DM-00000"
    assert events[0]["error_type"] == "FailedHookException"
    assert not [
        entry
        for entry in logs
        if entry["event"] == "template_render_succeeded"
    ]


@pytest.mark.asyncio
async def test_changed_template_values_force_a_rerender(
    tmp_path: Path,
    github_client: FakeGitHubClient,
    renderer: FakeRenderer,
) -> None:
    """The guard before the push renders the template again when any
    template value differs from the ones the tree was rendered from.
    """
    template = ProjectTemplate(
        str(TEMPLATES_DIR / "project_templates" / "safir_fastapi_app")
    )
    template_values: dict[str, Any] = {
        "name": "testapp",
        "github_org": "lsst-sqre",
    }
    async with httpx2.AsyncClient() as http_client:
        service = make_service(http_client, github_client=github_client)
        rendered = await service._render_project(
            template=template,
            template_values=template_values,
            git_ref=GIT_REF,
            work_dir=tmp_path,
        )

        # Mutating the dictionary in place, as a name retry would, must not
        # leak into the values kept with the earlier render.
        template_values["name"] = "testapp2"
        current = await service._rerender_if_stale(
            rendered,
            template=template,
            template_values=template_values,
            git_ref=GIT_REF,
            work_dir=tmp_path,
        )

    assert len(renderer.calls) == 2
    assert renderer.calls[-1]["template_values"]["name"] == "testapp2"
    assert current.template_values == template_values
    assert current.project_dir == renderer.project_dirs[-1]
    assert current.project_dir != rendered.project_dir
    assert rendered.template_values["name"] == "testapp"


@pytest.mark.asyncio
async def test_unchanged_template_values_reuse_the_render(
    tmp_path: Path,
    github_client: FakeGitHubClient,
    renderer: FakeRenderer,
) -> None:
    """With the template values unchanged since the render, the guard hands
    back that render rather than rendering again.
    """
    template = ProjectTemplate(
        str(TEMPLATES_DIR / "project_templates" / "safir_fastapi_app")
    )
    template_values: dict[str, Any] = {
        "name": "testapp",
        "github_org": "lsst-sqre",
    }
    async with httpx2.AsyncClient() as http_client:
        service = make_service(http_client, github_client=github_client)
        rendered = await service._render_project(
            template=template,
            template_values=template_values,
            git_ref=GIT_REF,
            work_dir=tmp_path,
        )
        current = await service._rerender_if_stale(
            rendered,
            template=template,
            template_values=dict(template_values),
            git_ref=GIT_REF,
            work_dir=tmp_path,
        )

    assert current is rendered
    assert len(renderer.calls) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_render_leaves_the_event_loop_free(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    renderer: FakeRenderer,
) -> None:
    """Cookiecutter renders in a worker thread, so while a render is in
    progress the event loop goes on running other work, such as other
    handlers and the Kafka consumer's heartbeats.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    probe = EventLoopProbe()
    renderer.probe = probe

    await create_project(github_client=github_client, modal_values=None)

    assert probe.results == [True]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_render_failure_in_the_worker_thread_creates_nothing(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
    renderer: FakeRenderer,
) -> None:
    """A render that fails in its worker thread is still reported as a
    `TemplateRenderError` chaining cookiecutter's error, while nothing
    exists yet.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    probe = EventLoopProbe()
    renderer.probe = probe
    renderer.error = FailedHookException("Hook script failed")

    with pytest.raises(TemplateRenderError) as exc_info:
        await create_project(github_client=github_client, modal_values=None)

    assert probe.results == [True]
    assert exc_info.value.template_name == "safir_fastapi_app"
    assert exc_info.value.__cause__ is renderer.error
    assert "FailedHookException: Hook script failed" in str(exc_info.value)
    assert github_client.created == []
    assert git_clone.pushes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("existing", "exclude", "expected"),
    [
        pytest.param([], set(), 1, id="first"),
        pytest.param(["testn-001", "testn-002"], set(), 3, id="next"),
        pytest.param(["testn-001", "testn-003"], set(), 2, id="gap"),
        pytest.param([], {1}, 2, id="first-excluded"),
        pytest.param(["testn-001", "testn-002"], {3}, 4, id="next-excluded"),
        pytest.param(["testn-001", "testn-003"], {2}, 4, id="gap-excluded"),
        pytest.param(
            ["testn-001", "testn-004"], {2, 3}, 5, id="gaps-excluded"
        ),
        pytest.param(
            ["testn-001", "testn-004"], {2}, 3, id="one-gap-excluded"
        ),
    ],
)
async def test_serial_assignment_skips_excluded_numbers(
    existing: list[str],
    exclude: set[int],
    expected: int,
    github_client: FakeGitHubClient,
) -> None:
    """A technote gets the lowest number that neither names a repository in
    its series nor has been ruled out, even where that means leaving a gap
    in the series unfilled.
    """
    github_client.repos = [*existing, "other-repo", "dmtn-002"]
    template_values = {"github_org": "lsst-sqre-testing", "series": "TESTN"}

    async with httpx2.AsyncClient() as http_client:
        service = make_service(http_client, github_client=github_client)
        series_numbers = await service._list_github_serial_numbers(
            github_org="lsst-sqre-testing", series="TESTN"
        )
        number = service._assign_technote_repo_serial(
            template_values, series_numbers=series_numbers, exclude=exclude
        )

    assert number == expected
    assert template_values["serial_number"] == f"{expected:03d}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("series", "existing"),
    [
        pytest.param("T.N", ["tan-001", "t.n-002"], id="dot"),
        pytest.param("T+N", ["ttn-001", "t+n-002"], id="plus"),
        pytest.param("T(N", ["t(n-002"], id="paren"),
    ],
)
async def test_serial_assignment_matches_the_series_literally(
    series: str,
    existing: list[str],
    github_client: FakeGitHubClient,
) -> None:
    """A series with regular expression metacharacters only matches the
    repositories literally named for it, so a repository of another series
    that a pattern would match does not use up a number.
    """
    github_client.repos = existing
    template_values = {"github_org": "lsst-sqre-testing", "series": series}

    async with httpx2.AsyncClient() as http_client:
        service = make_service(http_client, github_client=github_client)
        series_numbers = await service._list_github_serial_numbers(
            github_org="lsst-sqre-testing", series=series
        )
        number = service._assign_technote_repo_serial(
            template_values, series_numbers=series_numbers
        )

    assert number == 1
    assert template_values["serial_number"] == "001"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_latex_template_gets_the_texmf_submodule_after_first_push(
    tmp_path: Path,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
    renderer: FakeRenderer,
) -> None:
    """A LaTeX template's repository gets the preflight render as its first
    commit, then the lsst-texmf submodule as a second commit and push.
    """
    # technote_latex is a LaTeX template that registers with LSST the Docs.
    template = copy_template(tmp_path, "technote_latex")
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    product_url = "https://keeper.lsst.codes/products/testn-001"
    httpx2_mock.get("https://keeper.lsst.codes/token").mock(
        return_value=httpx.Response(200, json={"token": "ltd-token"})
    )
    httpx2_mock.post("https://keeper.lsst.codes/products/").mock(
        return_value=httpx.Response(201, headers={"Location": product_url})
    )
    httpx2_mock.get(product_url).mock(
        return_value=httpx.Response(200, json={"slug": "testn-001"})
    )

    await create_project(
        template=template,
        github_client=github_client,
        modal_values={
            "title": "A LaTeX technote",
            "description": "Testing the submodule.",
            "Series": "test",
        },
    )

    repo_url = "https://github.com/lsst-sqre-testing/testn-001"
    assert git_clone.paths == renderer.project_dirs
    assert git_clone.commits == ["Initial commit", "Add lsst-texmf submodule"]
    assert git_clone.pushes == [repo_url, repo_url]
    assert [module["url"] for module in git_clone.repo.submodules] == [
        "https://github.com/lsst/lsst-texmf.git"
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
async def test_commit_and_push_leave_the_event_loop_free(
    tmp_path: Path,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """Git runs in a worker thread, so while the rendered project is
    committed and pushed, including a LaTeX template's lsst-texmf submodule,
    the event loop goes on running other work.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_ltd_keeper(httpx2_mock, slug="testn-001")
    probe = EventLoopProbe()
    git_clone.probe = probe

    await create_project(
        template=copy_template(tmp_path, "technote_latex"),
        github_client=github_client,
        modal_values=TECHNOTE_MODAL_VALUES,
    )

    # Initialize, commit and push the render, then add the submodule,
    # commit and push it.
    assert git_clone.commits == ["Initial commit", "Add lsst-texmf submodule"]
    assert probe.results == [True] * 6


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
async def test_cancelled_creation_waits_for_the_push_in_progress(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """A worker thread can't be stopped. A creation cancelled while it
    pushes, as when templatebot shuts down, waits for the push to finish
    before the cancellation goes on, so the rendered project isn't removed
    from under the push.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    push_started = threading.Event()
    finish_push = threading.Event()
    tree_existed: list[bool] = []

    def block_push() -> None:
        push_started.set()
        finish_push.wait(timeout=5)
        tree_existed.append(git_clone.paths[-1].exists())

    git_clone.on_push = block_push

    creation = asyncio.create_task(
        create_project(github_client=github_client, modal_values=None)
    )
    try:
        assert await asyncio.to_thread(push_started.wait, 5)
        creation.cancel()
        done, _ = await asyncio.wait({creation}, timeout=0.1)
        assert not done
    finally:
        finish_push.set()

    with pytest.raises(asyncio.CancelledError):
        await creation
    assert tree_existed == [True]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_ltd_annotation_sets_the_main_mode(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """A template annotated ``platform: ltd`` registers with LTD Keeper in
    the annotated main mode, even though no name rule would register it.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    ltd_route = mock_ltd_keeper(httpx2_mock, slug="testdoc")

    await create_project(
        template="ltd_annotated",
        github_client=github_client,
        modal_values={
            "name": "testdoc",
            "title": "A test document",
            "github_org": "lsst-sqre",
        },
    )

    assert ltd_route.call_count == 1
    product = json.loads(ltd_route.calls[0].request.content)
    assert product["main_mode"] == "lsst_doc"
    assert product["slug"] == "testdoc"
    assert product["title"] == "A test document"
    assert product["doc_repo"] == "https://github.com/lsst-sqre/testdoc"
    assert [repo["homepage"] for repo in github_client.created] == [
        "https://testdoc.lsst.io/"
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_docverse_annotation_fails_preflight_as_not_configured(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
    renderer: FakeRenderer,
) -> None:
    """Without the Gafaelfawr token or ``REPERTOIRE_BASE_URL`` there is no
    Docverse client, so a Docverse-annotated template fails in preflight
    with nothing created, and without falling back to LTD Keeper as its
    ``technote_*`` name would have.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with pytest.raises(DocverseNotConfiguredError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values={"title": "A Docverse technote", "Series": "test"},
        )

    assert exc_info.value.template_name == "technote_docverse"
    assert "not configured" in str(exc_info.value)
    assert "TEMPLATEBOT_GAFAELFAWR_TOKEN" in str(exc_info.value)
    assert "REPERTOIRE_BASE_URL" in str(exc_info.value)
    assert github_client.created == []
    assert git_clone.pushes == []
    assert renderer.calls == []
    # The opening status update is the only HTTP request: in particular,
    # nothing reached LTD Keeper.
    assert {call.request.url.host for call in httpx2_mock.calls} == {
        "slack.com"
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_invalid_annotation_fails_before_anything_is_created(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
    renderer: FakeRenderer,
) -> None:
    """A template with an invalid ``templatebot`` block fails in preflight,
    rather than falling back to the LTD Keeper registration its
    ``technote_*`` name would get.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    with capture_logs() as logs, pytest.raises(TemplateAnnotationError):
        await create_project(
            template="technote_invalid_annotation",
            github_client=github_client,
            modal_values={"title": "A technote", "Series": "test"},
            git_ref="tickets/DM-00000",
        )

    assert github_client.created == []
    assert git_clone.pushes == []
    assert renderer.calls == []
    assert {call.request.url.host for call in httpx2_mock.calls} == {
        "slack.com"
    }
    events = [
        entry
        for entry in logs
        if entry["event"] == "template_annotation_invalid"
    ]
    assert len(events) == 1
    assert events[0]["log_level"] == "warning"
    assert events[0]["template"] == "technote_invalid_annotation"
    assert events[0]["git_ref"] == "tickets/DM-00000"
    assert "hugo" in events[0]["error"]


@dataclass(frozen=True)
class LegacyDocsCase:
    """An unannotated document template that registers with LTD Keeper by
    its name.
    """

    template_name: str
    """The template's name, which is what the legacy rule looks at."""

    modal_values: dict[str, str]
    """The modal values to submit for it."""

    slug: str
    """The repository name, which is also the LTD product slug."""

    main_mode: str
    """The LTD main mode the legacy rule gives it."""


LEGACY_DOCS_CASES = [
    pytest.param(
        LegacyDocsCase(
            template_name="technote_rst",
            modal_values={"title": "A technote", "Series": "test"},
            slug="testn-001",
            main_mode="git_refs",
        ),
        id="technote",
    ),
    pytest.param(
        LegacyDocsCase(
            template_name="latex_lsstdoc",
            modal_values={
                "title": "A change-controlled document",
                "Series": "test",
                "serial_number": "042",
            },
            slug="testn-042",
            main_mode="lsst_doc",
        ),
        id="latex_lsstdoc",
    ),
    pytest.param(
        LegacyDocsCase(
            template_name="test_report",
            modal_values={
                "title": "A test report",
                "Series": "test",
                "serial_number": "042",
            },
            slug="testn-042",
            main_mode="lsst_doc",
        ),
        id="test_report",
    ),
]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
@pytest.mark.parametrize("case", LEGACY_DOCS_CASES)
async def test_unannotated_document_registers_with_ltd_as_before(
    case: LegacyDocsCase,
    tmp_path: Path,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """An unannotated ``technote_*``, ``latex_lsstdoc`` or ``test_report``
    template registers with LTD Keeper exactly as before: the repository
    gets the lsst.io homepage, the product gets the legacy main mode, and
    the reply links the web page.
    """
    template = copy_template(tmp_path, case.template_name)
    slack_route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    ltd_route = mock_ltd_keeper(httpx2_mock, slug=case.slug)

    await create_project(
        template=template,
        github_client=github_client,
        modal_values=case.modal_values,
    )

    homepage = f"https://{case.slug}.lsst.io/"
    repo_url = f"https://github.com/lsst-sqre-testing/{case.slug}"
    assert github_client.created == [
        {
            "name": case.slug,
            "auto_init": False,
            "has_projects": False,
            "has_wiki": False,
            "allow_squash_merge": False,
            "allow_merge_commit": True,
            "allow_rebase_merge": False,
            "delete_branch_on_merge": True,
            "homepage": homepage,
            "description": case.modal_values["title"],
        }
    ]
    assert github_client.patched == []
    assert ltd_route.call_count == 1
    assert json.loads(ltd_route.calls[0].request.content) == {
        "title": case.modal_values["title"],
        "slug": case.slug,
        "doc_repo": repo_url,
        "main_mode": case.main_mode,
        "bucket_name": "lsst-the-docs",
        "root_domain": "lsst.io",
        "root_fastly_domain": "n.global-ssl.fastly.net",
    }
    reply = slack_route.calls[-1].request.content.decode()
    assert "Web page:" in reply
    assert homepage in reply
    assert repo_url in reply


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_unannotated_non_document_gets_no_registration(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """Any other unannotated template gets no documentation registration:
    no LTD Keeper request, no homepage, and no web page in the reply.
    """
    slack_route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )

    await create_project(github_client=github_client, modal_values=None)

    assert [repo["name"] for repo in github_client.created] == ["testapp"]
    assert "homepage" not in github_client.created[0]
    assert {call.request.url.host for call in httpx2_mock.calls} == {
        "slack.com"
    }
    assert "Web page:" not in slack_route.calls[-1].request.content.decode()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_docverse_template_creates_a_docverse_project(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """A Docverse-annotated template's project is created in the annotated
    organization, named and titled for the repository and bound to it, with
    the annotated tracking mode for its default edition.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)

    await create_project(
        template="technote_docverse",
        github_client=github_client,
        modal_values=DOCVERSE_MODAL_VALUES,
        docverse=True,
    )

    assert docverse_route.call_count == 1
    request = docverse_route.calls[0].request
    assert request.headers["Authorization"] == f"Bearer {GAFAELFAWR_TOKEN}"
    assert json.loads(request.content) == {
        "slug": DOCVERSE_SLUG,
        "title": "A Docverse technote",
        "github": {"owner": "lsst-sqre-testing", "repo": DOCVERSE_SLUG},
        "default_edition": {"tracking_mode": "git_ref"},
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_docverse_template_never_calls_ltd_keeper(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """A Docverse-annotated technote is registered with Docverse only, even
    though its ``technote_*`` name would register it with LTD Keeper.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)

    await create_project(
        template="technote_docverse",
        github_client=github_client,
        modal_values=DOCVERSE_MODAL_VALUES,
        docverse=True,
    )

    assert {call.request.url.host for call in httpx2_mock.calls} == {
        "slack.com",
        "roundtable.example.org",
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
async def test_docverse_registration_steps_run_in_order(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """Preflight checks the Docverse organization and templatebot's role in
    it, lists the organization's projects to rule out the technote numbers
    whose slugs are taken, then checks the new project's slug, in that
    order, before anything is created. A passing preflight is followed by
    the creation sequence: the
    repository is created, then its Gafaelfawr GitHub project is
    provisioned, then the Docverse project bound to it is created, then the
    repository gets Docverse's published URL as its homepage, and only then
    is the rendered tree pushed.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    steps = github_client.steps
    git_clone.steps = steps
    mock_docverse(httpx2_mock, steps=steps)

    await create_project(
        template="technote_docverse",
        github_client=github_client,
        modal_values=DOCVERSE_MODAL_VALUES,
        docverse=True,
    )

    assert steps == [
        "get_docverse_org",
        "get_docverse_role",
        "list_docverse_projects",
        "get_docverse_project",
        "create_repo",
        "provision_gafaelfawr_project",
        "create_docverse_project",
        "update_homepage",
        "push",
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_docverse_preflight_passed_is_logged(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """A passing Docverse preflight is a structured event naming the docs
    platform, the Docverse organization and the new project's slug, logged
    before the repository is created.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)

    with capture_logs() as logs:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    events = [
        entry for entry in logs if entry["event"] == "docs_preflight_passed"
    ]
    assert len(events) == 1
    assert events[0]["log_level"] == "info"
    assert events[0]["docs_platform"] == "docverse"
    assert events[0]["docverse_org"] == "rubin"
    assert events[0]["docverse_slug"] == DOCVERSE_SLUG


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_docverse_published_url_is_the_homepage_and_web_page(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """The repository is created without a homepage, then gets Docverse's
    published URL, which is also the Slack reply's web page link.
    """
    slack_route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)

    await create_project(
        template="technote_docverse",
        github_client=github_client,
        modal_values=DOCVERSE_MODAL_VALUES,
        docverse=True,
    )

    assert [repo["name"] for repo in github_client.created] == [DOCVERSE_SLUG]
    assert "homepage" not in github_client.created[0]
    assert github_client.patched == [
        {
            "url_vars": {"owner": "lsst-sqre-testing", "repo": DOCVERSE_SLUG},
            "data": {"homepage": DOCVERSE_PUBLISHED_URL},
        }
    ]
    reply = slack_route.calls[-1].request.content.decode()
    assert "Web page:" in reply
    assert DOCVERSE_PUBLISHED_URL in reply
    assert DOCVERSE_REPO_URL in reply
    assert "lsst.io" not in reply


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_docverse_tracking_mode_is_sent_only_when_annotated(
    tmp_path: Path,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """Without ``tracking_mode`` in the annotation the request leaves out
    the default edition, so the organization's default configuration
    applies.
    """
    template_dir = tmp_path / "technote_docverse"
    shutil.copytree(
        TEMPLATES_DIR / "project_templates" / "technote_docverse",
        template_dir,
    )
    templatekit_yaml = template_dir / "templatekit.yaml"
    annotation = templatekit_yaml.read_text()
    assert "      tracking_mode: git_ref\n" in annotation
    templatekit_yaml.write_text(
        annotation.replace("      tracking_mode: git_ref\n", "")
    )
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)

    await create_project(
        template=ProjectTemplate(str(template_dir)),
        github_client=github_client,
        modal_values=DOCVERSE_MODAL_VALUES,
        docverse=True,
    )

    assert docverse_route.call_count == 1
    body = json.loads(docverse_route.calls[0].request.content)
    assert "default_edition" not in body


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            BadRequest(HTTPStatus.UNPROCESSABLE_ENTITY), id="rejected"
        ),
        pytest.param(httpx2.ConnectError("refused"), id="unreachable"),
    ],
)
async def test_failed_homepage_update_does_not_fail_the_creation(
    error: Exception,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """The homepage is cosmetic: if GitHub rejects the update or can't be
    reached for it, the failure is logged and the rendered tree is still
    pushed and reported.
    """
    slack_route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    github_client.patch_error = error

    with capture_logs() as logs:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    assert git_clone.pushes == [DOCVERSE_REPO_URL]
    reply = slack_route.calls[-1].request.content.decode()
    assert "Your new project is ready!" in reply
    assert DOCVERSE_PUBLISHED_URL in reply
    events = [
        entry
        for entry in logs
        if entry["event"] == "github_homepage_update_failed"
    ]
    assert len(events) == 1
    assert events[0]["log_level"] == "warning"
    assert events[0]["homepage"] == DOCVERSE_PUBLISHED_URL
    assert events[0]["error_type"] == type(error).__name__
    assert events[0]["docs_platform"] == "docverse"
    assert events[0]["docverse_org"] == "rubin"
    assert events[0]["github_repo"] == f"lsst-sqre-testing/{DOCVERSE_SLUG}"
    assert not [
        entry for entry in logs if entry["event"] == "github_homepage_updated"
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
async def test_unexpected_homepage_failure_reports_every_created_resource(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """Only GitHub's own errors make the homepage update cosmetic. Anything
    else is a creation error naming the homepage step and everything the
    Docverse registration created, and nothing is pushed.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    github_client.patch_error = RuntimeError("homepage exploded")

    with pytest.raises(ProjectCreationError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    assert exc_info.value.step == CreationStep.update_homepage
    assert exc_info.value.created == CreatedResources(
        github_repo_url=DOCVERSE_REPO_URL,
        gafaelfawr_project_id=42,
        gafaelfawr_username=GAFAELFAWR_USERNAME,
        docverse_org="rubin",
        docverse_slug=DOCVERSE_SLUG,
        docverse_published_url=DOCVERSE_PUBLISHED_URL,
    )
    assert exc_info.value.cause is github_client.patch_error
    assert git_clone.pushes == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_docverse_project_and_homepage_are_logged(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """The Docverse project and the homepage update are structured events
    naming the docs platform, the Docverse org and the repository.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)

    with capture_logs() as logs:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    github_repo = f"lsst-sqre-testing/{DOCVERSE_SLUG}"
    created = [
        entry for entry in logs if entry["event"] == "docverse_project_created"
    ]
    assert len(created) == 1
    assert created[0]["docs_platform"] == "docverse"
    assert created[0]["docverse_org"] == "rubin"
    assert created[0]["docverse_slug"] == DOCVERSE_SLUG
    assert created[0]["published_url"] == DOCVERSE_PUBLISHED_URL
    assert created[0]["github_repo"] == github_repo
    updated = [
        entry for entry in logs if entry["event"] == "github_homepage_updated"
    ]
    assert len(updated) == 1
    assert updated[0]["homepage"] == DOCVERSE_PUBLISHED_URL
    assert updated[0]["docs_platform"] == "docverse"
    assert updated[0]["docverse_org"] == "rubin"
    assert updated[0]["github_repo"] == github_repo


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_docverse_without_a_published_url_keeps_no_homepage(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """If Docverse reports no published URL, the repository keeps no
    homepage and the reply says the web page is unavailable, rather than
    failing a creation whose resources all exist.
    """
    slack_route = httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock, published_url=None)

    await create_project(
        template="technote_docverse",
        github_client=github_client,
        modal_values=DOCVERSE_MODAL_VALUES,
        docverse=True,
    )

    assert github_client.steps == ["create_repo"]
    reply = slack_route.calls[-1].request.content.decode()
    assert "Web page:" in reply
    assert "Unavailable" in reply


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_docverse_missing_from_discovery_fails_preflight(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
    renderer: FakeRenderer,
) -> None:
    """If service discovery doesn't list Docverse, the creation stops in
    preflight with a configuration error, found before the template is
    rendered. Nothing is created.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_discovery(httpx2_mock, docverse=False)
    docverse_route = httpx2_mock.post(DOCVERSE_PROJECTS_URL)

    with pytest.raises(DocverseNotConfiguredError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    assert exc_info.value.template_name == "technote_docverse"
    assert "docverse" in exc_info.value.reason
    assert renderer.calls == []
    assert github_client.created == []
    assert git_clone.pushes == []
    assert docverse_route.call_count == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
@pytest.mark.parametrize(
    "response",
    [
        pytest.param(safir_error(404, "not_found"), id="404-missing"),
        pytest.param(safir_error(403, "permission_denied"), id="403-no-role"),
        pytest.param(safir_error(401, "invalid_token"), id="401-bad-token"),
    ],
)
async def test_unavailable_docverse_org_fails_preflight(
    response: httpx.Response,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
    renderer: FakeRenderer,
) -> None:
    """An annotated organization that doesn't exist, or that templatebot's
    token can't reach, stops the creation in preflight, before the template
    is rendered: nothing is created, and the role and slug are never
    checked.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)
    gafaelfawr_route = mock_gafaelfawr(httpx2_mock)
    preflight = mock_docverse_preflight(httpx2_mock, organization=response)
    status_code = response.status_code

    with pytest.raises(DocverseOrganizationUnavailableError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    assert exc_info.value.org == "rubin"
    assert "rubin" in str(exc_info.value)
    assert str(status_code) in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, DocverseApiError)
    assert preflight.organization.call_count == 1
    assert preflight.role.call_count == 0
    assert preflight.project.call_count == 0
    assert renderer.calls == []
    assert github_client.created == []
    assert gafaelfawr_route.call_count == 0
    assert docverse_route.call_count == 0
    assert git_clone.pushes == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
@pytest.mark.parametrize("role", ["reader", "uploader", None])
async def test_docverse_role_without_admin_fails_preflight(
    role: str | None,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
    renderer: FakeRenderer,
) -> None:
    """Docverse requires the admin role to create a project, so templatebot
    with any lesser role, or none, stops in preflight, before the template
    is rendered, with an error naming the organization and the missing admin
    role. Nothing is created and the slug is never checked.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)
    gafaelfawr_route = mock_gafaelfawr(httpx2_mock)
    preflight = mock_docverse_preflight(httpx2_mock, role=role)

    with pytest.raises(DocverseAdminRoleMissingError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    assert exc_info.value.org == "rubin"
    assert exc_info.value.role == (OrgRole(role) if role else None)
    message = str(exc_info.value)
    assert "rubin" in message
    assert "admin role" in message
    assert (role or "no role") in message
    assert preflight.role.call_count == 1
    assert preflight.project.call_count == 0
    assert renderer.calls == []
    assert github_client.created == []
    assert gafaelfawr_route.call_count == 0
    assert docverse_route.call_count == 0
    assert git_clone.pushes == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
@pytest.mark.parametrize(
    "deleted", [False, True], ids=["live", "soft-deleted"]
)
async def test_taken_docverse_slug_fails_preflight(
    deleted: bool,  # noqa: FBT001
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
    renderer: FakeRenderer,
) -> None:
    """A slug the user chose that already names a Docverse project stops the
    creation in preflight, even if that project is soft-deleted, since
    Docverse never reuses a slug. The user's name is never swapped for
    another, and nothing is created.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)
    gafaelfawr_route = mock_gafaelfawr(httpx2_mock)
    preflight = mock_docverse_preflight(
        httpx2_mock,
        slug=DOCVERSE_DOCUMENT_SLUG,
        project=taken_docverse_project(
            slug=DOCVERSE_DOCUMENT_SLUG, deleted=deleted
        ),
    )

    with pytest.raises(DocverseSlugTakenError) as exc_info:
        await create_project(
            template="docverse_document",
            github_client=github_client,
            modal_values=DOCVERSE_DOCUMENT_MODAL_VALUES,
            docverse=True,
        )

    assert exc_info.value.org == "rubin"
    assert exc_info.value.slug == DOCVERSE_DOCUMENT_SLUG
    assert exc_info.value.deleted is deleted
    assert DOCVERSE_DOCUMENT_SLUG in str(exc_info.value)
    assert ("soft-deleted" in str(exc_info.value)) is deleted
    assert preflight.project.call_count == 1
    assert len(renderer.calls) == 1
    assert github_client.created == []
    assert github_client.refused == []
    assert gafaelfawr_route.call_count == 0
    assert docverse_route.call_count == 0
    assert git_clone.pushes == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
async def test_docverse_outage_in_preflight_creates_nothing(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """A Docverse server error that outlasts the retries is not a setup
    problem: it propagates as Docverse's own error, still before anything is
    created.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)
    preflight = mock_docverse_preflight(
        httpx2_mock, organization=httpx.Response(503)
    )

    with pytest.raises(DocverseApiError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    assert exc_info.value.status_code == 503
    assert preflight.organization.call_count == MAX_ATTEMPTS
    assert github_client.created == []
    assert docverse_route.call_count == 0
    assert git_clone.pushes == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
async def test_docverse_slug_conflict_propagates_after_the_repository(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """A 409 from Docverse is a typed error: it propagates after a single
    request, without a retry, and nothing is pushed to the repository that
    already exists. The creation error names the Docverse step, with the
    repository and the Gafaelfawr project already created.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(
        httpx2_mock,
        response=httpx.Response(
            409,
            json={
                "detail": [
                    {"msg": "Project already exists", "type": "conflict"}
                ]
            },
        ),
    )

    with pytest.raises(ProjectCreationError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    assert exc_info.value.step == CreationStep.create_docverse_project
    assert exc_info.value.created == CreatedResources(
        github_repo_url=DOCVERSE_REPO_URL,
        gafaelfawr_project_id=42,
        gafaelfawr_username=GAFAELFAWR_USERNAME,
    )
    # Docverse refused the project, so it does not exist.
    assert exc_info.value.may_exist == PossibleResources()
    cause = exc_info.value.cause
    assert isinstance(cause, DocverseApiError)
    assert cause.status_code == 409
    assert cause.error_type == "conflict"
    assert docverse_route.call_count == 1
    assert [repo["name"] for repo in github_client.created] == [DOCVERSE_SLUG]
    assert github_client.patched == []
    assert git_clone.pushes == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param(httpx2.ReadTimeout("timed out"), id="timeout"),
        pytest.param(
            httpx2.RemoteProtocolError("connection lost"), id="connection-lost"
        ),
        pytest.param(httpx.Response(503), id="server-error"),
        pytest.param(
            httpx.Response(201, text="<html>Created</html>"),
            id="unparsable-success",
        ),
        pytest.param(
            httpx.Response(201, json={"slug": DOCVERSE_SLUG}),
            id="incomplete-success",
        ),
    ],
)
async def test_unconfirmed_docverse_project_may_exist(
    outcome: httpx.Response | Exception,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """A Docverse project request that was sent but whose outcome is
    unknown -- it timed out or lost its connection, Docverse answered with a
    server error, or its success response can't be read -- leaves the
    Docverse project as one that may exist, alongside what was created.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    route = httpx2_mock.post(DOCVERSE_PROJECTS_URL).mock(side_effect=[outcome])

    with pytest.raises(ProjectCreationError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    assert exc_info.value.step == CreationStep.create_docverse_project
    assert exc_info.value.created == CreatedResources(
        github_repo_url=DOCVERSE_REPO_URL,
        gafaelfawr_project_id=42,
        gafaelfawr_username=GAFAELFAWR_USERNAME,
    )
    assert exc_info.value.may_exist == PossibleResources(
        docverse_org="rubin", docverse_slug=DOCVERSE_SLUG
    )
    # Reporting the project is all: it is neither retried nor removed.
    assert route.call_count == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param(httpx2.ConnectError("refused"), id="connect-error"),
        pytest.param(httpx2.ConnectTimeout("timed out"), id="connect-timeout"),
        pytest.param(safir_error(403, "permission_denied"), id="rejected"),
    ],
)
async def test_docverse_project_that_was_never_created_is_not_reported(
    outcome: httpx.Response | Exception,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """A Docverse project request that never reached Docverse, or that
    Docverse rejected, proves no Docverse project was created.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    httpx2_mock.post(DOCVERSE_PROJECTS_URL).mock(side_effect=[outcome])

    with pytest.raises(ProjectCreationError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    assert exc_info.value.step == CreationStep.create_docverse_project
    assert exc_info.value.may_exist == PossibleResources()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
async def test_failed_docverse_push_reports_every_created_resource(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """A push that fails after Docverse registration leaves the repository,
    the Gafaelfawr GitHub project and the Docverse project behind, and the
    creation error names the push step and all three.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    git_clone.push_error = RuntimeError("push failed")

    with pytest.raises(ProjectCreationError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    assert exc_info.value.step == CreationStep.push
    assert exc_info.value.created == CreatedResources(
        github_repo_url=DOCVERSE_REPO_URL,
        gafaelfawr_project_id=42,
        gafaelfawr_username=GAFAELFAWR_USERNAME,
        docverse_org="rubin",
        docverse_slug=DOCVERSE_SLUG,
        docverse_published_url=DOCVERSE_PUBLISHED_URL,
    )
    assert exc_info.value.cause is git_clone.push_error


LTD_MODAL_VALUES = {
    "name": "testdoc",
    "title": "A test document",
    "github_org": "lsst-sqre",
}
"""Modal values for the ``ltd_annotated`` template."""

LTD_REPO_URL = "https://github.com/lsst-sqre/testdoc"
"""The repository ``ltd_annotated`` creates from `LTD_MODAL_VALUES`."""


@dataclass(frozen=True)
class LtdRegistrationFailure:
    """An LTD Keeper request that fails a product registration."""

    method: str
    """The method of the failing request."""

    url: str
    """The URL of the failing request."""

    status_code: int
    """The status LTD Keeper answers the request with."""

    may_exist: PossibleResources
    """What the failure leaves as resources that may exist."""


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(
            LtdRegistrationFailure(
                method="POST",
                url="https://keeper.lsst.codes/products/",
                status_code=500,
                may_exist=PossibleResources(ltd_product_slug="testdoc"),
            ),
            id="server-error",
        ),
        pytest.param(
            LtdRegistrationFailure(
                method="POST",
                url="https://keeper.lsst.codes/products/",
                status_code=400,
                may_exist=PossibleResources(),
            ),
            id="rejected",
        ),
        pytest.param(
            LtdRegistrationFailure(
                method="GET",
                url="https://keeper.lsst.codes/token",
                status_code=503,
                may_exist=PossibleResources(),
            ),
            id="no-token",
        ),
    ],
)
async def test_failed_ltd_registration_reports_the_repository(
    failure: LtdRegistrationFailure,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """An LTD Keeper registration that fails once the repository exists is
    a creation error naming the LTD Keeper step and the repository, and
    nothing is pushed.

    A server error in answer to the product's request leaves unknown whether
    LTD Keeper created the product, so it may exist. A 4xx rejection of it,
    or a failure to get the token the request needs, proves it does not.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_ltd_keeper(httpx2_mock, slug="testdoc")
    httpx2_mock.route(method=failure.method, url=failure.url).mock(
        return_value=httpx.Response(failure.status_code)
    )

    with pytest.raises(ProjectCreationError) as exc_info:
        await create_project(
            template="ltd_annotated",
            github_client=github_client,
            modal_values=LTD_MODAL_VALUES,
        )

    assert exc_info.value.step == CreationStep.register_ltd_product
    assert exc_info.value.created == CreatedResources(
        github_repo_url=LTD_REPO_URL
    )
    assert exc_info.value.may_exist == failure.may_exist
    assert isinstance(exc_info.value.cause, httpx2.HTTPStatusError)
    assert git_clone.pushes == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_ltd_product_whose_lookup_fails_may_exist(
    httpx2_mock: respx.MockRouter, github_client: FakeGitHubClient
) -> None:
    """LTD Keeper accepts the product, but the follow-up request for it
    fails. The product is not reported as created, since the step never
    finished, but as one that may exist, so an operator knows to check for
    it.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_ltd_keeper(httpx2_mock, slug="testdoc")
    httpx2_mock.get("https://keeper.lsst.codes/products/testdoc").mock(
        return_value=httpx.Response(503)
    )

    with pytest.raises(ProjectCreationError) as exc_info:
        await create_project(
            template="ltd_annotated",
            github_client=github_client,
            modal_values=LTD_MODAL_VALUES,
        )

    assert exc_info.value.step == CreationStep.register_ltd_product
    assert exc_info.value.created == CreatedResources(
        github_repo_url=LTD_REPO_URL
    )
    assert exc_info.value.may_exist == PossibleResources(
        ltd_product_slug="testdoc"
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
@pytest.mark.parametrize(
    ("error", "may_exist"),
    [
        pytest.param(
            httpx2.ConnectError("refused"),
            PossibleResources(),
            id="never-sent",
        ),
        pytest.param(
            httpx2.ReadTimeout("timed out"),
            PossibleResources(ltd_product_slug="testdoc"),
            id="sent",
        ),
    ],
)
async def test_ltd_product_may_exist_unless_its_request_was_never_sent(
    error: Exception,
    may_exist: PossibleResources,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """A transport error for the product's request proves that LTD Keeper
    created no product only if it was raised before the request was sent,
    as a refused connection is. A timeout once the request was sent leaves
    it unknown, so the product may exist.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_ltd_keeper(httpx2_mock, slug="testdoc")
    httpx2_mock.post("https://keeper.lsst.codes/products/").mock(
        side_effect=error
    )

    with pytest.raises(ProjectCreationError) as exc_info:
        await create_project(
            template="ltd_annotated",
            github_client=github_client,
            modal_values=LTD_MODAL_VALUES,
        )

    assert exc_info.value.step == CreationStep.register_ltd_product
    assert exc_info.value.created == CreatedResources(
        github_repo_url=LTD_REPO_URL
    )
    assert exc_info.value.may_exist == may_exist
    assert exc_info.value.cause is error


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
async def test_failed_ltd_push_reports_the_ltd_product(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """A push that fails after LTD Keeper registration leaves the
    repository and the LTD Keeper product behind, and the creation error
    names the push step and both.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_ltd_keeper(httpx2_mock, slug="testdoc")
    git_clone.push_error = RuntimeError("push failed")

    with pytest.raises(ProjectCreationError) as exc_info:
        await create_project(
            template="ltd_annotated",
            github_client=github_client,
            modal_values=LTD_MODAL_VALUES,
        )

    assert exc_info.value.step == CreationStep.push
    assert exc_info.value.created == CreatedResources(
        github_repo_url=LTD_REPO_URL, ltd_product_slug="testdoc"
    )
    assert exc_info.value.cause is git_clone.push_error


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
@pytest.mark.parametrize(
    "name",
    [
        pytest.param("My_Docs", id="capitals-and-underscore"),
        pytest.param("pipe_tasks", id="underscore"),
        pytest.param("x.y", id="dot"),
        pytest.param("x", id="one-character"),
    ],
)
async def test_name_docverse_cannot_accept_fails_preflight(
    name: str,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """A repository name the user chose that Docverse can't take as a slug
    fails preflight with an error naming the repository name and Docverse's
    whole rule for it, before anything is created.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)
    gafaelfawr_route = mock_gafaelfawr(httpx2_mock)

    with pytest.raises(UnusableDocsProjectError) as exc_info:
        await create_project(
            template="docverse_document",
            github_client=github_client,
            modal_values=DOCVERSE_DOCUMENT_MODAL_VALUES | {"name": name},
            docverse=True,
        )

    error = exc_info.value
    assert error.project.slug == name
    assert error.github_owner == "lsst-sqre-testing"
    assert error.fields == {DocsProjectField.repository_name}
    [problem] = error.problems
    assert "2 to 128 characters" in problem.reason
    assert "lowercase letters, digits and hyphens" in problem.reason
    assert "start and end with a letter or digit" in problem.reason
    assert name in str(error)
    assert github_client.created == []
    assert gafaelfawr_route.call_count == 0
    assert docverse_route.call_count == 0
    assert git_clone.pushes == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
async def test_title_docverse_cannot_accept_fails_preflight(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """A title longer than Docverse allows fails preflight with an error
    naming the title, Docverse's limit and the title's length, before the
    repository is created.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)

    with pytest.raises(UnusableDocsProjectError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES | {"title": "x" * 300},
            docverse=True,
        )

    error = exc_info.value
    assert error.fields == {DocsProjectField.title}
    [problem] = error.problems
    assert "1 to 256 characters" in problem.reason
    assert "300" in problem.reason
    assert github_client.created == []
    assert git_clone.pushes == []
    assert docverse_route.call_count == 0


GAFAELFAWR_NAME_LIMIT = 64 - len("bot-gh-lsst-sqre-testing-")
"""The longest repository name in ``lsst-sqre-testing`` whose Gafaelfawr bot
username, ``bot-gh-lsst-sqre-testing-<name>``, fits Gafaelfawr's limit of 64
characters.
"""


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
async def test_name_too_long_for_a_gafaelfawr_username_fails_preflight(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """A repository name whose Gafaelfawr bot username would be longer than
    Gafaelfawr allows fails preflight, before the GitHub repository is
    created, even though Docverse would take it as a slug. The error says
    how long a name the repository's organization leaves room for.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)
    gafaelfawr_route = mock_gafaelfawr(httpx2_mock)
    name = "d" * (GAFAELFAWR_NAME_LIMIT + 1)

    with pytest.raises(UnusableDocsProjectError) as exc_info:
        await create_project(
            template="docverse_document",
            github_client=github_client,
            modal_values=DOCVERSE_DOCUMENT_MODAL_VALUES | {"name": name},
            docverse=True,
        )

    error = exc_info.value
    assert error.fields == {DocsProjectField.repository_name}
    [problem] = error.problems
    assert "Gafaelfawr" in problem.reason
    assert "64 characters" in problem.reason
    assert "`lsst-sqre-testing`" in problem.reason
    assert f"at most {GAFAELFAWR_NAME_LIMIT} characters" in problem.reason
    assert f"bot-gh-lsst-sqre-testing-{name}" in str(error)
    assert github_client.created == []
    assert gafaelfawr_route.call_count == 0
    assert docverse_route.call_count == 0
    assert git_clone.pushes == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_name_at_the_gafaelfawr_username_limit_is_created(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """A repository name whose Gafaelfawr bot username is exactly as long as
    Gafaelfawr allows passes preflight, and its project is provisioned.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    gafaelfawr_route = mock_gafaelfawr(httpx2_mock)
    name = "d" * GAFAELFAWR_NAME_LIMIT
    mock_docverse_preflight(httpx2_mock, slug=name)

    await create_project(
        template="docverse_document",
        github_client=github_client,
        modal_values=DOCVERSE_DOCUMENT_MODAL_VALUES | {"name": name},
        docverse=True,
    )

    assert [repo["name"] for repo in github_client.created] == [name]
    assert gafaelfawr_route.call_count == 1
    body = json.loads(gafaelfawr_route.calls[0].request.content)
    assert body["repository"] == f"lsst-sqre-testing/{name}"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_gafaelfawr_project_is_provisioned_for_the_repository(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """The repository's Gafaelfawr GitHub project comes from the annotation's
    project template, names the repository, and records the document's
    title and the Slack user who asked for it.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    gafaelfawr_route = mock_gafaelfawr(httpx2_mock)

    await create_project(
        template="technote_docverse",
        github_client=github_client,
        modal_values=DOCVERSE_MODAL_VALUES,
        docverse=True,
    )

    assert gafaelfawr_route.call_count == 1
    request = gafaelfawr_route.calls[0].request
    assert str(request.url) == GAFAELFAWR_PROVISION_URL
    assert request.headers["Authorization"] == f"Bearer {GAFAELFAWR_TOKEN}"
    assert json.loads(request.content) == {
        "repository": f"lsst-sqre-testing/{DOCVERSE_SLUG}",
        "description": "A Docverse technote",
        "requested_by": f"slack:{SLACK_USER_ID}",
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
@pytest.mark.parametrize("status_code", [200, 201])
async def test_gafaelfawr_project_is_logged(
    status_code: int,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """The provisioned project is a structured event with its ID, its bot
    user, and whether Gafaelfawr created it (201) or it already existed
    (200); both are success, and the Docverse project is created either way.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)
    github_repo = f"lsst-sqre-testing/{DOCVERSE_SLUG}"
    mock_gafaelfawr(
        httpx2_mock,
        response=httpx.Response(
            status_code,
            json=github_project_json(
                template="technote",
                repository=github_repo,
                repository_id=GITHUB_REPO_ID,
                repository_owner_id=GITHUB_OWNER_ID,
                project_id=7,
            ),
        ),
    )

    with capture_logs() as logs:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    assert docverse_route.call_count == 1
    events = [
        entry
        for entry in logs
        if entry["event"] == "gafaelfawr_github_project_provisioned"
    ]
    assert len(events) == 1
    assert events[0]["gafaelfawr_project_id"] == 7
    assert events[0]["gafaelfawr_username"] == (
        f"bot-gh-lsst-sqre-testing-{DOCVERSE_SLUG}"
    )
    assert events[0]["gafaelfawr_project_created"] is (status_code == 201)
    assert events[0]["gafaelfawr_template"] == "technote"
    assert events[0]["github_repo"] == github_repo
    assert events[0]["docs_platform"] == "docverse"
    assert events[0]["docverse_org"] == "rubin"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
@pytest.mark.parametrize(
    ("repository_id", "repository_owner_id"),
    [
        pytest.param(GITHUB_REPO_ID + 1, GITHUB_OWNER_ID, id="repository"),
        pytest.param(GITHUB_REPO_ID, GITHUB_OWNER_ID + 1, id="owner"),
    ],
)
async def test_github_project_for_another_repository_abandons_creation(
    repository_id: int,
    repository_owner_id: int,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """A Gafaelfawr GitHub project bound to a different repository or owner
    ID than the repository GitHub created would never accept its uploads,
    so the creation is abandoned before any Docverse request. The creation
    error names the repository-ID check, with the repository and the
    Gafaelfawr project already created.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)
    mock_gafaelfawr(
        httpx2_mock,
        repository_id=repository_id,
        repository_owner_id=repository_owner_id,
    )

    with pytest.raises(ProjectCreationError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    assert exc_info.value.step == CreationStep.check_github_project
    assert exc_info.value.created == CreatedResources(
        github_repo_url=DOCVERSE_REPO_URL,
        gafaelfawr_project_id=42,
        gafaelfawr_username=GAFAELFAWR_USERNAME,
    )
    cause = exc_info.value.cause
    assert isinstance(cause, GitHubProjectMismatchError)
    assert cause.project.repository_id == repository_id
    assert cause.project.repository_owner_id == repository_owner_id
    assert cause.repository.id == GITHUB_REPO_ID
    assert cause.repository.owner_id == GITHUB_OWNER_ID
    assert str(repository_id) in str(cause)
    assert docverse_route.call_count == 0
    assert github_client.patched == []
    assert git_clone.pushes == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
async def test_gafaelfawr_rejection_stops_before_docverse(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """A GitHub project Gafaelfawr refuses is a typed error carrying its
    error type, raised after the repository exists but before any Docverse
    request. The creation error names the Gafaelfawr step and the
    repository as the only thing created.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)
    gafaelfawr_route = mock_gafaelfawr(
        httpx2_mock,
        response=httpx.Response(
            409,
            json={
                "detail": [
                    {
                        "msg": "Template technote is disabled",
                        "type": "template_disabled",
                    }
                ]
            },
        ),
    )

    with pytest.raises(ProjectCreationError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    assert exc_info.value.step == CreationStep.provision_gafaelfawr_project
    assert exc_info.value.created == CreatedResources(
        github_repo_url=DOCVERSE_REPO_URL
    )
    # Gafaelfawr refused the project, so it does not exist.
    assert exc_info.value.may_exist == PossibleResources()
    cause = exc_info.value.cause
    assert exc_info.value.__cause__ is cause
    assert isinstance(cause, GafaelfawrApiError)
    assert cause.status_code == 409
    assert cause.error_type == "template_disabled"
    assert gafaelfawr_route.call_count == 1
    assert [repo["name"] for repo in github_client.created] == [DOCVERSE_SLUG]
    assert docverse_route.call_count == 0
    assert git_clone.pushes == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
@pytest.mark.parametrize(
    "outcomes",
    [
        pytest.param(
            [httpx.Response(502) for _ in range(MAX_ATTEMPTS)],
            id="server-error",
        ),
        pytest.param(
            [httpx2.ReadTimeout("timed out") for _ in range(MAX_ATTEMPTS)],
            id="timeout",
        ),
        pytest.param(
            [
                httpx2.ReadTimeout("timed out"),
                *(
                    httpx2.ConnectError("refused")
                    for _ in range(MAX_ATTEMPTS - 1)
                ),
            ],
            id="timeout-then-unreachable",
        ),
        pytest.param(
            [httpx.Response(201, text="<html>Created</html>")],
            id="unparsable-success",
        ),
    ],
)
async def test_unconfirmed_gafaelfawr_project_may_exist(
    outcomes: list[httpx.Response | Exception],
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """A Gafaelfawr GitHub project whose provisioning was sent but whose
    outcome is unknown, once the retries are exhausted, may exist. A failure
    to connect proves nothing after an earlier attempt that may have reached
    Gafaelfawr. Nothing is sent to Docverse.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)
    httpx2_mock.post(GAFAELFAWR_PROVISION_URL).mock(side_effect=outcomes)

    with pytest.raises(ProjectCreationError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    assert exc_info.value.step == CreationStep.provision_gafaelfawr_project
    assert exc_info.value.created == CreatedResources(
        github_repo_url=DOCVERSE_REPO_URL
    )
    assert exc_info.value.may_exist == PossibleResources(
        gafaelfawr_username=GAFAELFAWR_USERNAME
    )
    assert docverse_route.call_count == 0


NO_GAFAELFAWR_CASES = [
    pytest.param(
        "ltd_annotated",
        {
            "name": "testdoc",
            "title": "A test document",
            "github_org": "lsst-sqre",
        },
        "testdoc",
        id="ltd-annotated",
    ),
    pytest.param(
        "technote_rst",
        {"title": "A technote", "Series": "test"},
        "testn-001",
        id="ltd-legacy",
    ),
    pytest.param("safir_fastapi_app", MODAL_VALUES, None, id="no-docs"),
]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
@pytest.mark.parametrize(
    ("template_name", "modal_values", "ltd_slug"), NO_GAFAELFAWR_CASES
)
async def test_non_docverse_templates_make_no_gafaelfawr_request(
    template_name: str,
    modal_values: dict[str, str],
    ltd_slug: str | None,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """LTD-registered and unannotated templates never touch Gafaelfawr or
    Docverse, even where both are configured.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    if ltd_slug is not None:
        mock_ltd_keeper(httpx2_mock, slug=ltd_slug)
    docverse_route = mock_docverse(httpx2_mock)
    gafaelfawr_route = mock_gafaelfawr(httpx2_mock)

    await create_project(
        template=template_name,
        github_client=github_client,
        modal_values=modal_values,
        docverse=True,
    )

    assert len(github_client.created) == 1
    assert gafaelfawr_route.call_count == 0
    assert docverse_route.call_count == 0
    assert "roundtable.example.org" not in {
        call.request.url.host for call in httpx2_mock.calls
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
async def test_gafaelfawr_missing_from_discovery_fails_preflight(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """If service discovery doesn't list Gafaelfawr's v1 API, the GitHub
    project could never be provisioned, so the creation stops in preflight
    with a configuration error before the repository is created.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)
    mock_discovery(httpx2_mock, gafaelfawr=False)
    gafaelfawr_route = mock_gafaelfawr(httpx2_mock)

    with pytest.raises(DocverseNotConfiguredError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    assert exc_info.value.template_name == "technote_docverse"
    assert "gafaelfawr" in exc_info.value.reason
    assert github_client.created == []
    assert git_clone.pushes == []
    assert gafaelfawr_route.call_count == 0
    assert docverse_route.call_count == 0


TECHNOTE_MODAL_VALUES = {"title": "A technote", "Series": "test"}
"""Modal values for the ``technote_rst`` template."""

TECHNOTE_OWNER = "lsst-sqre-testing"
"""The GitHub organization `TECHNOTE_MODAL_VALUES` creates technotes in."""


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_taken_technote_name_is_created_with_the_next_number(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
    renderer: FakeRenderer,
) -> None:
    """When another creation takes the assigned technote number between the
    listing and the repository creation, the technote gets the next number:
    the template is rendered again with it, and that render is what is
    pushed to the repository created with it.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    ltd_route = mock_ltd_keeper(httpx2_mock, slug="testn-002")
    github_client.taken = {"testn-001"}

    await create_project(
        template="technote_rst",
        github_client=github_client,
        modal_values=TECHNOTE_MODAL_VALUES,
    )

    assert github_client.refused == ["testn-001"]
    assert [repo["name"] for repo in github_client.created] == ["testn-002"]
    assert [
        call["template_values"]["serial_number"] for call in renderer.calls
    ] == ["001", "002"]
    assert git_clone.paths == [renderer.project_dirs[-1]]
    assert git_clone.pushes == [
        f"https://github.com/{TECHNOTE_OWNER}/testn-002"
    ]
    assert json.loads(ltd_route.calls[0].request.content)["slug"] == (
        "testn-002"
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_skipped_serial_number_is_logged(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """A number taken by another creation is an ordinary race, logged as a
    skipped serial number with the number, the reason and the attempt.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_ltd_keeper(httpx2_mock, slug="testn-003")
    github_client.taken = {"testn-001", "testn-002"}

    with capture_logs() as logs:
        await create_project(
            template="technote_rst",
            github_client=github_client,
            modal_values=TECHNOTE_MODAL_VALUES,
        )

    events = [
        entry for entry in logs if entry["event"] == "serial_number_skipped"
    ]
    assert [
        (event["serial_number"], event["reason"], event["attempt"])
        for event in events
    ] == [(1, "github_name_conflict", 1), (2, "github_name_conflict", 2)]
    assert [event["github_repo"] for event in events] == [
        f"{TECHNOTE_OWNER}/testn-001",
        f"{TECHNOTE_OWNER}/testn-002",
    ]
    assert {event["log_level"] for event in events} == {"info"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_technote_creation_gives_up_after_the_attempt_limit(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
    renderer: FakeRenderer,
) -> None:
    """When the number of every attempt is taken, the creation is abandoned
    with an error naming the numbers tried. Every refused creation created
    nothing, so nothing exists and nothing is registered or pushed.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    ltd_route = httpx2_mock.post("https://keeper.lsst.codes/products/")
    github_client.taken = {"testn-001", "testn-002", "testn-003", "testn-004"}

    with pytest.raises(NoFreeSerialNumberError) as exc_info:
        await create_project(
            template="technote_rst",
            github_client=github_client,
            modal_values=TECHNOTE_MODAL_VALUES,
        )

    assert MAX_SERIAL_ATTEMPTS == 3
    assert exc_info.value.serial_numbers == (1, 2, 3)
    assert exc_info.value.repository_names == (
        "testn-001",
        "testn-002",
        "testn-003",
    )
    assert exc_info.value.github_owner == TECHNOTE_OWNER
    assert [skip.reason for skip in exc_info.value.skipped] == [
        SerialNumberSkipReason.github_name_conflict
    ] * MAX_SERIAL_ATTEMPTS
    assert (
        "testn-001 (GitHub name conflict), testn-002 (GitHub name conflict), "
        "testn-003 (GitHub name conflict)"
    ) in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, GitHubRepoNameConflictError)
    assert github_client.refused == ["testn-001", "testn-002", "testn-003"]
    assert github_client.created == []
    assert len(renderer.calls) == MAX_SERIAL_ATTEMPTS
    assert ltd_route.call_count == 0
    assert git_clone.pushes == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
@pytest.mark.parametrize(
    ("taken", "created"),
    [
        pytest.param({"testn-002"}, "testn-003", id="two-attempts"),
        pytest.param(
            {"testn-002", "testn-003"}, "testn-004", id="three-attempts"
        ),
    ],
)
async def test_github_listing_is_requested_once_per_creation(
    taken: set[str],
    created: str,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """The GitHub organization's repositories are listed once per creation.
    A number GitHub refuses because another creation took its name is ruled
    out, so later attempts reuse the numbers the listing found rather than
    listing the repositories again.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_ltd_keeper(httpx2_mock, slug=created)
    github_client.repos = ["testn-001"]
    github_client.taken = taken

    await create_project(
        template="technote_rst",
        github_client=github_client,
        modal_values=TECHNOTE_MODAL_VALUES,
    )

    assert github_client.listings == 1
    assert github_client.refused == sorted(taken)
    assert [repo["name"] for repo in github_client.created] == [created]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            github_error(
                422,
                github_error_body(
                    {
                        "resource": "Repository",
                        "code": "invalid",
                        "field": "homepage",
                    }
                ),
            ),
            id="other-422",
        ),
        pytest.param(
            github_error(403, {"message": "Resource not accessible"}),
            id="forbidden",
        ),
        pytest.param(
            github_error(502, {"message": "Server Error"}), id="server-error"
        ),
    ],
)
async def test_other_technote_creation_errors_are_not_retried(
    error: Exception,
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    renderer: FakeRenderer,
) -> None:
    """Only a taken name moves on to the next number. Any other refusal of
    the technote's repository propagates as it is, after one attempt.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    github_client.error = error

    with capture_logs() as logs, pytest.raises(type(error)) as exc_info:
        await create_project(
            template="technote_rst",
            github_client=github_client,
            modal_values=TECHNOTE_MODAL_VALUES,
        )

    assert exc_info.value is error
    assert github_client.refused == ["testn-001"]
    assert len(renderer.calls) == 1
    assert not [
        entry for entry in logs if entry["event"] == "serial_number_skipped"
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_taken_user_chosen_name_is_not_retried(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    renderer: FakeRenderer,
) -> None:
    """A repository name the user chose is never swapped for another: when
    it is taken, the creation stops with a name-conflict error after one
    attempt, and nothing is created.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    github_client.taken = {"testapp"}

    with pytest.raises(GitHubRepoNameConflictError) as exc_info:
        await create_project(github_client=github_client, modal_values=None)

    assert exc_info.value.owner == "lsst-sqre"
    assert exc_info.value.name == "testapp"
    assert github_client.refused == ["testapp"]
    assert github_client.created == []
    assert len(renderer.calls) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_docverse_technote_checks_the_slug_of_the_next_number(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """For a Docverse technote, the next number's slug is checked in
    Docverse before its repository is created, in case it was taken since
    the listing, and the Docverse project is created with that number.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)
    next_slug_route = mock_docverse_slug(httpx2_mock, "testn-002")
    github_client.taken = {DOCVERSE_SLUG}

    await create_project(
        template="technote_docverse",
        github_client=github_client,
        modal_values=DOCVERSE_MODAL_VALUES,
        docverse=True,
    )

    assert next_slug_route.call_count == 1
    assert [repo["name"] for repo in github_client.created] == ["testn-002"]
    assert docverse_route.call_count == 1
    body = json.loads(docverse_route.calls[0].request.content)
    assert body["slug"] == "testn-002"
    assert body["github"] == {"owner": TECHNOTE_OWNER, "repo": "testn-002"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_docverse_organization_is_checked_once_across_attempts(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """The preflight checks that don't depend on the repository name, the
    Docverse organization and templatebot's admin role in it, run once per
    creation, while the slug of each number tried is checked on its own
    attempt.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    preflight = mock_docverse_preflight(httpx2_mock)
    next_slug_route = mock_docverse_slug(httpx2_mock, "testn-002")
    github_client.taken = {DOCVERSE_SLUG}

    await create_project(
        template="technote_docverse",
        github_client=github_client,
        modal_values=DOCVERSE_MODAL_VALUES,
        docverse=True,
    )

    assert github_client.refused == [DOCVERSE_SLUG]
    assert preflight.organization.call_count == 1
    assert preflight.role.call_count == 1
    assert preflight.project.call_count == 1
    assert next_slug_route.call_count == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
@pytest.mark.parametrize(
    "deleted", [False, True], ids=["live", "soft-deleted"]
)
async def test_taken_docverse_slug_of_a_technote_moves_on_to_the_next_number(
    deleted: bool,  # noqa: FBT001
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
    renderer: FakeRenderer,
) -> None:
    """A technote number that is free on GitHub but whose slug was taken in
    Docverse after the listing, even by a soft-deleted project, is skipped
    instead of failing the request, since the user can't choose the number.
    The technote is created with the next number free in both, rendered with
    that number, and no repository is ever attempted with the skipped one.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)
    gafaelfawr_route = mock_gafaelfawr(httpx2_mock)
    mock_docverse_preflight(
        httpx2_mock, project=taken_docverse_project(deleted=deleted)
    )
    next_slug_route = mock_docverse_slug(httpx2_mock, "testn-002")

    await create_project(
        template="technote_docverse",
        github_client=github_client,
        modal_values=DOCVERSE_MODAL_VALUES,
        docverse=True,
    )

    assert next_slug_route.call_count == 1
    assert github_client.refused == []
    assert [repo["name"] for repo in github_client.created] == ["testn-002"]
    assert [
        call["template_values"]["serial_number"] for call in renderer.calls
    ] == ["001", "002"]
    assert git_clone.paths == [renderer.project_dirs[-1]]
    assert git_clone.pushes == [
        f"https://github.com/{TECHNOTE_OWNER}/testn-002"
    ]
    provisioned = json.loads(gafaelfawr_route.calls[0].request.content)
    assert provisioned["repository"] == f"{TECHNOTE_OWNER}/testn-002"
    assert json.loads(docverse_route.calls[0].request.content)["slug"] == (
        "testn-002"
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_skipped_docverse_slug_is_logged(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """A technote number skipped because its Docverse slug was taken after
    the listing is logged as a skipped serial number, with the number, the
    reason and the attempt, and with the Docverse organization, the slug and
    whether its project is soft-deleted. Without an operator alert webhook,
    this warning is the only report of the skip.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    mock_docverse_preflight(
        httpx2_mock, project=taken_docverse_project(deleted=True)
    )
    mock_docverse_slug(httpx2_mock, "testn-002")

    with capture_logs() as logs:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    events = [
        entry for entry in logs if entry["event"] == "serial_number_skipped"
    ]
    assert len(events) == 1
    event = events[0]
    assert event["log_level"] == "warning"
    assert (event["serial_number"], event["reason"], event["attempt"]) == (
        1,
        "docverse_slug_taken",
        1,
    )
    assert event["github_repo"] == f"{TECHNOTE_OWNER}/{DOCVERSE_SLUG}"
    assert event["docverse_org"] == "rubin"
    assert event["docverse_slug"] == DOCVERSE_SLUG
    assert event["docverse_project_deleted"] is True


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
@pytest.mark.parametrize(
    "deleted", [False, True], ids=["live", "soft-deleted"]
)
async def test_skipped_docverse_slug_alerts_the_operator(
    deleted: bool,  # noqa: FBT001
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """Operators get an informational alert for a technote number skipped
    because its Docverse slug was taken after the listing, even though the
    creation goes on to succeed. It names the request, the Docverse
    organization, the slug and whether its project is soft-deleted. Like the
    unknown-author alert, it carries no exception.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)
    mock_docverse_preflight(
        httpx2_mock, project=taken_docverse_project(deleted=deleted)
    )
    mock_docverse_slug(httpx2_mock, "testn-002")

    await create_project(
        template="technote_docverse",
        github_client=github_client,
        modal_values=DOCVERSE_MODAL_VALUES,
        docverse=True,
        alert_webhook=ALERT_WEBHOOK_URL,
    )

    assert [repo["name"] for repo in github_client.created] == ["testn-002"]
    assert alert_route.call_count == 1
    request = alert_route.calls[0].request
    assert alert_fields(request) == {
        "Template": "technote_docverse",
        "Type": "project",
        "Channel": CHANNEL_ID,
        "User": SLACK_USER_ID,
        "Docverse organization": "rubin",
        "Skipped slug": DOCVERSE_SLUG,
        "Soft-deleted": "Yes" if deleted else "No",
    }
    alert = request.content.decode()
    assert f"`{DOCVERSE_SLUG}`" in alert
    assert "Exception" not in alert
    assert "Abandoned" not in alert


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_docverse_skip_and_github_conflict_share_the_attempts(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """Docverse slugs taken after the listing and GitHub names rule numbers
    out in the same attempts: a technote whose first number's slug is taken
    in Docverse and whose second number another creation takes on GitHub is
    created with the third. Only the Docverse skip alerts the operators.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    docverse_route = mock_docverse(httpx2_mock)
    mock_docverse_preflight(httpx2_mock, project=taken_docverse_project())
    mock_docverse_slug(httpx2_mock, "testn-002")
    mock_docverse_slug(httpx2_mock, "testn-003")
    github_client.taken = {"testn-002"}

    with capture_logs() as logs:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
            alert_webhook=ALERT_WEBHOOK_URL,
        )

    assert github_client.refused == ["testn-002"]
    assert [repo["name"] for repo in github_client.created] == ["testn-003"]
    assert json.loads(docverse_route.calls[0].request.content)["slug"] == (
        "testn-003"
    )
    events = [
        entry for entry in logs if entry["event"] == "serial_number_skipped"
    ]
    assert [
        (event["serial_number"], event["reason"], event["attempt"])
        for event in events
    ] == [(1, "docverse_slug_taken", 1), (2, "github_name_conflict", 2)]
    assert alert_route.call_count == 1
    skipped_slug = alert_fields(alert_route.calls[0].request)["Skipped slug"]
    assert skipped_slug == DOCVERSE_SLUG


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer")
async def test_docverse_skips_count_toward_the_attempt_limit(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
) -> None:
    """A number skipped for a Docverse slug taken after the listing uses up
    an attempt, as a GitHub name conflict does. When every attempt's number
    is taken either way, the creation is abandoned with nothing created, and
    the error says why each number was skipped.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)
    gafaelfawr_route = mock_gafaelfawr(httpx2_mock)
    mock_docverse_preflight(httpx2_mock, project=taken_docverse_project())
    mock_docverse_slug(httpx2_mock, "testn-002")
    mock_docverse_slug(
        httpx2_mock,
        "testn-003",
        project=taken_docverse_project(slug="testn-003", deleted=True),
    )
    github_client.taken = {"testn-002"}

    with pytest.raises(NoFreeSerialNumberError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    error = exc_info.value
    assert error.serial_numbers == (1, 2, 3)
    assert [skip.reason for skip in error.skipped] == [
        SerialNumberSkipReason.docverse_slug_taken,
        SerialNumberSkipReason.github_name_conflict,
        SerialNumberSkipReason.docverse_slug_taken,
    ]
    assert (
        "testn-001 (Docverse slug taken in rubin), "
        "testn-002 (GitHub name conflict), "
        "testn-003 (Docverse slug taken in rubin by a soft-deleted project)"
    ) in str(error)
    assert isinstance(error.__cause__, DocverseSlugTakenError)
    assert github_client.refused == ["testn-002"]
    assert github_client.created == []
    assert gafaelfawr_route.call_count == 0
    assert docverse_route.call_count == 0
    assert git_clone.pushes == []


DOCVERSE_HELD_PROJECTS = [
    # The project of testn-001, which is also on GitHub.
    listed_docverse_project("testn-001"),
    # Free on GitHub, but held in Docverse: a soft-deleted project, the
    # live project of a deleted or renamed repository, and another
    # soft-deleted project.
    listed_docverse_project("testn-002", deleted=True),
    listed_docverse_project("testn-003"),
    listed_docverse_project("testn-004", deleted=True),
    # Not numbered documents of the series.
    listed_docverse_project("dmtn-005"),
    listed_docverse_project("testn-guide"),
]
"""A ``rubin`` organization listing that holds the three lowest numbers of
the ``TESTN`` series that are free on GitHub when only ``testn-001`` exists
there.
"""


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_docverse_held_numbers_are_ruled_out_before_the_first_attempt(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    renderer: FakeRenderer,
) -> None:
    """Every number of the series whose slug a Docverse project holds, live
    or soft-deleted, is ruled out from the organization's project listing
    before the first number is assigned. However many such numbers there
    are, the technote is created on the first attempt with the lowest number
    free on GitHub and in Docverse, rendered once, and without an operator
    alert or a skipped serial number.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    docverse_route = mock_docverse(httpx2_mock)
    mock_docverse_listing(httpx2_mock, projects=DOCVERSE_HELD_PROJECTS)
    next_slug_route = mock_docverse_slug(httpx2_mock, "testn-005")
    github_client.repos = ["testn-001"]

    with capture_logs() as logs:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
            alert_webhook=ALERT_WEBHOOK_URL,
        )

    assert github_client.refused == []
    assert [repo["name"] for repo in github_client.created] == ["testn-005"]
    assert [
        call["template_values"]["serial_number"] for call in renderer.calls
    ] == ["005"]
    assert next_slug_route.call_count == 1
    assert json.loads(docverse_route.calls[0].request.content)["slug"] == (
        "testn-005"
    )
    assert alert_route.call_count == 0
    assert not [
        entry for entry in logs if entry["event"] == "serial_number_skipped"
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
async def test_docverse_held_numbers_are_logged_in_one_event(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """The numbers ruled out from the Docverse listing are logged together,
    in one event naming the Docverse organization and the series, including
    those that are also taken on GitHub.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    mock_docverse_listing(httpx2_mock, projects=DOCVERSE_HELD_PROJECTS)
    mock_docverse_slug(httpx2_mock, "testn-005")
    github_client.repos = ["testn-001"]

    with capture_logs() as logs:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    events = [
        entry for entry in logs if entry["event"] == "serial_numbers_excluded"
    ]
    assert len(events) == 1
    event = events[0]
    assert event["log_level"] == "info"
    assert event["docs_platform"] == "docverse"
    assert event["docverse_org"] == "rubin"
    assert event["series"] == "TESTN"
    assert event["excluded_numbers"] == [1, 2, 3, 4]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "git_clone")
async def test_docverse_listing_is_requested_once_per_creation(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    renderer: FakeRenderer,
) -> None:
    """The Docverse organization's projects are listed once per creation:
    when another creation takes the first number on GitHub, the second
    attempt still rules out the numbers the listing found, without listing
    the projects again.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_docverse(httpx2_mock)
    listing_route = mock_docverse_listing(
        httpx2_mock,
        projects=[listed_docverse_project("testn-002", deleted=True)],
    )
    mock_docverse_slug(httpx2_mock, "testn-003")
    github_client.taken = {DOCVERSE_SLUG}

    await create_project(
        template="technote_docverse",
        github_client=github_client,
        modal_values=DOCVERSE_MODAL_VALUES,
        docverse=True,
    )

    assert listing_route.call_count == 1
    assert github_client.refused == [DOCVERSE_SLUG]
    assert [repo["name"] for repo in github_client.created] == ["testn-003"]
    assert [
        call["template_values"]["serial_number"] for call in renderer.calls
    ] == ["001", "003"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
@pytest.mark.parametrize(
    ("template_name", "modal_values"),
    [
        pytest.param(
            "docverse_document",
            DOCVERSE_DOCUMENT_MODAL_VALUES,
            id="docverse-user-named",
        ),
        pytest.param(
            "technote_rst",
            TECHNOTE_MODAL_VALUES,
            id="ltd-unannotated-technote",
        ),
    ],
)
async def test_only_docverse_technotes_list_docverse_projects(
    template_name: str,
    modal_values: dict[str, str],
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """Only a template whose repository names templatebot assigns lists the
    Docverse organization's projects. A Docverse template whose name the
    user chose relies on its slug check alone, and a technote registered
    with LSST the Docs never asks Docverse, even where it is configured.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    mock_ltd_keeper(httpx2_mock, slug="testn-001")
    mock_docverse(httpx2_mock)
    mock_docverse_slug(httpx2_mock, DOCVERSE_DOCUMENT_SLUG)
    listing_route = mock_docverse_listing(
        httpx2_mock, projects=[listed_docverse_project("testn-001")]
    )

    await create_project(
        template=template_name,
        github_client=github_client,
        modal_values=modal_values,
        docverse=True,
    )

    assert len(github_client.created) == 1
    assert listing_route.call_count == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep")
async def test_docverse_listing_failure_creates_nothing(
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
    git_clone: FakeGitClone,
    renderer: FakeRenderer,
) -> None:
    """A failure to list the Docverse organization's projects, such as a
    server error that outlasts the retries, stops the creation before the
    first number is assigned: it propagates as Docverse's own error, like
    any other Docverse failure in preflight, and nothing is rendered or
    created.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    docverse_route = mock_docverse(httpx2_mock)
    gafaelfawr_route = mock_gafaelfawr(httpx2_mock)
    preflight = mock_docverse_preflight(httpx2_mock)
    listing_route = mock_docverse_listing(
        httpx2_mock, response=httpx.Response(503)
    )

    with pytest.raises(DocverseApiError) as exc_info:
        await create_project(
            template="technote_docverse",
            github_client=github_client,
            modal_values=DOCVERSE_MODAL_VALUES,
            docverse=True,
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.method == "GET"
    assert listing_route.call_count == MAX_ATTEMPTS
    assert preflight.project.call_count == 0
    assert renderer.calls == []
    assert github_client.created == []
    assert gafaelfawr_route.call_count == 0
    assert docverse_route.call_count == 0
    assert git_clone.pushes == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_retry_sleep", "renderer", "git_clone")
@pytest.mark.parametrize(
    "deleted", [False, True], ids=["live", "soft-deleted"]
)
async def test_skipped_docverse_slug_alert_suggests_clearing_only_live_slugs(
    deleted: bool,  # noqa: FBT001
    httpx2_mock: respx.MockRouter,
    github_client: FakeGitHubClient,
) -> None:
    """The alert for a slug taken after the listing suggests clearing it in
    Docverse only if its project is live. Docverse never releases a
    soft-deleted project's slug, so for one the alert says the number can't
    be used instead.
    """
    httpx2_mock.post(CHAT_UPDATE_URL).mock(
        return_value=httpx.Response(200, json=OK)
    )
    alert_route = httpx2_mock.post(ALERT_WEBHOOK_URL).mock(
        return_value=httpx.Response(200, text="ok")
    )
    mock_docverse(httpx2_mock)
    mock_docverse_preflight(
        httpx2_mock, project=taken_docverse_project(deleted=deleted)
    )
    mock_docverse_slug(httpx2_mock, "testn-002")

    await create_project(
        template="technote_docverse",
        github_client=github_client,
        modal_values=DOCVERSE_MODAL_VALUES,
        docverse=True,
        alert_webhook=ALERT_WEBHOOK_URL,
    )

    assert alert_route.call_count == 1
    alert = alert_route.calls[0].request.content.decode()
    assert ("clear the slug" in alert) is not deleted
    assert ("never releases" in alert) is deleted
