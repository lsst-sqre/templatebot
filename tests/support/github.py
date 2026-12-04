"""Test helpers for GitHub's REST API."""

from __future__ import annotations

import json
from typing import Any

from gidgethub import GitHubException
from gidgethub.sansio import decipher_response

__all__ = [
    "NAME_EXISTS_BODY",
    "github_error",
    "github_error_body",
]

NAME_EXISTS_BODY: dict[str, Any] = {
    "message": "Repository creation failed.",
    "errors": [
        {
            "resource": "Repository",
            "code": "custom",
            "field": "name",
            "message": "name already exists on this account",
        }
    ],
    "documentation_url": (
        "https://docs.github.com/rest/repos/repos"
        "#create-an-organization-repository"
    ),
    "status": "422",
}
"""GitHub's response body when it refuses to create a repository whose name
is already taken in the owner's account.
"""


def github_error_body(*errors: dict[str, str]) -> dict[str, Any]:
    """Build a 422 response body for a refused repository creation.

    Parameters
    ----------
    *errors
        The entries of the body's ``errors`` list.
    """
    return {"message": "Repository creation failed.", "errors": list(errors)}


def github_error(status_code: int, body: dict[str, Any]) -> GitHubException:
    """Build the exception gidgethub raises for a GitHub error response.

    The response goes through gidgethub's own decoding, so the exception has
    exactly the type and attributes gidgethub gives it.

    Parameters
    ----------
    status_code
        The HTTP status of the response.
    body
        The JSON body of the response.
    """
    try:
        decipher_response(
            status_code,
            {"content-type": "application/json; charset=utf-8"},
            json.dumps(body).encode(),
        )
    except GitHubException as e:
        return e
    raise AssertionError(f"gidgethub accepted a {status_code} response")
