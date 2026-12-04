"""Mocks of the Gafaelfawr GitHub project API."""

from __future__ import annotations

from typing import Any

__all__ = [
    "GAFAELFAWR_API_URL",
    "GAFAELFAWR_URL",
    "github_project_json",
]

GAFAELFAWR_URL = "https://roundtable.example.org/auth/api"
"""Base URL of the Gafaelfawr API, as the mocked discovery reports it."""

GAFAELFAWR_API_URL = f"{GAFAELFAWR_URL}/v1"
"""Base URL of version ``v1`` of the Gafaelfawr API, as the mocked discovery
reports it.
"""


def github_project_json(
    *,
    template: str,
    repository: str,
    repository_id: int,
    repository_owner_id: int,
    project_id: int = 42,
    description: str | None = None,
    requested_by: str | None = None,
) -> dict[str, Any]:
    """Build the body of a Gafaelfawr GitHub project resource.

    Parameters
    ----------
    template
        The name of the project template the project was provisioned from.
    repository
        The project's GitHub repository, as ``owner/name``.
    repository_id
        The GitHub ID of the repository.
    repository_owner_id
        The GitHub ID of the repository's owner.
    project_id
        The project's ID in Gafaelfawr.
    description
        The project's description.
    requested_by
        Who the project was requested by.
    """
    owner, name = repository.split("/")
    timestamp = "2026-12-04T12:00:00Z"
    return {
        "id": project_id,
        "template": template,
        "description": description,
        "requested_by": requested_by,
        "username": f"bot-gh-{owner}-{name}",
        "repository": repository,
        "repository_id": repository_id,
        "repository_owner_id": repository_owner_id,
        "workflow": ".github/workflows/ci.yaml",
        "environment": None,
        "ref": "refs/heads/main",
        "scopes": ["exec:docverse", "exec:linkcheck", "write:intersphinx"],
        "max_lifetime": "PT1H",
        "uid": None,
        "gid": None,
        "groups": [{"name": "g_docverse_uploaders", "id": 2000}],
        "enabled": True,
        "created": timestamp,
        "created_by": "bot-templatebot",
        "modified": timestamp,
        "modified_by": "bot-templatebot",
    }
