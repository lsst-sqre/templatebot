"""Registration of a new project's documentation with a docs platform."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import ClassVar

from docverse.models import (
    DefaultEditionConfig,
    ProjectCreate,
    ProjectGitHubBindingCreate,
)
from structlog.stdlib import BoundLogger

from templatebot.storage.docverseclient import (
    DocverseClient,
    DocverseNotDiscoveredError,
)
from templatebot.storage.gafaelfawrclient import (
    GafaelfawrClient,
    GafaelfawrNotDiscoveredError,
    GitHubProject,
)
from templatebot.storage.ltdclient import LtdClient
from templatebot.templateannotation import (
    DocverseDocsSettings,
    LtdDocsSettings,
)

__all__ = [
    "CreatedRepository",
    "DocsProject",
    "DocsRegistrar",
    "DocsSite",
    "DocverseDocsRegistrar",
    "DocverseNotConfiguredError",
    "GitHubProjectMismatchError",
    "LtdDocsRegistrar",
]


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
    documentation settings. It calls `preflight` before anything is created
    and `register` once the GitHub repository exists.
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
    async def preflight(self, project: DocsProject) -> None:
        """Check that the project can be registered, before anything is
        created.

        Parameters
        ----------
        project
            The documentation project to register.
        """

    @abstractmethod
    async def register(
        self,
        project: DocsProject,
        *,
        repository: CreatedRepository,
        user_id: str,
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

        Returns
        -------
        DocsSite
            Where the project's documentation is published.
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

    async def preflight(self, project: DocsProject) -> None:
        # LTD Keeper has nothing to check before the repository exists.
        return

    async def register(
        self,
        project: DocsProject,
        *,
        repository: CreatedRepository,
        user_id: str,
    ) -> DocsSite:
        ltd_info = await self._ltd_client.register_ltd_product(
            slug=project.slug,
            title=project.title,
            github_repo=repository.html_url,
            main_mode=self._settings.main_mode,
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

    async def preflight(self, project: DocsProject) -> None:
        """Check that the project is valid for Docverse and that service
        discovery can locate the Docverse and Gafaelfawr APIs.

        Raises
        ------
        pydantic.ValidationError
            Raised if Docverse would reject the project's slug or title, for
            example a title longer than Docverse allows.
        DocverseNotConfiguredError
            Raised if service discovery has no Docverse API or no Gafaelfawr
            ``v1`` API.
        rubin.repertoire.RepertoireError
            Raised if service discovery could not be consulted.
        """
        # The request model validates the slug and title the way Docverse
        # does. Building it in register would only find an invalid project
        # once its repository exists.
        ProjectCreate(slug=project.slug, title=project.title)
        try:
            await self._docverse_client.get_api_url()
            await self._gafaelfawr_client.get_api_url()
        except (DocverseNotDiscoveredError, GafaelfawrNotDiscoveredError) as e:
            raise DocverseNotConfiguredError(
                template_name=self._template_name, reason=str(e)
            ) from e

    async def register(
        self,
        project: DocsProject,
        *,
        repository: CreatedRepository,
        user_id: str,
    ) -> DocsSite:
        """Provision the repository's Gafaelfawr GitHub project, then create
        the Docverse project, bound to the repository.

        Raises
        ------
        templatebot.storage.gafaelfawrclient.GafaelfawrApiError
            Raised if Gafaelfawr rejects the GitHub project. Nothing has been
            sent to Docverse.
        GitHubProjectMismatchError
            Raised if the Gafaelfawr GitHub project trusts a different
            repository. Nothing has been sent to Docverse.
        templatebot.storage.docverseclient.DocverseApiError
            Raised if Docverse rejects the project, for example because its
            slug already exists in the organization.
        """
        await self._provision_github_project(
            project, repository=repository, user_id=user_id
        )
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
        created = await self._docverse_client.create_project(
            org=self._settings.org, project=request
        )
        published_url = (
            created.default_edition.published_url
            if created.default_edition is not None
            else None
        )
        self._logger.info(
            "docverse_project_created",
            github_repo=f"{repository.owner}/{repository.name}",
            docverse_slug=created.slug,
            docverse_project_id=created.id,
            published_url=published_url,
        )
        return DocsSite(published_url=published_url)

    async def _provision_github_project(
        self,
        project: DocsProject,
        *,
        repository: CreatedRepository,
        user_id: str,
    ) -> GitHubProject:
        """Provision the repository's Gafaelfawr GitHub project and check
        that it trusts the repository GitHub created.

        Raises
        ------
        templatebot.storage.gafaelfawrclient.GafaelfawrApiError
            Raised if Gafaelfawr rejects the GitHub project.
        GitHubProjectMismatchError
            Raised if the GitHub project is bound to a different repository
            or owner ID than the repository GitHub created.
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
        if (
            github_project.repository_id != repository.id
            or github_project.repository_owner_id != repository.owner_id
        ):
            raise GitHubProjectMismatchError(
                repository=repository, project=github_project
            )
        return github_project
