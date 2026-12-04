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
        self, project: DocsProject, *, repository: CreatedRepository
    ) -> DocsSite:
        """Register the project, once its GitHub repository exists.

        Parameters
        ----------
        project
            The documentation project to register.
        repository
            The project's GitHub repository.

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
        self, project: DocsProject, *, repository: CreatedRepository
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

    Docverse assigns the published URL when it creates the project, so the
    GitHub repository is created without a homepage and project creation
    sets it to the URL `register` returns.

    Parameters
    ----------
    docverse_client
        The Docverse client.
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
        settings: DocverseDocsSettings,
        template_name: str,
        logger: BoundLogger,
    ) -> None:
        self._docverse_client = docverse_client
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
        discovery can locate the Docverse API.

        Raises
        ------
        pydantic.ValidationError
            Raised if Docverse would reject the project's slug or title, for
            example a title longer than Docverse allows.
        DocverseNotConfiguredError
            Raised if service discovery has no Docverse API.
        rubin.repertoire.RepertoireError
            Raised if service discovery could not be consulted.
        """
        # The request model validates the slug and title the way Docverse
        # does. Building it in register would only find an invalid project
        # once its repository exists.
        ProjectCreate(slug=project.slug, title=project.title)
        try:
            await self._docverse_client.get_api_url()
        except DocverseNotDiscoveredError as e:
            raise DocverseNotConfiguredError(
                template_name=self._template_name, reason=str(e)
            ) from e

    async def register(
        self, project: DocsProject, *, repository: CreatedRepository
    ) -> DocsSite:
        """Create the Docverse project, bound to its GitHub repository.

        Raises
        ------
        templatebot.storage.docverseclient.DocverseApiError
            Raised if Docverse rejects the project, for example because its
            slug already exists in the organization.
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
