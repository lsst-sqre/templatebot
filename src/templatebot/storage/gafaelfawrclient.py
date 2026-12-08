"""Gafaelfawr GitHub project API client."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from httpx2 import AsyncClient, HTTPStatusError, Response, codes
from pydantic import BaseModel, ConfigDict, SecretStr, field_validator
from rubin.repertoire import DiscoveryClient
from structlog.stdlib import BoundLogger

from .retry import retry_async
from .safirerror import parse_safir_error

__all__ = [
    "GITHUB_BOT_USERNAME_MAX_LENGTH",
    "GafaelfawrApiError",
    "GafaelfawrClient",
    "GafaelfawrNotDiscoveredError",
    "GitHubProject",
    "GitHubProjectGroup",
    "ProvisionedGitHubProject",
    "derive_github_bot_username",
]

GITHUB_BOT_USERNAME_MAX_LENGTH = 64
"""The longest bot username Gafaelfawr derives for a GitHub project.

Gafaelfawr refuses to provision a project whose derived username is longer,
with a 422 ``invalid_username`` error.
"""


def derive_github_bot_username(repository: str) -> str:
    """Derive the bot username Gafaelfawr gives a provisioned GitHub
    project.

    This mirrors ``GitHubProjectService._resolve_username`` in Gafaelfawr,
    which always derives the username of a project provisioned from a
    template: ``bot-gh-`` followed by the repository, lowercased, with each
    run of characters other than letters and digits replaced by a hyphen
    and no hyphen at either end. The result always matches Gafaelfawr's
    pattern for GitHub bot usernames, so only its length can make
    Gafaelfawr refuse it (see `GITHUB_BOT_USERNAME_MAX_LENGTH`).

    Parameters
    ----------
    repository
        The GitHub repository, as ``owner/name``.

    Returns
    -------
    str
        The bot username, such as ``bot-gh-lsst-sqre-sqr-062``.
    """
    derived = re.sub("[^a-z0-9]+", "-", repository.lower())
    return "bot-gh-" + derived.strip("-")


class GafaelfawrNotDiscoveredError(Exception):
    """Raised when service discovery has no Gafaelfawr API in this
    environment.
    """

    def __init__(self) -> None:
        super().__init__(
            "Repertoire service discovery has no v1 API of the internal "
            "gafaelfawr service in this environment."
        )


class GafaelfawrApiError(Exception):
    """Raised when the Gafaelfawr API rejects a request.

    Gafaelfawr reports errors in the Safir format,
    ``{"detail": [{"msg": "...", "type": "..."}]}``. The error type
    distinguishes, for example, ``template_disabled`` from
    ``github_project_overlap`` (both 409).

    Parameters
    ----------
    method
        The HTTP method of the request.
    url
        The URL of the request.
    status_code
        The HTTP status of the response.
    error_type
        The Gafaelfawr error type, or `None` if the response did not carry
        one (for example, an error page from the ingress, or a 404 for a
        missing project template).
    detail
        Gafaelfawr's description of the error, or the start of the response
        body if it had none.
    """

    def __init__(
        self,
        *,
        method: str,
        url: str,
        status_code: int,
        error_type: str | None,
        detail: str,
    ) -> None:
        self.method = method
        self.url = url
        self.status_code = status_code
        self.error_type = error_type
        self.detail = detail
        kind = f" ({error_type})" if error_type else ""
        super().__init__(
            f"Gafaelfawr {method} {url} failed with status {status_code}"
            f"{kind}: {detail}"
        )

    @classmethod
    def from_response(cls, response: Response) -> GafaelfawrApiError:
        """Build the error for a Gafaelfawr error response.

        Parameters
        ----------
        response
            The error response.

        Returns
        -------
        GafaelfawrApiError
            The error, carrying the first error type in the response and
            every error message.
        """
        error = parse_safir_error(response)
        return cls(
            method=response.request.method,
            url=str(response.request.url),
            status_code=response.status_code,
            error_type=error.error_type,
            detail=error.detail,
        )


class _GafaelfawrModel(BaseModel):
    """Base for Gafaelfawr's responses: templatebot reads only the fields it
    uses and ignores the rest, so new fields in Gafaelfawr don't break it.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)


class GitHubProjectGroup(_GafaelfawrModel):
    """A group the tokens of a GitHub project's bot user are a member of."""

    name: str
    """The name of the group."""

    id: int | None = None
    """The numeric GID of the group."""


