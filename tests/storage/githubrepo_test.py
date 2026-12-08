"""Tests for the GitHub repository storage interface."""

from __future__ import annotations

from typing import Any

import httpx
import httpx2
import pytest
import respx
import structlog
from gidgethub import GitHubException
from gidgethub.httpx import GitHubAPI

from templatebot.storage.githubrepo import (
    GitHubRepo,
    GitHubRepoNameConflictError,
)
from tests.support.github import (
    NAME_EXISTS_BODY,
    github_error,
    github_error_body,
)

CREATE_REPO_URL = "https://api.github.com/orgs/lsst-sqre/repos"


async def create_repo(name: str = "testn-001") -> None:
    """Create a repository in ``lsst-sqre`` through a real gidgethub client,
    whose requests respx answers.
    """
    async with httpx2.AsyncClient() as http_client:
        github_repo = GitHubRepo(
            owner="lsst-sqre",
            name=name,
            github_client=GitHubAPI(
                http_client, "templatebot", oauth_token="gh-token"
            ),
            logger=structlog.get_logger("templatebot"),
        )
        await github_repo.create_repo(description="A technote.")


@pytest.mark.asyncio
async def test_taken_name_raises_a_name_conflict_error(
    httpx2_mock: respx.MockRouter,
) -> None:
    """GitHub's refusal of a name that already exists in the owner's account
    is a name-conflict error naming the owner and the name, chaining
    gidgethub's error.
    """
    httpx2_mock.post(CREATE_REPO_URL).mock(
        return_value=httpx.Response(422, json=NAME_EXISTS_BODY)
    )

    with pytest.raises(GitHubRepoNameConflictError) as exc_info:
        await create_repo("testn-001")

    assert exc_info.value.owner == "lsst-sqre"
    assert exc_info.value.name == "testn-001"
    assert "lsst-sqre/testn-001" in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, GitHubException)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "body"),
    [
        pytest.param(
            422,
            github_error_body(
                {
                    "resource": "Repository",
                    "code": "custom",
                    "field": "name",
                    "message": "name is too long (maximum is 100 characters)",
                }
            ),
            id="other-name-error",
        ),
        pytest.param(
            422,
            github_error_body(
                {
                    "resource": "Repository",
                    "code": "invalid",
                    "field": "homepage",
                }
            ),
            id="other-field-invalid",
        ),
        pytest.param(
            422,
            {"message": "Visibility can't be private."},
            id="no-error-entries",
        ),
        pytest.param(403, {"message": "Forbidden"}, id="forbidden"),
        pytest.param(502, {"message": "Server Error"}, id="server-error"),
    ],
)
async def test_other_refusals_propagate_unchanged(
    status_code: int,
    body: dict[str, Any],
    httpx2_mock: respx.MockRouter,
) -> None:
    """Only a name that already exists becomes a name-conflict error. Any
    other refusal propagates as the error gidgethub raised for it.
    """
    httpx2_mock.post(CREATE_REPO_URL).mock(
        return_value=httpx.Response(status_code, json=body)
    )
    expected = github_error(status_code, body)

    with pytest.raises(GitHubException) as exc_info:
        await create_repo()

    assert type(exc_info.value) is type(expected)
    assert str(exc_info.value) == str(expected)
