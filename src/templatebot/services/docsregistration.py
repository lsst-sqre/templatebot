"""Registration of a new project's documentation with a docs platform."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import ClassVar

from structlog.stdlib import BoundLogger

from templatebot.storage.ltdclient import LtdClient
from templatebot.templateannotation import LtdDocsSettings

__all__ = [
    "DocsProject",
    "DocsRegistrar",
    "DocsSite",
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
    """

    def __init__(self, *, template_name: str) -> None:
        self.template_name = template_name
        super().__init__(
            f"The {template_name} template registers its documentation with "
            "Docverse, but Docverse registration is not configured in this "
            "templatebot environment."
        )


@dataclass(frozen=True)
class DocsProject:
    """The documentation project registered for a new repository."""

    slug: str
    """The project's slug, which is the name of its GitHub repository."""

    title: str
    """The project's title."""


@dataclass(frozen=True)
class DocsSite:
    """Where a registered project's documentation is published."""

    published_url: str
    """The URL of the project's documentation."""


class DocsRegistrar(ABC):
    """Register a new project's documentation with one docs platform.

    Project creation picks one implementation from the template's resolved
    documentation settings. It calls `preflight` before anything is created
    and `register` once the GitHub repository exists.
    """

    platform: ClassVar[str]
    """The name of the docs platform, as in the template annotation."""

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
        self, project: DocsProject, *, github_repo_url: str
    ) -> DocsSite:
        """Register the project, once its GitHub repository exists.

        Parameters
        ----------
        project
            The documentation project to register.
        github_repo_url
            The URL of the project's GitHub repository.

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
        self._logger = logger

    def repository_homepage(self, project: DocsProject) -> str:
        # LTD Keeper publishes every product on a lsst.io subdomain named for
        # its slug, so the URL is known before registration.
        return f"https://{project.slug}.lsst.io/"

    async def preflight(self, project: DocsProject) -> None:
        # LTD Keeper has nothing to check before the repository exists.
        return

    async def register(
        self, project: DocsProject, *, github_repo_url: str
    ) -> DocsSite:
        ltd_info = await self._ltd_client.register_ltd_product(
            slug=project.slug,
            title=project.title,
            github_repo=github_repo_url,
            main_mode=self._settings.main_mode,
        )
        self._logger.info(
            "Registered project on LSST the Docs", ltd_info=ltd_info
        )
        return DocsSite(published_url=self.repository_homepage(project))
