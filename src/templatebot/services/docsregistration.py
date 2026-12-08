"""Registration of a new project's documentation with a docs platform."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import Enum
from typing import ClassVar

from docverse.models import (
    DefaultEditionConfig,
    OrgRole,
    ProjectCreate,
    ProjectGitHubBindingCreate,
)
from httpx2 import (
    ConnectError,
    ConnectTimeout,
    HTTPStatusError,
    PoolTimeout,
    Request,
    TransportError,
    codes,
)
from pydantic import ValidationError
from rubin.repertoire import RepertoireError
from structlog.stdlib import BoundLogger

from templatebot.storage.docverseclient import (
    DocverseApiError,
    DocverseClient,
    DocverseNotDiscoveredError,
)
from templatebot.storage.gafaelfawrclient import (
    GITHUB_BOT_USERNAME_MAX_LENGTH,
    GafaelfawrApiError,
    GafaelfawrClient,
    GafaelfawrNotDiscoveredError,
    GitHubProject,
    derive_github_bot_username,
)
from templatebot.storage.ltdclient import LtdClient
from templatebot.templateannotation import (
    DocverseDocsSettings,
    LtdDocsSettings,
)

from .creationprogress import CreationProgress, CreationStep, PossibleResources

__all__ = [
    "CreatedRepository",
    "DocsProject",
    "DocsProjectField",
    "DocsProjectProblem",
    "DocsRegistrar",
    "DocsSite",
    "DocverseAdminRoleMissingError",
    "DocverseDocsRegistrar",
    "DocverseNotConfiguredError",
    "DocverseOrganizationError",
    "DocverseOrganizationUnavailableError",
    "DocverseSlugTakenError",
    "GitHubProjectMismatchError",
    "LtdDocsRegistrar",
    "UnusableDocsProjectError",
]

_ORGANIZATION_UNAVAILABLE_STATUSES = frozenset(
    {codes.UNAUTHORIZED, codes.FORBIDDEN, codes.NOT_FOUND}
)
"""Docverse statuses for an organization templatebot cannot use.

Each is a setup problem: a missing organization, a token Docverse does not
accept, or no role in the organization. Any other failure, such as a server
error, is not.
"""


_UNSENT_REQUEST_ERRORS = (ConnectError, ConnectTimeout, PoolTimeout)
"""Transport errors raised before a request reaches the service.

