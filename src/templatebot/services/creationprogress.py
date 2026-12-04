"""Progress of a project creation once its GitHub repository exists."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from enum import StrEnum

__all__ = [
    "CreatedResources",
    "CreationProgress",
    "CreationStep",
    "ProjectCreationError",
]


class CreationStep(StrEnum):
    """A step of a project creation that runs once its GitHub repository
    exists.

    Every step before this point (preprocessing, preflight and the
    repository creation itself) creates nothing if it fails, so only these
    steps can leave a partly created project behind.
    """

    provision_gafaelfawr_project = "provision_gafaelfawr_project"
    """Provision the repository's Gafaelfawr GitHub project."""

    check_github_project = "check_github_project"
    """Check that the Gafaelfawr GitHub project trusts the new repository."""

    create_docverse_project = "create_docverse_project"
    """Create the Docverse project, bound to the repository."""

    register_ltd_product = "register_ltd_product"
    """Register the project's product with LTD Keeper."""

    update_homepage = "update_homepage"
    """Set the repository's homepage to the published documentation."""

    push = "push"
    """Commit the rendered project and push it to the repository."""

    @property
    def description(self) -> str:
        """The step in plain terms, to follow "while" in a sentence."""
        return _STEP_DESCRIPTIONS[self]


_STEP_DESCRIPTIONS = {
    CreationStep.provision_gafaelfawr_project: (
        "provisioning the repository's Gafaelfawr GitHub project"
    ),
    CreationStep.check_github_project: (
        "checking that the Gafaelfawr GitHub project trusts the new repository"
    ),
    CreationStep.create_docverse_project: "creating the Docverse project",
    CreationStep.register_ltd_product: (
        "registering the documentation with LSST the Docs"
    ),
    CreationStep.update_homepage: "setting the repository's homepage",
    CreationStep.push: "pushing the project's files to the repository",
}
"""The plain-terms description of each step."""


@dataclass(frozen=True)
class CreatedResources:
    """What a project creation has created so far.

    The GitHub repository always comes first. Every other resource is
    `None` until its step has created it. The field names double as the
    keys of `log_context`.
    """

    github_repo_url: str
    """The URL of the GitHub repository."""

    gafaelfawr_project_id: int | None = None
    """The ID of the repository's Gafaelfawr GitHub project."""

    gafaelfawr_username: str | None = None
    """The bot username of the repository's Gafaelfawr GitHub project."""

    docverse_org: str | None = None
    """The slug of the Docverse organization holding the Docverse
    project.
    """

    docverse_slug: str | None = None
    """The slug of the Docverse project."""

    docverse_published_url: str | None = None
    """The URL the Docverse project publishes its documentation at."""

    ltd_product_slug: str | None = None
    """The slug of the LTD Keeper product."""

    @property
    def log_context(self) -> dict[str, str | int]:
        """Key/value pairs naming every created resource in a log event."""
        return {
            key: value
            for key, value in asdict(self).items()
            if value is not None
        }


class ProjectCreationError(Exception):
    """Raised when a project creation fails after its GitHub repository
    exists.

    There is no rollback, so the error carries what had already been
    created, to let an operator finish or clean up the project by hand. The
    error that failed the step is chained as this error's cause.

    Parameters
    ----------
    step
        The step that failed.
    created
        What had been created before the step failed.
    cause
        The error that failed the step.
    """

    def __init__(
        self,
        *,
        step: CreationStep,
        created: CreatedResources,
        cause: Exception,
    ) -> None:
        self.step = step
        self.created = created
        self.cause = cause
        super().__init__(
            f"Project creation failed while {step.description}, after "
            f"{created.github_repo_url} was created: "
            f"{type(cause).__name__}: {cause}"
        )


class CreationProgress:
    """Track a project creation once its GitHub repository exists.

    Each step runs inside `step`, which turns its failure into a
    `ProjectCreationError`. A step that creates a resource records it in
    `created` once it succeeds, so a later failure reports it.

    Parameters
    ----------
    github_repo_url
        The URL of the GitHub repository that was created.
    """

    def __init__(self, *, github_repo_url: str) -> None:
        self.created = CreatedResources(github_repo_url=github_repo_url)

    @contextmanager
    def step(self, step: CreationStep) -> Iterator[None]:
        """Run one step of the creation.

        Parameters
        ----------
        step
            The step the body of the ``with`` statement runs.

        Raises
        ------
        ProjectCreationError
            Raised if the step fails, naming the step and what had been
            created before it, with the step's error as its cause.
        """
        try:
            yield
        except Exception as e:
            raise ProjectCreationError(
                step=step, created=self.created, cause=e
            ) from e
