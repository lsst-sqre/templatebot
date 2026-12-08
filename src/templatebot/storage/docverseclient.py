"""Docverse API client."""

from __future__ import annotations

from docverse.models import (
    Organization,
    OrganizationSummary,
    OrgRole,
    Project,
    ProjectCreate,
)
from httpx2 import AsyncClient, HTTPStatusError, Response, codes
from pydantic import SecretStr, TypeAdapter
from rubin.repertoire import DiscoveryClient
from structlog.stdlib import BoundLogger

from .retry import retry_async
from .safirerror import parse_safir_error

__all__ = ["DocverseApiError", "DocverseClient", "DocverseNotDiscoveredError"]

_ORGANIZATION_LISTING = TypeAdapter(list[OrganizationSummary])
"""Validator for Docverse's listing of the caller's organizations."""

_PROJECT_LISTING = TypeAdapter(list[Project])
"""Validator for one page of Docverse's listing of an organization's
projects.
"""


class DocverseNotDiscoveredError(Exception):
    """Raised when service discovery has no Docverse API in this
    environment.
    """

    def __init__(self) -> None:
        super().__init__(
            "Repertoire service discovery has no internal docverse service "
            "in this environment."
        )


class DocverseApiError(Exception):
    """Raised when the Docverse API rejects a request.

    Docverse reports errors in the Safir format,
    ``{"detail": [{"msg": "...", "type": "..."}]}``. The error type
    distinguishes, for example, ``permission_denied`` (403) from
    ``conflict`` (409, the project slug already exists).

    Parameters
    ----------
    method
        The HTTP method of the request.
    url
        The URL of the request.
    status_code
        The HTTP status of the response.
    error_type
        The Docverse error type, or `None` if the response did not carry
        one (for example, an error page from the ingress).
    detail
        Docverse's description of the error, or the start of the response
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
            f"Docverse {method} {url} failed with status {status_code}"
            f"{kind}: {detail}"
        )

    @classmethod
    def from_response(cls, response: Response) -> DocverseApiError:
        """Build the error for a Docverse error response.

        Parameters
        ----------
        response
            The error response.

        Returns
        -------
        DocverseApiError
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