Each is raised while waiting for or opening a connection, so the request
was never sent. This proves that a request that is never retried created
nothing. A retried request may have reached the service on an earlier
attempt.
"""


def _ltd_product_not_created(error: Exception) -> bool:
    """Whether an error of `LtdClient.register_ltd_product` proves that LTD
    Keeper created no product.

    Only a 4xx rejection of the product's POST request, or a failure to
    connect for it, proves that. Any other failure leaves it unknown,
    including any failure of the follow-up GET request, which is only sent
    once LTD Keeper accepted the product.
    """
    match error:
        case HTTPStatusError(request=Request(method="POST"), response=r):
            return r.status_code < codes.INTERNAL_SERVER_ERROR
        case TransportError(request=Request(method="POST")):
            return isinstance(error, _UNSENT_REQUEST_ERRORS)
        case _:
            return False


def _docverse_project_not_created(error: Exception) -> bool:
    """Whether an error of `DocverseClient.create_project` proves that
    Docverse created no project.

    A 4xx rejection proves that, and so does a failure before the request
    was sent: service discovery failing, or a failure to connect, since the
    request is never retried. Any other failure leaves it unknown: a server
    error, a timeout or lost connection once the request was sent, or a
    success response that can't be read.
    """
    match error:
        case DocverseApiError(status_code=status_code):
            return status_code < codes.INTERNAL_SERVER_ERROR
        case DocverseNotDiscoveredError() | RepertoireError():
            return True
        case _:
            return isinstance(error, _UNSENT_REQUEST_ERRORS)


def _github_project_not_created(error: Exception) -> bool:
    """Whether an error of `GafaelfawrClient.provision_github_project`
    proves that Gafaelfawr created no GitHub project.

    A 4xx rejection proves that, since provisioning is idempotent and an
    earlier attempt's project would have been returned instead, and so does
    service discovery failing before any request was sent. Any other failure
    leaves it unknown: a server error or a transport error after the
    retries, even a failure to connect, since an earlier attempt may have
    reached Gafaelfawr, or a success response that can't be read.
    """
    match error:
        case GafaelfawrApiError(status_code=status_code):
            return status_code < codes.INTERNAL_SERVER_ERROR
        case GafaelfawrNotDiscoveredError() | RepertoireError():
            return True
        case _:
            return False


def _docverse_length_limits(field: str) -> tuple[int, int]:
    """Look up the shortest and longest value Docverse accepts for a field
    of a new project.

    Parameters
    ----------
    field
        The field of Docverse's project creation request, such as ``slug``.

    Returns
    -------
    tuple of int
        The minimum and maximum lengths, from Docverse's own request model.
    """
    schema = ProjectCreate.model_json_schema()["properties"][field]
    return schema["minLength"], schema["maxLength"]


class DocverseNotConfiguredError(Exception):
    """Raised when a template registers its documentation with Docverse but
    this templatebot environment cannot register projects with Docverse.

    This is found in preflight, so nothing has been created when it is
    raised.

    Parameters
    ----------
    template_name
        The name of the Docverse-annotated template.
    reason
        What is missing from this environment. It is part of this error's
        message, so an operator alert shows it.
    """

    def __init__(self, *, template_name: str, reason: str) -> None:
        self.template_name = template_name
        self.reason = reason
        super().__init__(
            f"The {template_name} template registers its documentation with "
            "Docverse, but Docverse registration is not configured in this "
            f"templatebot environment: {reason}"
        )


class DocverseOrganizationError(Exception):
    """Raised in preflight when templatebot cannot create projects in the
    Docverse organization a template's annotation names.

    This is a setup problem for templatebot's operators rather than for the
    user or the template. It is found in preflight, so nothing has been
    created when it is raised.

    Parameters
    ----------
    org
        The slug of the Docverse organization.
    message
        The error's message, which an operator alert shows.
    """

    def __init__(self, *, org: str, message: str) -> None:
        self.org = org
        super().__init__(message)


class DocverseOrganizationUnavailableError(DocverseOrganizationError):
    """Raised in preflight when the Docverse organization a template's
    annotation names does not exist, or templatebot's token cannot reach it.

    Parameters
    ----------
    org
        The slug of the Docverse organization.
    error
        Docverse's response to the request for the organization. Its status
        and error type are part of this error's message.
    """

    def __init__(self, *, org: str, error: DocverseApiError) -> None:
        self.status_code = error.status_code
        super().__init__(
            org=org,
            message=(
                f"The Docverse organization {org} does not exist or "
                f"templatebot's token cannot access it: {error}"
            ),
        )


class DocverseAdminRoleMissingError(DocverseOrganizationError):
    """Raised in preflight when templatebot lacks the ``admin`` role in the
    Docverse organization a template's annotation names.

    Docverse requires the ``admin`` role to create a project.

    Parameters
    ----------
    org
        The slug of the Docverse organization.
    role
        Templatebot's role in the organization, or `None` if it has none.
    """

    def __init__(self, *, org: str, role: OrgRole | None) -> None:
        self.role = role
        held = f"the {role.value} role" if role else "no role"
        super().__init__(
            org=org,
            message=(
                f"Templatebot needs the {OrgRole.admin.value} role in the "
                f"Docverse organization {org} to create projects, but has "
                f"{held} there."
            ),
        )


class DocverseSlugTakenError(Exception):
    """Raised in preflight when the slug of a new project already names a
    project in its Docverse organization.

    A soft-deleted project's slug counts as taken, because Docverse never
    reuses it. This is found in preflight, so nothing has been created when
    it is raised.

    Parameters
    ----------
    org
        The slug of the Docverse organization.
    slug
        The slug that is taken, which is the new repository's name.
    deleted
        Whether the project that holds the slug is soft-deleted.
    """

    def __init__(self, *, org: str, slug: str, deleted: bool) -> None:
        self.org = org
        self.slug = slug
        self.deleted = deleted
        holder = "a soft-deleted project" if deleted else "a project"
        super().__init__(
            f"The slug {slug} is already taken by {holder} in the Docverse "
            f"organization {org}."
        )


class DocsProjectField(Enum):
    """A value of a new project that its documentation registration may be
    unable to use.

    This is not a `~enum.StrEnum`, whose ``title`` member would shadow
    `str.title`.
    """

    repository_name = "repository_name"
    """The repository's name, which is also the documentation project's
    slug.
    """

    title = "title"
    """The documentation project's title."""


