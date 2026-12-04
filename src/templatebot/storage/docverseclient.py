"""Docverse API client."""

from __future__ import annotations

from docverse.models import Project, ProjectCreate
from httpx import AsyncClient, Response
from pydantic import SecretStr
from rubin.repertoire import DiscoveryClient
from structlog.stdlib import BoundLogger

__all__ = ["DocverseApiError", "DocverseClient", "DocverseNotDiscoveredError"]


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
        error_type: str | None = None
        detail = response.text[:200]
        try:
            errors = response.json()["detail"]
        except ValueError, KeyError, TypeError:
            errors = None
        if isinstance(errors, str):
            detail = errors
        elif isinstance(errors, list):
            entries = [error for error in errors if isinstance(error, dict)]
            messages = [
                str(error["msg"]) for error in entries if "msg" in error
            ]
            if messages:
                detail = "; ".join(messages)
            if entries and entries[0].get("type"):
                error_type = str(entries[0]["type"])
        return cls(
            method=response.request.method,
            url=str(response.request.url),
            status_code=response.status_code,
            error_type=error_type,
            detail=detail,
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

    @property
    def _auth_headers(self) -> dict[str, str]:
        """The headers that authenticate a request to Docverse."""
        return {"Authorization": f"Bearer {self._token.get_secret_value()}"}