class DocverseClient:
    """A client for the Docverse API.

    Only the request and response models come from the ``docverse``
    package: its own client has no project-creation methods.

    Parameters
    ----------
    http_client
        The shared HTTP client.
    discovery_client
        The Repertoire service discovery client, which locates the Docverse
        API in this environment.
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
        """Discover the base URL of the Docverse API.

        Returns
        -------
        str
            The base URL of the Docverse API, without a trailing slash.

        Raises
        ------
        DocverseNotDiscoveredError
            Raised if service discovery has no Docverse API.
        rubin.repertoire.RepertoireError
            Raised if service discovery could not be consulted.
        """
        url = await self._discovery_client.url_for_internal("docverse")
        if url is None:
            raise DocverseNotDiscoveredError
        return url.rstrip("/")

    async def get_organization(self, org: str) -> Organization:
        """Get an organization.

        Parameters
        ----------
        org
            The slug of the organization.

        Returns
        -------
        docverse.models.Organization
            The organization.

        Raises
        ------
        DocverseApiError
            Raised if Docverse rejects the request, including a 404 when the
            organization does not exist and a 403 when templatebot has no
            role in it, or if it still fails with a server error after the
            retries are exhausted.
        DocverseNotDiscoveredError
            Raised if service discovery has no Docverse API.
        httpx2.TransportError
            Raised if Docverse could not be reached after the retries are
            exhausted.
        rubin.repertoire.RepertoireError
            Raised if service discovery could not be consulted.
        """
        url = f"{await self.get_api_url()}/orgs/{org}"
        response = await self._get(url)
        return Organization.model_validate(response.json())

    async def get_org_role(self, org: str) -> OrgRole | None:
        """Get templatebot's effective role in an organization.

        Docverse lists the organizations the caller has an effective role in,
        through a direct or a group membership, each with that role. A
        Docverse superadmin is listed with the ``admin`` role in every
        organization.

        Parameters
        ----------
        org
            The slug of the organization.

        Returns
        -------
        docverse.models.OrgRole or None
            Templatebot's role in the organization, or `None` if it has no
            role there (or the organization does not exist).

        Raises
        ------
        DocverseApiError
            Raised if Docverse rejects the request, or if it still fails
            with a server error after the retries are exhausted.
        DocverseNotDiscoveredError
            Raised if service discovery has no Docverse API.
        httpx2.TransportError
            Raised if Docverse could not be reached after the retries are
            exhausted.
        rubin.repertoire.RepertoireError
            Raised if service discovery could not be consulted.
        """
        url = f"{await self.get_api_url()}/orgs"
        response = await self._get(url)
        summaries = _ORGANIZATION_LISTING.validate_python(response.json())
        for summary in summaries:
            if summary.slug == org:
                return summary.role
        return None

    async def get_project(self, *, org: str, slug: str) -> Project | None:
        """Get a project, including a soft-deleted one.

        Docverse never reuses the slug of a soft-deleted project, so the
        request asks for soft-deleted projects too: a project that is
        returned, deleted or not, means its slug is taken.

        Parameters
        ----------
        org
            The slug of the organization.
        slug
            The slug of the project.

        Returns
        -------
        docverse.models.Project or None
            The project, whose ``date_deleted`` is set if it is soft-deleted,
            or `None` if the organization has no project with this slug.

        Raises
        ------
        DocverseApiError
            Raised if Docverse rejects the request with anything but a 404,
            or if it still fails with a server error after the retries are
            exhausted.
        DocverseNotDiscoveredError
            Raised if service discovery has no Docverse API.
        httpx2.TransportError
            Raised if Docverse could not be reached after the retries are
            exhausted.
        rubin.repertoire.RepertoireError
            Raised if service discovery could not be consulted.
        """
        url = f"{await self.get_api_url()}/orgs/{org}/projects/{slug}"
        try:
            response = await self._get(url, params={"include_deleted": "true"})
        except DocverseApiError as e:
            if e.status_code == codes.NOT_FOUND:
                return None
            raise
        return Project.model_validate(response.json())

    async def list_projects(self, org: str) -> list[Project]:
        """List every project in an organization, including soft-deleted
        ones.

        Docverse never reuses the slug of a soft-deleted project, so the
        listing asks for soft-deleted projects too: every slug it returns is
        taken. The listing is paginated with a cursor, and each page's
        ``Link`` header names the next page until the last, so the pages
        are read in turn until the listing is exhausted. Each page is a GET
        request of its own, retried on transient failures.

        Parameters
        ----------
        org
            The slug of the organization.

        Returns
        -------
        list of docverse.models.Project
            Every project in the organization, in the order Docverse lists
            them. A soft-deleted project's ``date_deleted`` is set.

        Raises
        ------
        DocverseApiError
            Raised if Docverse rejects the request for any page, or if one
            still fails with a server error after the retries are exhausted.
        DocverseNotDiscoveredError
            Raised if service discovery has no Docverse API.
        httpx2.TransportError
            Raised if Docverse could not be reached after the retries are
            exhausted.
        rubin.repertoire.RepertoireError
            Raised if service discovery could not be consulted.
        """
        url = f"{await self.get_api_url()}/orgs/{org}/projects"
        response = await self._get(url, params={"include_deleted": "true"})
        projects = _PROJECT_LISTING.validate_python(response.json())
        # The next page's URL carries the cursor and the original query.
        while (next_url := _next_page_url(response)) is not None:
            response = await self._get(next_url)
            projects.extend(_PROJECT_LISTING.validate_python(response.json()))
        return projects

    async def create_project(
        self, *, org: str, project: ProjectCreate
    ) -> Project:
        """Create a project in an organization.

        Parameters
        ----------
        org
            The slug of the organization.
        project
            The project to create. Only the fields set on it are sent, so
            Docverse applies its own defaults to the rest.

        Returns
        -------
        docverse.models.Project
            The created project. Its default edition carries the URL the
            documentation is published at.

        Raises
        ------
        DocverseApiError
            Raised if Docverse rejects the request, including a 409 when the
            project's slug already exists in the organization.
        DocverseNotDiscoveredError
            Raised if service discovery has no Docverse API.
        rubin.repertoire.RepertoireError
            Raised if service discovery could not be consulted.

        Notes
        -----
        Creating a project is not idempotent, so this request is never
        retried: a retry after a lost response could collide with the
        project the first attempt created.
        """
        url = f"{await self.get_api_url()}/orgs/{org}/projects"
        response = await self._http_client.post(
            url,
            json=project.model_dump(mode="json", exclude_unset=True),
            headers=self._auth_headers,
        )
        if not response.is_success:
            raise DocverseApiError.from_response(response)
        return Project.model_validate(response.json())

    async def _get(
        self, url: str, *, params: dict[str, str] | None = None
    ) -> Response:
        """Send an authenticated GET request, retrying transient failures.

        A GET is safe to repeat, so server errors and transport errors are
        retried with `~templatebot.storage.retry.retry_async`.

        Parameters
        ----------
        url
            The URL to get.
        params
            The query parameters of the request, if any.

        Returns
        -------
        httpx2.Response
            The successful response.

        Raises
        ------
        DocverseApiError
            Raised if Docverse rejects the request, or if it still fails
            with a server error after the retries are exhausted.
        httpx2.TransportError
            Raised if Docverse could not be reached after the retries are
            exhausted.
        """

        async def send() -> Response:
            r = await self._http_client.get(
                url, params=params, headers=self._auth_headers
            )
            r.raise_for_status()
            return r

        try:
            return await retry_async(
                send,
                logger=self._logger.bind(
                    docverse_method="GET", docverse_url=url
                ),
            )
        except HTTPStatusError as e:
            raise DocverseApiError.from_response(e.response) from e

    @property
    def _auth_headers(self) -> dict[str, str]:
        """The headers that authenticate a request to Docverse."""
        return {"Authorization": f"Bearer {self._token.get_secret_value()}"}


def _next_page_url(response: Response) -> str | None:
    """Return the URL of the next page of a paginated Docverse listing.

    Parameters
    ----------
    response
        A page of the listing.

    Returns
    -------
    str or None
        The absolute URL in the page's ``Link rel="next"`` header, or `None`
        if the page is the last one.
    """
    next_url = response.links.get("next", {}).get("url")
    if next_url is None:
        return None
    return str(response.url.join(next_url))