@dataclass(frozen=True)
class DocsProjectProblem:
    """Why a docs platform can't use one value of a new project."""

    field: DocsProjectField
    """The value that can't be used."""

    reason: str
    """The rule the value breaks, in terms the user who chose it can act on.

    It never quotes the value itself, which may be too long to show.
    """

    detail: str
    """What the check found, for operators."""


class UnusableDocsProjectError(Exception):
    """Raised in preflight when the documentation registration can't use the
    new project's repository name or title.

    The rules are checked before the GitHub repository is created, so
    nothing has been created when this is raised.

    Parameters
    ----------
    project
        The documentation project, whose slug is the repository name.
    github_owner
        The GitHub organization the repository was to be created in.
    problems
        Every rule that the repository name or the title breaks.
    """

    def __init__(
        self,
        *,
        project: DocsProject,
        github_owner: str,
        problems: Sequence[DocsProjectProblem],
    ) -> None:
        self.project = project
        self.github_owner = github_owner
        self.problems = tuple(problems)
        details = "; ".join(problem.detail for problem in self.problems)
        super().__init__(
            f"The documentation of {github_owner}/{project.slug} can't be "
            f"registered with this repository name or title: {details}"
        )

    @property
    def fields(self) -> frozenset[DocsProjectField]:
        """The values that can't be used."""
        return frozenset(problem.field for problem in self.problems)


class GitHubProjectMismatchError(Exception):
    """Raised when the Gafaelfawr GitHub project provisioned for a new
    repository trusts a different repository.

    Gafaelfawr binds a GitHub project to the GitHub IDs of its repository
    and of the repository's owner, so a project still bound to an earlier
    repository of the same name (one that was deleted and created again)
    would never accept the new repository's GitHub OIDC tokens. The creation
    is abandoned rather than registering documentation that could never be
    uploaded. The GitHub repository and the Gafaelfawr project exist when
    this is raised.

    Parameters
    ----------
    repository
        The repository GitHub created.
    project
        The GitHub project Gafaelfawr provisioned for it.
    """

    def __init__(
        self, *, repository: CreatedRepository, project: GitHubProject
    ) -> None:
        self.repository = repository
        self.project = project
        super().__init__(
            f"Gafaelfawr GitHub project {project.id} ({project.username}) "
            f"for {repository.owner}/{repository.name} is bound to "
            f"repository ID {project.repository_id} and owner ID "
            f"{project.repository_owner_id}, but GitHub created the "
            f"repository with ID {repository.id} and owner ID "
            f"{repository.owner_id}."
        )


@dataclass(frozen=True)
class DocsProject:
    """The documentation project registered for a new repository."""

    slug: str
    """The project's slug, which is the name of its GitHub repository."""

    title: str
    """The project's title."""


@dataclass(frozen=True)
class CreatedRepository:
    """The GitHub repository created for a new project."""

    owner: str
    """The repository's owner (an organization)."""

    name: str
    """The repository's name."""

    html_url: str
    """The repository's URL on GitHub."""

    id: int
    """The repository's GitHub ID."""

    owner_id: int
    """The GitHub ID of the repository's owner."""


@dataclass(frozen=True)
class DocsSite:
    """Where a registered project's documentation is published."""

    published_url: str | None
    """The URL of the project's documentation, or `None` if the docs
    platform did not report one.
    """