class GitHubProject(_GafaelfawrModel):
    """A GitHub project registered in Gafaelfawr.

    A GitHub project lets a repository's GitHub Actions workflow exchange
    its GitHub OIDC token for a Gafaelfawr token of the project's bot user.
    """

    id: int
    """The project's ID in Gafaelfawr."""

    template: str | None = None
    """The project template the project was provisioned from, or `None` if
    it was created directly.
    """

    username: str
    """The project's bot user, ``bot-gh-<owner>-<repo>``."""

    repository: str
    """The project's GitHub repository, as ``owner/name``."""

    repository_id: int
    """The GitHub ID of the repository that the project trusts."""

    repository_owner_id: int
    """The GitHub ID of the owner of the repository that the project
    trusts.
    """

    scopes: list[str]
    """The scopes of the bot user's tokens."""

    groups: list[GitHubProjectGroup] = []
    """The groups the bot user's tokens are a member of."""

    @field_validator("groups", mode="before")
    @classmethod
    def _null_groups_are_empty(cls, value: Any) -> Any:
        # Gafaelfawr reports a project without groups as null.
        return [] if value is None else value


@dataclass(frozen=True)
class ProvisionedGitHubProject:
    """The GitHub project Gafaelfawr provisioned from a template."""

    project: GitHubProject
    """The provisioned project."""

    created: bool
    """Whether Gafaelfawr created the project (201), rather than returning a
    project for the same repository that was already provisioned from the
    same template (200).
    """


class GafaelfawrClient:
    """A client for Gafaelfawr's GitHub project API.

    Parameters
    ----------
    http_client
        The shared HTTP client.
    discovery_client
        The Repertoire service discovery client, which locates the
        Gafaelfawr API in this environment.
    token
        The Gafaelfawr token sent as a bearer token with every request.
    logger
        The logger.
    """

    def __init__(
        self,
        *,
        http_client: AsyncClient,
        discovery_client: DiscoveryClient,
        token: SecretStr,
        logger: BoundLogger,
    ) -> None:
        self._http_client = http_client
        self._discovery_client = discovery_client
        self._token = token
        self._logger = logger

    async def get_api_url(self) -> str:
        """Discover the base URL of version ``v1`` of the Gafaelfawr API.

        Returns
        -------
        str
            The base URL of the Gafaelfawr API, such as
            ``https://roundtable.lsst.cloud/auth/api/v1``, without a trailing
            slash.

        Raises
        ------
        GafaelfawrNotDiscoveredError
            Raised if service discovery has no Gafaelfawr ``v1`` API.
        rubin.repertoire.RepertoireError
            Raised if service discovery could not be consulted.
        """
        url = await self._discovery_client.url_for_internal(
            "gafaelfawr", version="v1"
        )
        if url is None:
            raise GafaelfawrNotDiscoveredError
        return url.rstrip("/")

    async def provision_github_project(
        self,
        *,
        template: str,
        repository: str,
        description: str | None,
        requested_by: str,
    ) -> ProvisionedGitHubProject:
        """Provision a GitHub project from a project template.

        Parameters
        ----------
        template
            The name of the Gafaelfawr GitHub project template.
        repository
            The GitHub repository, as ``owner/name``.
        description
            Free text about the project for Gafaelfawr administrators.
        requested_by
            Who the project is provisioned on behalf of, as
            ``<source>:<identifier>``, such as ``slack:U024BE7LH``.

        Returns
        -------
        ProvisionedGitHubProject
            The project, and whether Gafaelfawr created it or it already
            existed.

        Raises
        ------
        GafaelfawrApiError
            Raised if Gafaelfawr rejects the request, or if it still fails
            with a server error after the retries are exhausted.
        GafaelfawrNotDiscoveredError
            Raised if service discovery has no Gafaelfawr ``v1`` API.
        httpx2.TransportError
            Raised if Gafaelfawr could not be reached after the retries are
            exhausted.
        rubin.repertoire.RepertoireError
            Raised if service discovery could not be consulted.

        Notes
        -----
        Gafaelfawr makes provisioning idempotent: provisioning the same
        repository from the same template again returns the existing project
        with status 200. So this request opts into
        `~templatebot.storage.retry.retry_async`, which retries server
        errors (including the 502 ``github_unavailable`` Gafaelfawr returns
        when it cannot reach GitHub) and transport errors.
        """
        url = (
            f"{await self.get_api_url()}/github/project-templates/"
            f"{quote(template, safe='')}/projects"
        )
        body = {
            "repository": repository,
            "description": description,
            "requested_by": requested_by,
        }

        async def send() -> Response:
            r = await self._http_client.post(
                url, json=body, headers=self._auth_headers
            )
            r.raise_for_status()
            return r

        try:
            r = await retry_async(
                send,
                logger=self._logger.bind(
                    gafaelfawr_method="POST", gafaelfawr_url=url
                ),
            )
        except HTTPStatusError as e:
            raise GafaelfawrApiError.from_response(e.response) from e
        return ProvisionedGitHubProject(
            project=GitHubProject.model_validate(r.json()),
            created=r.status_code == codes.CREATED,
        )

    @property
    def _auth_headers(self) -> dict[str, str]:
        """The headers that authenticate a request to Gafaelfawr."""
        return {"Authorization": f"Bearer {self._token.get_secret_value()}"}
