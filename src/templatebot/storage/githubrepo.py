"""Storage interface to a GitHub repository."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import gidgethub
from gidgethub.httpx import GitHubAPI
from structlog.stdlib import BoundLogger

__all__ = ["GitHubRepo", "GitHubRepoNameConflictError"]


class GitHubRepoNameConflictError(Exception):
    """Raised when GitHub refuses to create a repository because its name
    already exists in the owner's account.

    GitHub creates nothing when it refuses a repository, so nothing exists
    when this is raised. The gidgethub error carrying GitHub's response is
    chained as this error's cause.

    Parameters
    ----------
    owner
        The owner (an organization) the repository was to be created in.
    name
        The name that is already taken.
    """

    def __init__(self, *, owner: str, name: str) -> None:
        self.owner = owner
        self.name = name
        super().__init__(
            f"GitHub refused to create {owner}/{name}: the name already "
            "exists in that account."
        )


def _is_name_conflict(
    error: gidgethub.InvalidField | gidgethub.ValidationError,
) -> bool:
    """Tell whether GitHub refused a repository because its name exists.

    GitHub answers with a 422 whose ``errors`` list has an entry for the
    ``name`` field, such as ``{"resource": "Repository", "code": "custom",
    "field": "name", "message": "name already exists on this account"}``.
    Depending on the entry's ``code``, gidgethub raises that as
    `gidgethub.InvalidField` or `gidgethub.ValidationError`.

    Parameters
    ----------
    error
        The error gidgethub raised for GitHub's refusal.
    """
    if not isinstance(error.errors, list):
        return False
    return any(
        isinstance(entry, Mapping)
        and entry.get("field") == "name"
        and (
            entry.get("code") == "already_exists"
            or "already exists" in str(entry.get("message", ""))
        )
        for entry in error.errors
    )


class GitHubRepo:
    """Storage interface to a GitHub repository."""

    def __init__(
        self,
        *,
        owner: str,
        name: str,
        github_client: GitHubAPI,
        logger: BoundLogger,
    ) -> None:
        self._owner = owner
        self._name = name
        self._github_client = github_client
        self._logger = logger

    async def create_repo(
        self,
        *,
        homepage: str | None = None,
        description: str | None = None,
        allow_squash_merge: bool = False,
        allow_merge_commit: bool = True,
        allow_rebase_merge: bool = False,
        delete_branch_on_merge: bool = True,
    ) -> dict[str, Any]:
        """Create the GitHub repository.

        Returns
        -------
        dict
            GitHub's description of the repository it created.

        Raises
        ------
        GitHubRepoNameConflictError
            Raised if GitHub refuses the repository because its name already
            exists in the owner's account. Nothing is created.
        gidgethub.GitHubException
            Raised if GitHub refuses the repository for any other reason.
        httpx2.HTTPError
            Raised if GitHub could not be reached.
        """
        # Construct arguments to GitHub
        data = {
            "name": self._name,
            # We want an empty repo for the render step.
            "auto_init": False,
            # Defaults for LSST
            "has_projects": False,
            "has_wiki": False,
            "allow_squash_merge": allow_squash_merge,
            "allow_merge_commit": allow_merge_commit,
            "allow_rebase_merge": allow_rebase_merge,
            "delete_branch_on_merge": delete_branch_on_merge,
        }
        if homepage is not None:
            data["homepage"] = homepage
        if description is not None:
            data["description"] = description
        self._logger.info("Creating repo", request_data=data)
        try:
            return await self._github_client.post(
                "/orgs{/org_name}/repos",
                url_vars={"org_name": self._owner},
                data=data,
            )
        except (gidgethub.InvalidField, gidgethub.ValidationError) as e:
            if _is_name_conflict(e):
                raise GitHubRepoNameConflictError(
                    owner=self._owner, name=self._name
                ) from e
            raise

    async def update_homepage(self, homepage: str) -> None:
        """Set the homepage URL of the GitHub repository.

        Parameters
        ----------
        homepage
            The new homepage URL.

        Raises
        ------
        gidgethub.GitHubException
            Raised if GitHub rejects the update.
        httpx2.HTTPError
            Raised if GitHub could not be reached.
        """
        await self._github_client.patch(
            "/repos{/owner}{/repo}",
            url_vars={"owner": self._owner, "repo": self._name},
            data={"homepage": homepage},
        )