class DocsRegistrar(ABC):
    """Register a new project's documentation with one docs platform.

    Project creation picks one implementation from the template's resolved
    documentation settings. Before anything is created, it calls `preflight`
    once and `preflight_project` for each repository name it tries. For a
    template whose repository names templatebot assigns itself, it also
    calls `list_taken_slugs` once, before it assigns the first name. It
    calls `register` once the GitHub repository exists.
    """

    platform: ClassVar[str]
    """The name of the docs platform, as in the template annotation."""

    @property
    def log_context(self) -> dict[str, str]:
        """Key/value pairs that identify the registration in log events."""
        return {"docs_platform": self.platform}

    @abstractmethod
    def repository_homepage(self, project: DocsProject) -> str | None:
        """Return the homepage to create the GitHub repository with.

        Parameters
        ----------
        project
            The documentation project to register.

        Returns
        -------
        str or None
            The URL of the documentation, if it is known before the project
            is registered, otherwise `None`.
        """

    @abstractmethod
    async def preflight(self) -> None:
        """Check that projects can be registered at all, before anything is
        created.

        These checks don't depend on the project, so a creation runs them
        once, however many repository names it tries.
        """

    @abstractmethod
    async def list_taken_slugs(self) -> frozenset[str]:
        """List the project slugs already taken on the docs platform.

        A creation that assigns repository names itself rules out every
        name whose slug is taken before it assigns the first one, so it
        doesn't spend an attempt on each. `preflight_project` still checks
        the slug of each name tried, for one taken since this listing.

        Returns
        -------
        frozenset of str
            The slugs that a new project can't have.
        """

    @abstractmethod
    async def preflight_project(
        self, project: DocsProject, *, github_owner: str
    ) -> None:
        """Check that this project can be registered, before its repository
        is created.

        These checks depend on the project's slug, which is its repository
        name, so a creation runs them again for each name it tries.

        Parameters
        ----------
        project
            The documentation project to register.
        github_owner
            The GitHub organization the project's repository is to be
            created in.

        Raises
        ------
        UnusableDocsProjectError
            Raised if the docs platform can't use the project's repository
            name or title.
        """

    @abstractmethod
    async def register(
        self,
        project: DocsProject,
        *,
        repository: CreatedRepository,
        user_id: str,
        progress: CreationProgress,
    ) -> DocsSite:
        """Register the project, once its GitHub repository exists.

        Parameters
        ----------
        project
            The documentation project to register.
        repository
            The project's GitHub repository.
        user_id
            The Slack ID of the user who requested the project.
        progress
            The progress of the project's creation. Each registration step
            runs as a step of it, sends the request that creates its
            resource within `CreationProgress.creating`, and records what it
            creates in it.

        Returns
        -------
        DocsSite
            Where the project's documentation is published.

        Raises
        ------
        ProjectCreationError
            Raised if a registration step fails, naming the step, what had
            been created before it and what it may have created.
        """


class LtdDocsRegistrar(DocsRegistrar):
    """Register a project's documentation with LSST the Docs (LTD Keeper).

    Parameters
    ----------
    ltd_client
        The LTD Keeper client.
    settings
        The template's LTD settings.
    logger
        The logger.
    """

    platform = "ltd"

    def __init__(
        self,
        *,
        ltd_client: LtdClient,
        settings: LtdDocsSettings,
        logger: BoundLogger,
    ) -> None:
        self._ltd_client = ltd_client
        self._settings = settings
        self._logger = logger.bind(**self.log_context)

    def repository_homepage(self, project: DocsProject) -> str:
        # LTD Keeper publishes every product on a lsst.io subdomain named for
        # its slug, so the URL is known before registration.
        return f"https://{project.slug}.lsst.io/"

    async def preflight(self) -> None:
        # LTD Keeper has nothing to check before the repository exists.
        return

    async def list_taken_slugs(self) -> frozenset[str]:
        # LTD Keeper rules out no slugs before the repository exists, so
        # there is nothing to ask it.
        return frozenset()

    async def preflight_project(
        self, project: DocsProject, *, github_owner: str
    ) -> None:
        # LTD Keeper has nothing to check before the repository exists.
        return

    async def register(
        self,
        project: DocsProject,
        *,
        repository: CreatedRepository,
        user_id: str,
        progress: CreationProgress,
    ) -> DocsSite:
        with progress.step(CreationStep.register_ltd_product):
            token = await self._ltd_client.get_token()
            with progress.creating(
                PossibleResources(ltd_product_slug=project.slug),
                proves_not_created=_ltd_product_not_created,
            ):
                ltd_info = await self._ltd_client.register_ltd_product(
                    token=token,
                    slug=project.slug,
                    title=project.title,
                    github_repo=repository.html_url,
                    main_mode=self._settings.main_mode,
                )
        progress.created = replace(
            progress.created, ltd_product_slug=project.slug
        )
        self._logger.info(
            "Registered project on LSST the Docs", ltd_info=ltd_info
        )
        return DocsSite(published_url=self.repository_homepage(project))


class DocverseDocsRegistrar(DocsRegistrar):
    """Register a project's documentation with Docverse.

    Before the Docverse project is created, the repository gets a Gafaelfawr
    GitHub project from the annotation's project template, so that its
    upload workflow can exchange its GitHub OIDC token for a Gafaelfawr
    token that Docverse accepts.

    Docverse assigns the published URL when it creates the project, so the
    GitHub repository is created without a homepage and project creation
    sets it to the URL `register` returns.

    Parameters
    ----------
    docverse_client
        The Docverse client.
    gafaelfawr_client
        The Gafaelfawr GitHub project client.
    settings
        The template's Docverse settings.
    template_name
        The name of the template, for errors.
    logger
        The logger.
    """

    platform = "docverse"

    def __init__(
        self,
        *,
        docverse_client: DocverseClient,
        gafaelfawr_client: GafaelfawrClient,
        settings: DocverseDocsSettings,
        template_name: str,
        logger: BoundLogger,
    ) -> None:
        self._docverse_client = docverse_client
        self._gafaelfawr_client = gafaelfawr_client
        self._settings = settings
        self._template_name = template_name
        self._logger = logger.bind(**self.log_context)

    @property
    def log_context(self) -> dict[str, str]:
        return super().log_context | {"docverse_org": self._settings.org}

    def repository_homepage(self, project: DocsProject) -> None:
        # Only Docverse knows the published URL, once the project exists.
        return None

    async def preflight(self) -> None:
        """Check that templatebot can create projects in the annotated
        Docverse organization.

        The checks run in order, and the first that fails stops the
        preflight: service discovery can locate the Docverse and Gafaelfawr
        APIs, the annotated organization exists and templatebot's token can
        reach it, and templatebot holds the ``admin`` role in it.

        Raises
        ------
        DocverseNotConfiguredError
            Raised if service discovery has no Docverse API or no Gafaelfawr
            ``v1`` API.
        DocverseOrganizationUnavailableError
            Raised if the organization does not exist or templatebot's token
            cannot reach it.
        DocverseAdminRoleMissingError
            Raised if templatebot lacks the ``admin`` role in the
            organization.
        templatebot.storage.docverseclient.DocverseApiError
            Raised if Docverse fails any other way, such as a server error
            that outlasts the retries.
        httpx2.TransportError
            Raised if Docverse could not be reached after the retries are
            exhausted.
        rubin.repertoire.RepertoireError
            Raised if service discovery could not be consulted.
        """
        try:
            await self._docverse_client.get_api_url()
            await self._gafaelfawr_client.get_api_url()
        except (DocverseNotDiscoveredError, GafaelfawrNotDiscoveredError) as e:
            raise DocverseNotConfiguredError(
                template_name=self._template_name, reason=str(e)
            ) from e
        await self._check_organization()
        await self._check_admin_role()

    async def list_taken_slugs(self) -> frozenset[str]:
        """List the slugs of every project in the annotated Docverse
        organization, live or soft-deleted.

        A soft-deleted project's slug counts as taken, because Docverse
        never reuses it.

        Raises
        ------
        templatebot.storage.docverseclient.DocverseApiError
            Raised if Docverse fails to list the projects, such as a server
            error that outlasts the retries.
        httpx2.TransportError
            Raised if Docverse could not be reached after the retries are
            exhausted.
        """
        projects = await self._docverse_client.list_projects(
            self._settings.org
        )
        return frozenset(project.slug for project in projects)

    async def preflight_project(
        self, project: DocsProject, *, github_owner: str
    ) -> None:
        """Check that the project can be created in the annotated Docverse
        organization.

        Docverse must accept the project's slug and title, the bot username
        Gafaelfawr derives for the repository's GitHub project must fit
        Gafaelfawr's limit, and the slug must be free. For an auto-numbered
        template, whose numbers with taken slugs were ruled out from
        `list_taken_slugs`, the slug check catches a slug taken since that
        listing.

        Raises
        ------
        UnusableDocsProjectError
            Raised if Docverse would reject the project's slug or title, for
            example a slug with capital letters or a title longer than
            Docverse allows, or if Gafaelfawr would refuse the bot username
            it derives for the repository as too long. Each problem is
            reported.
        DocverseSlugTakenError
            Raised if a project in the organization, live or soft-deleted,
            already has the project's slug.
        templatebot.storage.docverseclient.DocverseApiError
            Raised if Docverse fails any other way, such as a server error
            that outlasts the retries.
        httpx2.TransportError
            Raised if Docverse could not be reached after the retries are
            exhausted.
        """
        # Both services would only reject these values once the repository
        # exists, so they are checked here first.
        problems = [
            *self._check_docverse_accepts(project),
            *self._check_bot_username_fits(project, github_owner=github_owner),
        ]
        if problems:
            raise UnusableDocsProjectError(
                project=project, github_owner=github_owner, problems=problems
            )
        await self._check_slug_is_free(project)
        self._logger.info("docs_preflight_passed", docverse_slug=project.slug)

    def _check_docverse_accepts(
        self, project: DocsProject
    ) -> list[DocsProjectProblem]:
        """Check that Docverse accepts the project's slug and title.

        The request model validates them the way Docverse does.

        Returns
        -------
        list of DocsProjectProblem
            Docverse's rule for each value it would reject, if any.
        """
        try:
            ProjectCreate(slug=project.slug, title=project.title)
        except ValidationError as e:
            problems = []
            for error in e.errors():
                match error["loc"]:
                    case ("slug",):
                        problems.append(self._slug_problem(error["msg"]))
                    case ("title",):
                        problems.append(
                            self._title_problem(project, error["msg"])
                        )
                    case _:
                        # Only the slug and the title are set, so anything
                        # else is a bug rather than the user's to fix.
                        raise
            return problems
        return []

    def _slug_problem(self, message: str) -> DocsProjectProblem:
        """Describe Docverse's rule for a slug, which is the repository
        name.

        The whole rule is given, whichever part of it the name breaks, so
        that the user's next name doesn't break another part.
        """
        min_length, max_length = _docverse_length_limits("slug")
        return DocsProjectProblem(
            field=DocsProjectField.repository_name,
            # Docverse's pattern for a slug is ^[a-z0-9][a-z0-9-]*[a-z0-9]$.
            reason=(
                "Docverse uses the repository name as the project's slug, "
                f"which must be {min_length} to {max_length} characters "
                "long, use only lowercase letters, digits and hyphens, and "
                "start and end with a letter or digit."
            ),
            detail=f"Docverse rejects the slug: {message}",
        )

    def _title_problem(
        self, project: DocsProject, message: str
    ) -> DocsProjectProblem:
        """Describe Docverse's rule for a title."""
        min_length, max_length = _docverse_length_limits("title")
        return DocsProjectProblem(
            field=DocsProjectField.title,
            reason=(
                f"Docverse needs a title of {min_length} to {max_length} "
                f"characters, and this one has {len(project.title)}."
            ),
            detail=f"Docverse rejects the title: {message}",
        )

    def _check_bot_username_fits(
        self, project: DocsProject, *, github_owner: str
    ) -> list[DocsProjectProblem]:
        """Check that the bot username Gafaelfawr derives for the
        repository's GitHub project fits Gafaelfawr's limit.

        Gafaelfawr refuses a longer username when the project is
        provisioned, which is once the repository exists.

        Returns
        -------
        list of DocsProjectProblem
            Gafaelfawr's rule, if the username is too long.
        """
        username = derive_github_bot_username(f"{github_owner}/{project.slug}")
        if len(username) <= GITHUB_BOT_USERNAME_MAX_LENGTH:
            return []
        # The owner's part of the username, then a hyphen, leaves this much
        # room for the repository name.
        room = (
            GITHUB_BOT_USERNAME_MAX_LENGTH
            - len(derive_github_bot_username(github_owner))
            - 1
        )
        return [
            DocsProjectProblem(
                field=DocsProjectField.repository_name,
                reason=(
                    "Gafaelfawr, which lets the repository's GitHub Actions "
                    "upload its documentation, names a bot user after the "
                    "repository and its organization, and that name can "
                    f"have at most {GITHUB_BOT_USERNAME_MAX_LENGTH} "
                    f"characters. In the `{github_owner}` organization, that "
                    "leaves room for a repository name of at most "
                    f"{room} characters."
                ),
                detail=(
                    f"Gafaelfawr's bot username {username} would have "
                    f"{len(username)} characters, more than the "
                    f"{GITHUB_BOT_USERNAME_MAX_LENGTH} Gafaelfawr allows"
                ),
            )
        ]

    async def _check_organization(self) -> None:
        """Check that the annotated organization exists and templatebot's
        token can reach it.

        Raises
        ------
        DocverseOrganizationUnavailableError
            Raised if Docverse answers that the organization does not exist
            (404), or refuses templatebot's token (401) or templatebot's
            access to the organization (403).
        templatebot.storage.docverseclient.DocverseApiError
            Raised if Docverse fails any other way.
        """
        org = self._settings.org
        try:
            await self._docverse_client.get_organization(org)
        except DocverseApiError as e:
            if e.status_code in _ORGANIZATION_UNAVAILABLE_STATUSES:
                raise DocverseOrganizationUnavailableError(
                    org=org, error=e
                ) from e
            raise

    async def _check_admin_role(self) -> None:
        """Check that templatebot holds the ``admin`` role in the annotated
        organization, which Docverse requires to create a project.

        Raises
        ------
        DocverseAdminRoleMissingError
            Raised if templatebot has a lesser role in the organization, or
            none.
        templatebot.storage.docverseclient.DocverseApiError
            Raised if Docverse fails to list templatebot's organizations.
        """
        org = self._settings.org
        role = await self._docverse_client.get_org_role(org)
        if role != OrgRole.admin:
            raise DocverseAdminRoleMissingError(org=org, role=role)

    async def _check_slug_is_free(self, project: DocsProject) -> None:
        """Check that no project in the annotated organization, not even a
        soft-deleted one, already has the project's slug.

        Raises
        ------
        DocverseSlugTakenError
            Raised if a project, live or soft-deleted, has the slug.
        templatebot.storage.docverseclient.DocverseApiError
            Raised if Docverse fails to answer with the project or a 404.
        """
        org = self._settings.org
        existing = await self._docverse_client.get_project(
            org=org, slug=project.slug
        )
        if existing is not None:
            raise DocverseSlugTakenError(
                org=org,
                slug=project.slug,
                deleted=existing.date_deleted is not None,
            )

    async def register(
        self,
        project: DocsProject,
        *,
        repository: CreatedRepository,
        user_id: str,
        progress: CreationProgress,
    ) -> DocsSite:
        """Provision the repository's Gafaelfawr GitHub project, then create
        the Docverse project, bound to the repository.

        Raises
        ------
        ProjectCreationError
            Raised if a step fails, with the step's error as its cause:

            - `~CreationStep.provision_gafaelfawr_project` if Gafaelfawr
              rejects the GitHub project
              (`~templatebot.storage.gafaelfawrclient.GafaelfawrApiError`),
              or the request fails without showing whether Gafaelfawr
              provisioned it, in which case the GitHub project may exist.
              Nothing has been sent to Docverse.
            - `~CreationStep.check_github_project` if the Gafaelfawr GitHub
              project trusts a different repository
              (`GitHubProjectMismatchError`). Nothing has been sent to
              Docverse.
            - `~CreationStep.create_docverse_project` if Docverse rejects
              the project, for example because its slug already exists in
              the organization
              (`~templatebot.storage.docverseclient.DocverseApiError`), or
              the request fails without showing whether Docverse created
              it, in which case the Docverse project may exist.
        """
        github_repo = f"{repository.owner}/{repository.name}"
        with (
            progress.step(CreationStep.provision_gafaelfawr_project),
            progress.creating(
                PossibleResources(
                    gafaelfawr_username=derive_github_bot_username(github_repo)
                ),
                proves_not_created=_github_project_not_created,
            ),
        ):
            github_project = await self._provision_github_project(
                project, repository=repository, user_id=user_id
            )
        progress.created = replace(
            progress.created,
            gafaelfawr_project_id=github_project.id,
            gafaelfawr_username=github_project.username,
        )
        with progress.step(CreationStep.check_github_project):
            self._check_github_project(github_project, repository=repository)
        with progress.step(CreationStep.create_docverse_project):
            request = self._docverse_project_request(
                project, repository=repository
            )
            with progress.creating(
                PossibleResources(
                    docverse_org=self._settings.org, docverse_slug=request.slug
                ),
                proves_not_created=_docverse_project_not_created,
            ):
                created = await self._docverse_client.create_project(
                    org=self._settings.org, project=request
                )
        published_url = (
            created.default_edition.published_url
            if created.default_edition is not None
            else None
        )
        progress.created = replace(
            progress.created,
            docverse_org=self._settings.org,
            docverse_slug=created.slug,
            docverse_published_url=published_url,
        )
        self._logger.info(
            "docverse_project_created",
            github_repo=github_repo,
            docverse_slug=created.slug,
            docverse_project_id=created.id,
            published_url=published_url,
        )
        return DocsSite(published_url=published_url)

    def _docverse_project_request(
        self, project: DocsProject, *, repository: CreatedRepository
    ) -> ProjectCreate:
        """Build the request that creates the Docverse project, bound to the
        repository.
        """
        request = ProjectCreate(
            slug=project.slug,
            title=project.title,
            github=ProjectGitHubBindingCreate(
                owner=repository.owner, repo=repository.name
            ),
        )
        if self._settings.tracking_mode is not None:
            # Assigned only when annotated, so that otherwise the request
            # leaves it out and the organization's default edition
            # configuration applies.
            request.default_edition = DefaultEditionConfig(
                tracking_mode=self._settings.tracking_mode
            )
        return request

    async def _provision_github_project(
        self,
        project: DocsProject,
        *,
        repository: CreatedRepository,
        user_id: str,
    ) -> GitHubProject:
        """Provision the repository's Gafaelfawr GitHub project.

        Raises
        ------
        templatebot.storage.gafaelfawrclient.GafaelfawrApiError
            Raised if Gafaelfawr rejects the GitHub project.
        """
        github_repo = f"{repository.owner}/{repository.name}"
        requested_by = f"slack:{user_id}"
        provisioned = await self._gafaelfawr_client.provision_github_project(
            template=self._settings.github_project_template,
            repository=github_repo,
            description=project.title,
            requested_by=requested_by,
        )
        github_project = provisioned.project
        self._logger.info(
            "gafaelfawr_github_project_provisioned",
            github_repo=github_repo,
            gafaelfawr_template=self._settings.github_project_template,
            gafaelfawr_project_id=github_project.id,
            gafaelfawr_username=github_project.username,
            gafaelfawr_project_created=provisioned.created,
            requested_by=requested_by,
        )
        return github_project

    def _check_github_project(
        self, github_project: GitHubProject, *, repository: CreatedRepository
    ) -> None:
        """Check that the Gafaelfawr GitHub project trusts the repository
        GitHub created.

        Raises
        ------
        GitHubProjectMismatchError
            Raised if the GitHub project is bound to a different repository
            or owner ID than the repository GitHub created.
        """
        if (
            github_project.repository_id != repository.id
            or github_project.repository_owner_id != repository.owner_id
        ):
            raise GitHubProjectMismatchError(
                repository=repository, project=github_project
            )
