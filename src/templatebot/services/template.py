"""Template service."""

from __future__ import annotations

import asyncio
import copy
import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import Any

from cookiecutter.exceptions import CookiecutterException
from cookiecutter.main import cookiecutter
from gidgethub import GitHubException
from gidgethub.httpx import GitHubAPI
from httpx2 import AsyncClient, HTTPError
from jinja2 import TemplateError
from safir.slack.blockkit import SlackMessage, SlackTextField
from safir.slack.webhook import SlackWebhookClient
from structlog.stdlib import BoundLogger
from templatekit.repo import BaseTemplate, FileTemplate, ProjectTemplate

from templatebot.storage.authordb import AuthorDb
from templatebot.storage.docverseclient import DocverseClient
from templatebot.storage.gafaelfawrclient import GafaelfawrClient
from templatebot.storage.gitclone import GitClone
from templatebot.storage.githubappclientfactory import GitHubAppClientFactory
from templatebot.storage.githubrepo import (
    GitHubRepo,
    GitHubRepoNameConflictError,
)
from templatebot.storage.ltdclient import LtdClient
from templatebot.storage.slack import (
    SlackApiError,
    SlackChatUpdateMessageRequest,
    SlackWebApiClient,
)
from templatebot.storage.slack.blockkit import (
    SlackBlock,
    SlackMrkdwnTextObject,
    SlackSectionBlock,
)
from templatebot.storage.slack.variablesmodal import TemplateVariablesModal
from templatebot.templateannotation import (
    DocverseDocsSettings,
    LtdDocsSettings,
    TemplateAnnotationError,
    load_docs_settings,
)

from .alerts import request_alert_fields
from .creationprogress import CreationProgress, CreationStep
from .docsregistration import (
    CreatedRepository,
    DocsProject,
    DocsRegistrar,
    DocsSite,
    DocverseDocsRegistrar,
    DocverseNotConfiguredError,
    DocverseSlugTakenError,
    LtdDocsRegistrar,
)

__all__ = [
    "MAX_SERIAL_ATTEMPTS",
    "NoFreeSerialNumberError",
    "RenderedProject",
    "SerialNumberSkipReason",
    "SkippedSerialNumber",
    "TemplateRenderError",
    "TemplateService",
    "is_auto_numbered",
]

MAX_SERIAL_ATTEMPTS = 3
"""The most serial numbers one creation of an auto-numbered template tries.

Each attempt that finds its number taken rules it out and moves on to the
next free number. Numbers whose slugs the docs platform's listing shows as
taken are ruled out before the first attempt, so they use up none.
"""


class SerialNumberSkipReason(StrEnum):
    """Why a serial number was ruled out for an auto-numbered repository."""

    github_name_conflict = "github_name_conflict"
    """GitHub refused the repository because its name already existed."""

    docverse_slug_taken = "docverse_slug_taken"
    """The repository name, which is also the Docverse project's slug, was
    taken in the template's Docverse organization after the creation listed
    the organization's projects.
    """


@dataclass(frozen=True)
class SkippedSerialNumber:
    """A serial number ruled out while creating an auto-numbered repository,
    with the error that ruled it out.
    """

    number: int
    """The serial number."""

    error: GitHubRepoNameConflictError | DocverseSlugTakenError
    """GitHub's refusal of the repository, or the preflight's finding that
    its Docverse slug is taken.
    """

    @property
    def reason(self) -> SerialNumberSkipReason:
        """Why the number was ruled out."""
        if isinstance(self.error, GitHubRepoNameConflictError):
            return SerialNumberSkipReason.github_name_conflict
        return SerialNumberSkipReason.docverse_slug_taken

    @property
    def formatted_number(self) -> str:
        """The serial number as it appears in a document handle, such as
        ``001``.
        """
        return _format_serial_number(self.number)

    @property
    def repository_name(self) -> str:
        """The name of the repository that was tried with the number."""
        if isinstance(self.error, GitHubRepoNameConflictError):
            return self.error.name
        return self.error.slug

    @property
    def summary(self) -> str:
        """Why the number was ruled out, in a few words for an operator."""
        if isinstance(self.error, GitHubRepoNameConflictError):
            return "GitHub name conflict"
        summary = f"Docverse slug taken in {self.error.org}"
        if self.error.deleted:
            summary += " by a soft-deleted project"
        return summary


class NoFreeSerialNumberError(Exception):
    """Raised when every serial number tried for an auto-numbered repository
    turned out to be taken.

    Each attempt assigned the lowest number not yet ruled out, which
    excludes the numbers whose slugs the template's Docverse organization
    listed as taken before the first attempt. Either its slug was taken in
    that organization since the listing, or GitHub refused to create the
    repository because its name already existed. Neither creates anything,
    so nothing exists when this is raised. The last error that ruled a
    number out is chained as this error's cause.

    Parameters
    ----------
    github_owner
        The GitHub organization the repository was to be created in.
    series
        The document series, such as ``SQR``.
    skipped
        The serial numbers that were tried, in order, with why each was
        ruled out.
    """

    def __init__(
        self,
        *,
        github_owner: str,
        series: str,
        skipped: Sequence[SkippedSerialNumber],
    ) -> None:
        self.github_owner = github_owner
        self.series = series
        self.skipped = tuple(skipped)
        tried = ", ".join(
            f"{skip.repository_name} ({skip.summary})" for skip in self.skipped
        )
        super().__init__(
            f"No free {series} number was found in {github_owner} within "
            f"{len(self.skipped)} attempts. Each name tried was taken: "
            f"{tried}."
        )

    @property
    def serial_numbers(self) -> tuple[int, ...]:
        """The serial numbers that were tried, in order."""
        return tuple(skip.number for skip in self.skipped)

    @property
    def formatted_serial_numbers(self) -> tuple[str, ...]:
        """The serial numbers that were tried, as they appear in document
        handles (such as ``001``), in order.
        """
        return tuple(skip.formatted_number for skip in self.skipped)

    @property
    def repository_names(self) -> tuple[str, ...]:
        """The names of the repositories that were tried, in order."""
        return tuple(skip.repository_name for skip in self.skipped)


def _format_serial_number(number: int) -> str:
    """Format a serial number as it appears in a document handle."""
    return f"{number:03d}"


def _serial_repo_name(series: str, serial_number: str) -> str:
    """Name the repository of a numbered document, such as ``sqr-001``."""
    return f"{series.lower()}-{serial_number}"


def _parse_serial_number(series: str, name: str) -> int | None:
    """Parse the serial number from the name of a numbered document's
    repository, which is also its documentation project's slug.

    Parameters
    ----------
    series
        The document series, such as ``SQR``, in any case.
    name
        A repository name or slug, such as ``sqr-001``, in any case.

    Returns
    -------
    int or None
        The serial number, or `None` if the name is not that of a numbered
        document in the series.
    """
    pattern = rf"{re.escape(series.lower())}-(?P<number>\d+)"
    match = re.fullmatch(pattern, name.lower())
    return int(match["number"]) if match else None


async def _run_in_thread[**P, R](
    func: Callable[P, R], /, *args: P.args, **kwargs: P.kwargs
) -> R:
    """Run blocking work in a worker thread, keeping the event loop free.

    Rendering and git block, and on the event loop they would stall every
    other handler and the Kafka consumer's heartbeats.

    A thread can't be stopped, so if the caller is cancelled, the
    cancellation waits for the work to finish before it goes on. Otherwise
    the caller would remove the directory the work is still rendering into
    or pushing from. The work's own outcome is then dropped.
    """
    work = asyncio.ensure_future(asyncio.to_thread(func, *args, **kwargs))
    try:
        # The shield keeps a cancellation of the caller from cancelling
        # the work, which would only stop waiting for the thread.
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await asyncio.wait({work})
        raise


def is_auto_numbered(template: BaseTemplate) -> bool:
    """Tell whether templatebot assigns the repository names of a template's
    projects itself, as a serial number in a document series.

    The user cannot choose such a name, so templatebot moves on to the next
    number when the one it assigned turns out to be taken, and a name it
    assigned that can't be used at all is a fault of the template.
    """
    return template.name.startswith("technote_")


class TemplateRenderError(Exception):
    """Raised when cookiecutter cannot render a project template.

    A render fails on a Jinja error, a failing cookiecutter hook, or a
    variable the template uses but does not define. Every one of those is a
    bug in the template rather than in the values the user submitted, so
    retrying the same request cannot succeed.

    Parameters
    ----------
    template_name
        The name of the template that failed to render.
    git_ref
        The git ref of the templates repository the template came from.
    cause
        The error cookiecutter or Jinja raised. Its type and message are
        part of this error's message, so an operator alert shows them.
    """

    def __init__(
        self, *, template_name: str, git_ref: str, cause: Exception
    ) -> None:
        self.template_name = template_name
        self.git_ref = git_ref
        super().__init__(
            f"The {template_name} template (git ref {git_ref}) failed to "
            f"render: {type(cause).__name__}: {cause}"
        )


@dataclass(frozen=True)
class RenderedProject:
    """A project template rendered into a local directory.

    The rendered tree is kept with the template values it was rendered from,
    so that what is pushed can always be checked against the values the
    repository was created with.
    """

    project_dir: Path
    """The rendered project, in a directory of its own."""

    template_values: dict[str, Any]
    """A private copy of the template values the project was rendered from.

    The repository name is derived from these values, so they cover it too.
    """


@dataclass(frozen=True)
class _NewRepository:
    """The GitHub repository to create for a new project."""

    owner: str
    """The repository's owner (an organization)."""

    name: str
    """The repository's name."""

    description: str | None
    """The repository's description, if any."""


@dataclass(frozen=True)
class _ProjectRepository:
    """A GitHub repository created for a new project, with what it was
    created from.
    """

    repository: CreatedRepository
    """The repository GitHub created."""

    github_repo: GitHubRepo
    """The storage interface to the repository."""

    github_client: GitHubAPI
    """The GitHub client for the repository's owner."""

    docs_project: DocsProject
    """The documentation project named for the repository."""

    homepage: str | None
    """The homepage the repository was created with, if any."""

    rendered: RenderedProject
    """The project rendered for the repository, from the same template
    values.
    """


LATEX_TEMPLATES = (
    "latex_lsstdoc",
    "technote_aastex",
    "technote_adasstex",
    "technote_ascomtex",
    "technote_latex",
    "technote_spietex",
    "technote_epjconf",
    "test_report",
)


class TemplateService:
    """A service for operating with templates.

    Features include:

    - Having a user configure a template through a Slack modal view
    - Rendering a template with user-provided values and running the
      configuration of that repository and its documentation on LSST the
      Docs or Docverse.

    Parameters
    ----------
    logger
        The logger.
    http_client
        The shared HTTP client.
    slack_client
        The Slack Web API client.
    github_client_factory
        The factory for GitHub App installation clients.
    ltd_client
        The LSST the Docs client.
    docverse_client
        The Docverse client, or `None` if this environment cannot register
        projects with Docverse (no Gafaelfawr token or no service
        discovery). Docverse-annotated templates then fail in preflight.
    gafaelfawr_client
        The Gafaelfawr GitHub project client, or `None` if this environment
        cannot provision GitHub projects (no Gafaelfawr token or no service
        discovery). Docverse-annotated templates then fail in preflight.
    slack_alert_client
        The client for operator alerts, or `None` if operator alerting is
        not configured. It carries the informational alerts about a creation
        that goes on, such as a serial number skipped because its Docverse
        slug is taken; the view service reports failures.
    """

    def __init__(
        self,
        *,
        logger: BoundLogger,
        http_client: AsyncClient,
        slack_client: SlackWebApiClient,
        github_client_factory: GitHubAppClientFactory,
        ltd_client: LtdClient,
        docverse_client: DocverseClient | None,
        gafaelfawr_client: GafaelfawrClient | None,
        slack_alert_client: SlackWebhookClient | None,
    ) -> None:
        self._logger = logger
        self._http_client = http_client
        self._slack_client = slack_client
        self._github_client_factory = github_client_factory
        self._ltd_client = ltd_client
        self._docverse_client = docverse_client
        self._gafaelfawr_client = gafaelfawr_client
        self._slack_alert_client = slack_alert_client

    async def show_file_template_modal(
        self,
        *,
        user_id: str,
        trigger_id: str,
        message_ts: str,
        channel_id: str,
        template: FileTemplate,
        git_ref: str,
        repo_url: str,
    ) -> None:
        """Show a modal for selecting a file template."""
        if len(template.config["dialog_fields"]) == 0:
            await self._respond_with_nonconfigurable_content(
                template=template,
                channel_id=channel_id,
                trigger_message_ts=message_ts,
            )
        else:
            await self._open_template_modal(
                template=template,
                trigger_id=trigger_id,
                git_ref=git_ref,
                repo_url=repo_url,
                trigger_message_ts=message_ts,
                trigger_channel_id=channel_id,
            )

    async def show_project_template_modal(
        self,
        *,
        user_id: str,
        trigger_id: str,
        message_ts: str,
        channel_id: str,
        template: ProjectTemplate,
        git_ref: str,
        repo_url: str,
    ) -> None:
        """Show a modal for selecting a project template."""
        await self._open_template_modal(
            template=template,
            trigger_id=trigger_id,
            git_ref=git_ref,
            repo_url=repo_url,
            trigger_message_ts=message_ts,
            trigger_channel_id=channel_id,
        )

    async def _open_template_modal(
        self,
        *,
        template: FileTemplate | ProjectTemplate,
        trigger_id: str,
        git_ref: str,
        repo_url: str,
        trigger_message_ts: str | None = None,
        trigger_channel_id: str | None = None,
    ) -> None:
        """Open a modal for configuring a template."""
        modal_view = TemplateVariablesModal.create(
            template=template,
            git_ref=git_ref,
            repo_url=repo_url,
            trigger_message_ts=trigger_message_ts,
            trigger_channel_id=trigger_channel_id,
        )
        await self._slack_client.open_view(
            trigger_id=trigger_id, view=modal_view
        )

    async def _respond_with_nonconfigurable_content(
        self,
        *,
        template: FileTemplate,
        channel_id: str,
        trigger_message_ts: str,
    ) -> None:
        """Respond with non-configurable content."""
        # TODO(jonathansick): render the template and send it back to the user
        await self._post_status_update(
            channel_id=channel_id,
            message_ts=trigger_message_ts,
            text=(
                f"The {template.name} template does not require configuration."
            ),
        )

    async def _post_status_update(
        self,
        *,
        channel_id: str | None,
        message_ts: str | None,
        text: str,
        blocks: list[SlackBlock] | None = None,
        log_context: dict[str, str] | None = None,
    ) -> None:
        """Update a Slack message with progress, never failing the caller.

        Status updates are cosmetic: they report on work rather than doing
        any. A Slack outage must therefore not be able to discard a project
        the user asked for, so every failure is logged and swallowed here.

        Parameters
        ----------
        channel_id
            The channel holding the message to update. When either this or
            ``message_ts`` is `None` there is no message to update and the
            call is a no-op.
        message_ts
            The timestamp of the message to update.
        text
            The new message text, also used as the notification fallback.
        blocks
            The new Block Kit blocks, if any.
        log_context
            Extra key/value pairs to bind onto the failure log event. The
            final summary passes the repository URL this way, since that is
            what the user loses when the update is dropped.

        Notes
        -----
        The tradeoff is deliberate and worst for the *final* summary: if that
        update fails, the repository still exists but the user never sees its
        URL in Slack. The operator learns about it from this method's log
        event instead, which is why that call site passes the URL through
        ``log_context``.
        """
        if not (channel_id and message_ts):
            return
        try:
            await self._slack_client.update_message(
                message_update_request=SlackChatUpdateMessageRequest(
                    channel=channel_id,
                    ts=message_ts,
                    text=text,
                    blocks=blocks,
                )
            )
        except (HTTPError, SlackApiError) as e:
            self._logger.warning(
                "slack_status_update_failed",
                slack_method="chat.update",
                channel=channel_id,
                message_ts=message_ts,
                error=str(e),
                error_type=type(e).__name__,
                **(log_context or {}),
            )

    async def create_project_from_template(
        self,
        *,
        template: ProjectTemplate,
        git_ref: str,
        modal_values: dict[str, str],
        trigger_message_ts: str | None,
        trigger_channel_id: str | None,
        user_id: str,
    ) -> None:
        """Create a GitHub repository and set up a project from a template.

        The template is rendered in preflight, after the submitted values
        are turned into template variables and before anything is created,
        so a broken template costs nothing. That same render is what gets
        pushed once the repository exists.

        For a template whose repository names templatebot assigns itself as
        serial numbers (``technote_*``), the numbers whose slugs are taken
        in the template's Docverse organization, by live or soft-deleted
        projects, are ruled out from one listing of its projects before the
        first number is assigned. A number is also ruled out if another
        creation took it between the GitHub repository listing and the
        repository creation, or if its slug was taken in Docverse since the
        Docverse listing. The creation then goes on with the next free
        number and a render of its own, for up to `MAX_SERIAL_ATTEMPTS`
        numbers in all. Operators get an informational alert for each
        number skipped because its Docverse slug was taken since the
        listing.

        Parameters
        ----------
        template
            The project template to create the project from.
        git_ref
            The git ref of the templates repository the template came from.
        modal_values
            The values the user submitted in the template's Slack modal.
        trigger_message_ts
            The timestamp of the Slack message to update with progress.
        trigger_channel_id
            The channel holding the Slack message to update with progress.
        user_id
            The Slack ID of the user who submitted the template's modal. A
            Gafaelfawr GitHub project records it as who requested it.

        Raises
        ------
        TemplateRenderError
            Raised if the template fails to render. Nothing has been created
            when this is raised.
        NoFreeSerialNumberError
            Raised if, for an auto-numbered template, every serial number
            tried was taken, either as a GitHub repository name or as a
            Docverse slug taken since the listing. Nothing has been created
            when this is raised.
        templatebot.storage.githubrepo.GitHubRepoNameConflictError
            Raised if GitHub refuses the repository of a template whose
            repository name the user chose, because that name already
            exists. Nothing has been created when this is raised.
        templatebot.templateannotation.TemplateAnnotationError
            Raised if the template's ``templatebot`` annotation is invalid.
            Nothing has been created when this is raised.
        DocverseNotConfiguredError
            Raised if the template registers its documentation with Docverse,
            which this environment cannot do. Nothing has been created when
            this is raised.
        DocverseOrganizationUnavailableError
            Raised if the template's Docverse organization does not exist or
            templatebot's token cannot reach it. Nothing has been created
            when this is raised.
        DocverseAdminRoleMissingError
            Raised if templatebot lacks the ``admin`` role in the template's
            Docverse organization. Nothing has been created when this is
            raised.
        DocverseSlugTakenError
            Raised if the slug of a template whose repository name the user
            chose is already taken in the template's Docverse organization,
            even by a soft-deleted project. Nothing has been created when
            this is raised.
        UnusableDocsProjectError
            Raised if the template registers its documentation with Docverse
            and Docverse can't accept the repository name or the title, or
            the bot username Gafaelfawr would derive from the repository is
            too long. For an auto-numbered template, the repository name is
            the one templatebot assigned. Nothing has been created when this
            is raised.
        templatebot.storage.docverseclient.DocverseApiError
            Raised if Docverse fails in preflight any other way, such as a
            server error that outlasts the retries while it checks the
            organization or a slug, or lists the organization's projects for
            an auto-numbered template. Nothing has been created when this is
            raised.
        templatebot.services.creationprogress.ProjectCreationError
            Raised if any step fails once the GitHub repository exists:
            documentation registration (Gafaelfawr, Docverse or LTD Keeper),
            the homepage update, or the push. It names the failed step and
            everything created before it, and chains the step's error, such
            as a `~templatebot.storage.gafaelfawrclient.GafaelfawrApiError`
            or a `~templatebot.storage.docverseclient.DocverseApiError`.
            Nothing is rolled back.
        templatebot.storage.authordb.AuthorNotFoundError
            Raised if the author database has no entry for the submitted
            author ID.
        templatebot.storage.authordb.AuthorServiceError
            Raised if the author database could not be consulted.
        """
        await self._post_status_update(
            channel_id=trigger_channel_id,
            message_ts=trigger_message_ts,
            text="I'm creating your new project...",
        )

        # Preflight: the template's annotation decides where its
        # documentation is registered, and that platform checks it can
        # register projects at all (for Docverse, the organization and
        # templatebot's role in it). None of this depends on the submitted
        # values, so it is found before any other work, and checked once
        # however many repository names are tried.
        docs_registrar = self._create_docs_registrar(
            template=template, git_ref=git_ref
        )
        if docs_registrar is not None:
            await docs_registrar.preflight()

        # Preprocessing steps. First convert values from the Slack modal into
        # cookiecutter template variables. This expands the templatekit
        # preset_groups and preset_options into the full set of template
        # variables.
        template_values = self._transform_modal_values(
            template=template, modal_values=modal_values
        )

        # Expand the author_id variable into full author information, if
        # present. A failed lookup raises
        # `~templatebot.storage.authordb.AuthorNotFoundError` or
        # `~templatebot.storage.authordb.AuthorServiceError`, both of which
        # propagate untouched: the view service's seam owns the user-facing
        # failure message, and a second writer here would only race it for
        # the same trigger message.
        await self._expand_author_id_variable(template_values)

        # The rendered tree lives in this directory from the preflight render
        # until it has been pushed.
        with TemporaryDirectory() as tmp_dir:
            work_dir = Path(tmp_dir)

            # Name the repository, render the template and run the preflight
            # checks, then create the repository on GitHub. A broken template
            # stops the creation while nothing exists yet: a render failure
            # raises TemplateRenderError, which propagates to the view
            # service's seam, since that seam owns the user-facing message.
            if is_auto_numbered(template):
                created = await self._create_numbered_repository(
                    template=template,
                    git_ref=git_ref,
                    template_values=template_values,
                    docs_registrar=docs_registrar,
                    work_dir=work_dir,
                    user_id=user_id,
                    channel_id=trigger_channel_id,
                )
            else:
                created = await self._create_named_repository(
                    template=template,
                    git_ref=git_ref,
                    template_values=template_values,
                    docs_registrar=docs_registrar,
                    work_dir=work_dir,
                )
            repository = created.repository
            github_repo_url = repository.html_url

            # From here on the repository exists, and nothing is rolled
            # back. Each remaining step runs as a step of this progress, so
            # a failure raises ProjectCreationError naming the step and
            # everything created before it.
            progress = CreationProgress(github_repo_url=github_repo_url)
            docs_site: DocsSite | None = None
            if docs_registrar is not None:
                docs_site = await docs_registrar.register(
                    created.docs_project,
                    repository=repository,
                    user_id=user_id,
                    progress=progress,
                )
                # A platform that only knows the published URL once the
                # project is registered (Docverse) gets the repository's
                # homepage now.
                if (
                    docs_site.published_url is not None
                    and docs_site.published_url != created.homepage
                ):
                    with progress.step(CreationStep.update_homepage):
                        await self._update_homepage(
                            created.github_repo,
                            homepage=docs_site.published_url,
                            logger=self._logger.bind(
                                **docs_registrar.log_context,
                                github_repo=(
                                    f"{repository.owner}/{repository.name}"
                                ),
                            ),
                        )

            with progress.step(CreationStep.push):
                # The pushed tree must come from the same template values as
                # the repository that was created. Nothing changes them
                # after the repository is created, but if anything ever
                # does, this renders the template again first.
                rendered = await self._rerender_if_stale(
                    created.rendered,
                    template=template,
                    template_values=template_values,
                    git_ref=git_ref,
                    work_dir=work_dir,
                )
                # GitPython runs git synchronously, so the commits and
                # pushes run in a worker thread.
                await _run_in_thread(
                    self._push_project,
                    rendered=rendered,
                    template=template,
                    github_client=created.github_client,
                    github_repo_url=github_repo_url,
                )

        # Update the Slack message with the rendered project details
        reply_blocks: list[SlackBlock] = []
        reply_blocks.append(
            SlackSectionBlock(
                text=SlackMrkdwnTextObject(text="Your new project is ready!")
            )
        )
        if docs_site is not None:
            reply_blocks.append(
                SlackSectionBlock(
                    fields=[
                        SlackMrkdwnTextObject(text="*Web page:*"),
                        SlackMrkdwnTextObject(text="*Repository:*"),
                        SlackMrkdwnTextObject(
                            text=docs_site.published_url or "Unavailable"
                        ),
                        SlackMrkdwnTextObject(
                            text=github_repo_url or "Unavailable"
                        ),
                    ]
                )
            )
            reply_blocks.append(
                SlackSectionBlock(
                    text=SlackMrkdwnTextObject(
                        text=(
                            "_The homepage link may return a 404 error "
                            "until the site has been built._"
                        )
                    )
                )
            )
            if template.name in ("technote_rst", "technote_md"):
                reply_blocks.append(
                    SlackSectionBlock(
                        text=SlackMrkdwnTextObject(
                            text=(
                                "To learn how to write a Rubin technote "
                                "visit "
                                "https://documenteer.lsst.io/technotes/"
                            )
                        ),
                    )
                )
        else:
            reply_blocks.append(
                SlackSectionBlock(
                    fields=[
                        SlackMrkdwnTextObject(text="*Repository:*"),
                        SlackMrkdwnTextObject(
                            text=github_repo_url or "Unavailable"
                        ),
                    ]
                )
            )

        await self._post_status_update(
            channel_id=trigger_channel_id,
            message_ts=trigger_message_ts,
            text="Your new project is ready!",
            blocks=reply_blocks,
            log_context={"github_repo_url": github_repo_url},
        )

    async def _create_named_repository(
        self,
        *,
        template: ProjectTemplate,
        git_ref: str,
        template_values: dict[str, str],
        docs_registrar: DocsRegistrar | None,
        work_dir: Path,
    ) -> _ProjectRepository:
        """Create the repository of a template whose projects' repository
        names come from the submitted values.

        The user chose the name, so a name that turns out to be taken is not
        retried with another one.

        Raises
        ------
        templatebot.storage.githubrepo.GitHubRepoNameConflictError
            Raised if GitHub refuses the repository because its name already
            exists. Nothing has been created when this is raised.
        UnusableDocsProjectError
            Raised if the documentation registration can't use the
            repository name or the title. Nothing has been created when this
            is raised.
        TemplateRenderError
            Raised if the template fails to render. Nothing has been created
            when this is raised.
        """
        repository = self._name_repository(
            template=template, template_values=template_values
        )
        rendered = await self._render_project(
            template=template,
            template_values=template_values,
            git_ref=git_ref,
            work_dir=work_dir,
        )
        return await self._preflight_and_create_repository(
            repository,
            rendered=rendered,
            template_values=template_values,
            docs_registrar=docs_registrar,
        )

    async def _create_numbered_repository(
        self,
        *,
        template: ProjectTemplate,
        git_ref: str,
        template_values: dict[str, str],
        docs_registrar: DocsRegistrar | None,
        work_dir: Path,
        user_id: str,
        channel_id: str | None,
    ) -> _ProjectRepository:
        """Create the repository of an auto-numbered template, moving on to
        the next serial number when the assigned one is taken.

        Before the first attempt, the numbers of the series whose slugs are
        already taken on the docs platform (for Docverse, by any project in
        the organization, live or soft-deleted) are ruled out, from a single
        listing. They use up no attempt, get no render and send no operator
        alert. The GitHub organization's repositories are listed once too.

        Each attempt, up to `MAX_SERIAL_ATTEMPTS`, then assigns the lowest
        serial number that is free in that GitHub repository listing and has
        not been ruled out, renders the template with it, runs the preflight
        checks that depend on the repository name and creates the
        repository. The number is ruled out, and the next attempt runs, if
        its slug was taken in the template's Docverse organization since the
        docs platform's listing or if GitHub refuses the repository because
        another creation took its name since the GitHub listing. Nothing is
        created by a skipped attempt.

        Parameters
        ----------
        user_id
            The Slack ID of the user who submitted the template, for the
            operator alert about a skipped number.
        channel_id
            The Slack channel the submission came from, if known, for the
            operator alert about a skipped number.

        Raises
        ------
        NoFreeSerialNumberError
            Raised if the number of every attempt was taken. Nothing has
            been created when this is raised.
        TemplateRenderError
            Raised if the template fails to render. Nothing has been created
            when this is raised.
        templatebot.storage.docverseclient.DocverseApiError
            Raised if Docverse fails to list the organization's projects.
            Nothing has been created when this is raised.
        """
        taken = await self._list_docs_taken_serial_numbers(
            series=template_values["series"], docs_registrar=docs_registrar
        )
        # A number GitHub refuses because another creation took its name
        # since this listing is ruled out like any other, so no later
        # attempt needs to list the repositories again.
        series_numbers = await self._list_github_serial_numbers(
            github_org=template_values["github_org"],
            series=template_values["series"],
        )
        skipped: list[SkippedSerialNumber] = []
        rendered: RenderedProject | None = None
        for attempt in range(1, MAX_SERIAL_ATTEMPTS + 1):
            number = self._assign_technote_repo_serial(
                template_values,
                series_numbers=series_numbers,
                exclude=taken | {skip.number for skip in skipped},
            )
            repository = self._name_repository(
                template=template, template_values=template_values
            )
            # Every newly assigned number gets its own render: the guard
            # renders again whenever the values changed since the last one.
            rendered = (
                await self._render_project(
                    template=template,
                    template_values=template_values,
                    git_ref=git_ref,
                    work_dir=work_dir,
                )
                if rendered is None
                else await self._rerender_if_stale(
                    rendered,
                    template=template,
                    template_values=template_values,
                    git_ref=git_ref,
                    work_dir=work_dir,
                )
            )
            try:
                return await self._preflight_and_create_repository(
                    repository,
                    rendered=rendered,
                    template_values=template_values,
                    docs_registrar=docs_registrar,
                )
            except (GitHubRepoNameConflictError, DocverseSlugTakenError) as e:
                # The user can't choose the number, so a taken one is skipped
                # rather than failing the request.
                skip = SkippedSerialNumber(number=number, error=e)
                skipped.append(skip)
                await self._report_skipped_serial_number(
                    skip,
                    attempt=attempt,
                    repository=repository,
                    template=template,
                    user_id=user_id,
                    channel_id=channel_id,
                )
        raise NoFreeSerialNumberError(
            github_owner=template_values["github_org"],
            series=template_values["series"],
            skipped=skipped,
        ) from skipped[-1].error

    async def _list_docs_taken_serial_numbers(
        self, *, series: str, docs_registrar: DocsRegistrar | None
    ) -> frozenset[int]:
        """List the serial numbers of a series whose slugs are already taken
        on the template's docs platform.

        Each such number is ruled out before the first number is assigned,
        so it uses up no attempt, gets no render and sends no operator
        alert. They are logged together in one event.

        Parameters
        ----------
        series
            The document series, such as ``SQR``.
        docs_registrar
            The template's documentation registration, if any.

        Returns
        -------
        frozenset of int
            The serial numbers whose slugs are taken.

        Raises
        ------
        templatebot.storage.docverseclient.DocverseApiError
            Raised if Docverse fails to list the organization's projects.
            Nothing has been created when this is raised.
        httpx2.TransportError
            Raised if Docverse could not be reached after the retries are
            exhausted. Nothing has been created when this is raised.
        """
        if docs_registrar is None:
            return frozenset()
        slugs = await docs_registrar.list_taken_slugs()
        numbers = frozenset(
            number
            for slug in slugs
            if (number := _parse_serial_number(series, slug)) is not None
        )
        if numbers:
            self._logger.info(
                "serial_numbers_excluded",
                **docs_registrar.log_context,
                series=series,
                excluded_numbers=sorted(numbers),
            )
        return numbers

    async def _report_skipped_serial_number(
        self,
        skip: SkippedSerialNumber,
        *,
        attempt: int,
        repository: _NewRepository,
        template: ProjectTemplate,
        user_id: str,
        channel_id: str | None,
    ) -> None:
        """Log a serial number ruled out for an auto-numbered repository,
        and alert operators if they may want to act on it.

        A GitHub name conflict is an ordinary race between two creations, so
        it is only logged. A Docverse slug taken since the creation listed
        the organization's projects is logged as a warning and, if operator
        alerting is configured, gets an informational alert: for a live
        project, operators may want to clear the slug so the number can be
        used.

        Parameters
        ----------
        skip
            The skipped number and the error that ruled it out.
        attempt
            The attempt, counting from 1, that assigned the number.
        repository
            The repository that was to be created with the number.
        template
            The auto-numbered template.
        user_id
            The Slack ID of the user who submitted the template.
        channel_id
            The Slack channel the submission came from, if known.
        """
        logger = self._logger.bind(
            serial_number=skip.number,
            reason=skip.reason.value,
            attempt=attempt,
            github_repo=f"{repository.owner}/{repository.name}",
        )
        error = skip.error
        if isinstance(error, GitHubRepoNameConflictError):
            logger.info("serial_number_skipped")
            return
        logger.warning(
            "serial_number_skipped",
            docverse_org=error.org,
            docverse_slug=error.slug,
            docverse_project_deleted=error.deleted,
        )
        if self._slack_alert_client is not None:
            # Safir's webhook client logs and swallows its own failures, so
            # an alert can't fail the creation.
            await self._slack_alert_client.post(
                self._format_docverse_slug_skipped_alert(
                    error,
                    serial_number=skip.formatted_number,
                    template=template,
                    user_id=user_id,
                    channel_id=channel_id,
                )
            )

    def _format_docverse_slug_skipped_alert(
        self,
        error: DocverseSlugTakenError,
        *,
        serial_number: str,
        template: ProjectTemplate,
        user_id: str,
        channel_id: str | None,
    ) -> SlackMessage:
        """Compose the informational operator alert for a serial number
        skipped because its Docverse slug was taken after the creation
        listed the organization's projects.

        Like the alert for an unknown author ID, this carries no exception:
        nothing failed, and the creation moves on to the next number. For a
        live project's slug, it suggests operators clear the slug in
        Docverse if they want the number to be usable. Docverse never
        releases a soft-deleted project's slug, so for one it says the
        number can't be used instead.
        """
        if error.deleted:
            holder = "a soft-deleted project"
            advice = (
                "Docverse never releases the slug of a soft-deleted project, "
                "so the number can't be used."
            )
        else:
            holder = "a project"
            advice = (
                "Operators may want to clear the slug in Docverse so the "
                "number can be used."
            )
        return SlackMessage(
            message=(
                f"Templatebot skipped serial number {serial_number} for a "
                f"`{template.name}` project requested by {user_id} in "
                f"{channel_id or 'unknown'}, because {holder} in the "
                f"`{error.org}` Docverse organization already has the slug "
                f"`{error.slug}`. The number was ruled out for this "
                f"creation. {advice}"
            ),
            fields=[
                *request_alert_fields(
                    template_name=template.name,
                    template_type="project",
                    channel_id=channel_id,
                    user_id=user_id,
                ),
                SlackTextField(
                    heading="Docverse organization", text=error.org
                ),
                SlackTextField(heading="Skipped slug", text=error.slug),
                SlackTextField(
                    heading="Soft-deleted",
                    text="Yes" if error.deleted else "No",
                ),
            ],
        )

    async def _preflight_and_create_repository(
        self,
        repository: _NewRepository,
        *,
        rendered: RenderedProject,
        template_values: dict[str, str],
        docs_registrar: DocsRegistrar | None,
    ) -> _ProjectRepository:
        """Run the documentation preflight checks that depend on the
        repository name, then create the repository on GitHub.

        Parameters
        ----------
        repository
            The repository to create.
        rendered
            The project rendered for the repository.
        template_values
            The template values the project was rendered from.
        docs_registrar
            The template's documentation registration, if any.

        Raises
        ------
        templatebot.storage.githubrepo.GitHubRepoNameConflictError
            Raised if GitHub refuses the repository because its name already
            exists. Nothing has been created when this is raised.
        UnusableDocsProjectError
            Raised if the documentation registration can't use the
            repository name or the title. Nothing has been created when this
            is raised.
        """
        # The documentation project is named for the repository. Document
        # templates have a title; any other template falls back to the
        # repository's description or name.
        docs_project = DocsProject(
            slug=repository.name,
            title=template_values.get("title")
            or repository.description
            or repository.name,
        )
        if docs_registrar is not None:
            await docs_registrar.preflight_project(
                docs_project, github_owner=repository.owner
            )

        f = self._github_client_factory
        github_client = await f.create_installation_client_for_org(
            repository.owner
        )
        github_repo = GitHubRepo(
            owner=repository.owner,
            name=repository.name,
            github_client=github_client,
            logger=self._logger,
        )
        homepage = (
            docs_registrar.repository_homepage(docs_project)
            if docs_registrar is not None
            else None
        )
        github_repo_info = await github_repo.create_repo(
            homepage=homepage, description=repository.description
        )
        github_repo_url = github_repo_info["html_url"]
        if github_repo_url is None:
            raise RuntimeError("No GitHub repository URL was created.")
        return _ProjectRepository(
            repository=CreatedRepository(
                owner=repository.owner,
                name=repository.name,
                html_url=github_repo_url,
                id=github_repo_info["id"],
                owner_id=github_repo_info["owner"]["id"],
            ),
            github_repo=github_repo,
            github_client=github_client,
            docs_project=docs_project,
            homepage=homepage,
            rendered=rendered,
        )

    def _name_repository(
        self, *, template: ProjectTemplate, template_values: dict[str, str]
    ) -> _NewRepository:
        """Derive the owner, name and description of a project's repository
        from its template values.

        For an auto-numbered template the serial number must already be
        assigned. For ``latex_lsstdoc`` the submitted serial number is
        stored in the template values without its surrounding whitespace.

        Raises
        ------
        ValueError
            Raised if a ``latex_lsstdoc`` serial number is not a number.
            Nothing has been created when this is raised.
        """
        if is_auto_numbered(template):
            # Technotes have automatically assigned repository/serial
            # numbers, assigned before this is called.
            return _NewRepository(
                owner=template_values["github_org"],
                name=_serial_repo_name(
                    template_values["series"],
                    template_values["serial_number"],
                ),
                description=template_values["title"],
            )

        if template.name == "latex_lsstdoc":
            # Preprocessing steps for change control documents hosted in
            # docushare. These have manually-assigned serial numbers.
            #
            # The latex_lsstdoc dialog has no handle field. Its "Document
            # series" preset menu sets the series, and the author enters the
            # serial number on its own. The template derives the handle from
            # those two values when it is rendered.
            series = template_values["series"]
            serial_number = template_values["serial_number"].strip()
            if re.fullmatch(r"[0-9]+", serial_number) is None:
                # The serial number becomes part of the repository name and
                # the documentation slug, so it must be only the number.
                # TODO(jonathansick): send a Slack message to the user
                raise ValueError(
                    f"The serial number of a {series} document must be a "
                    f"number, such as 151 for LDM-151: "
                    f"{template_values['serial_number']!r}"
                )
            # TODO(jonathansick): Verify the document handle is not for a
            # document that already exists.
            template_values["serial_number"] = serial_number
            return _NewRepository(
                owner=template_values["github_org"],
                name=f"{series.lower()}-{serial_number}",
                description=template_values["title"],
            )

        if template.name == "test_report":
            # In test_report templates the series and serial_number are
            # manually assigned.
            return _NewRepository(
                owner=template_values["github_org"],
                name=_serial_repo_name(
                    template_values["series"],
                    template_values["serial_number"],
                ),
                description=template_values["title"],
            )

        if template.name == "stack_package":
            return _NewRepository(
                owner=template_values["github_org"],
                name=template_values["package_name"],
                description="A package in the LSST Science Pipelines.",
            )

        # A generic repository template. By definition the "name" is treated
        # as the github repo name, and the "github_org" is the owner.
        description: str | None = None
        if "summary" in template_values:
            description = template_values["summary"]
        elif "description" in template_values:
            description = template_values["description"]
        return _NewRepository(
            owner=template_values["github_org"],
            name=template_values["name"],
            description=description,
        )

    def _create_docs_registrar(
        self, *, template: ProjectTemplate, git_ref: str
    ) -> DocsRegistrar | None:
        """Pick the docs registration for a template's projects.

        Parameters
        ----------
        template
            The project template, whose annotation (or, without one, whose
            name) decides the documentation platform.
        git_ref
            The git ref of the templates repository, for logging.

        Returns
        -------
        DocsRegistrar or None
            The registration for the template's documentation platform, or
            `None` if its projects get no documentation registration.

        Raises
        ------
        templatebot.templateannotation.TemplateAnnotationError
            Raised if the template's ``templatebot`` annotation is invalid.
        DocverseNotConfiguredError
            Raised if the template registers with Docverse and this
            environment has no Docverse or Gafaelfawr client.
        """
        logger = self._logger.bind(template=template.name, git_ref=git_ref)
        try:
            settings = load_docs_settings(template)
        except TemplateAnnotationError as e:
            # Warning rather than error: the view service's seam logs the
            # abandoned creation itself at error level.
            logger.warning("template_annotation_invalid", error=str(e))
            raise

        registrar: DocsRegistrar | None
        match settings:
            case LtdDocsSettings():
                registrar = LtdDocsRegistrar(
                    ltd_client=self._ltd_client,
                    settings=settings,
                    logger=self._logger,
                )
            case DocverseDocsSettings():
                if (
                    self._docverse_client is None
                    or self._gafaelfawr_client is None
                ):
                    raise DocverseNotConfiguredError(
                        template_name=template.name,
                        reason=(
                            "Docverse registration needs both "
                            "TEMPLATEBOT_GAFAELFAWR_TOKEN and "
                            "REPERTOIRE_BASE_URL to be set."
                        ),
                    )
                registrar = DocverseDocsRegistrar(
                    docverse_client=self._docverse_client,
                    gafaelfawr_client=self._gafaelfawr_client,
                    settings=settings,
                    template_name=template.name,
                    logger=self._logger,
                )
            case None:
                registrar = None
        logger.info(
            "docs_platform_resolved",
            docs_platform=registrar.platform if registrar else None,
        )
        return registrar

    async def _update_homepage(
        self, github_repo: GitHubRepo, *, homepage: str, logger: BoundLogger
    ) -> None:
        """Set a repository's homepage, never failing the caller.

        The homepage is cosmetic: the repository and its documentation
        project already exist, so a failure is logged as a warning and the
        creation carries on.

        Parameters
        ----------
        github_repo
            The repository to update.
        homepage
            The new homepage URL.
        logger
            The logger, bound with the docs registration and repository.
        """
        try:
            await github_repo.update_homepage(homepage)
        except (GitHubException, HTTPError) as e:
            logger.warning(
                "github_homepage_update_failed",
                homepage=homepage,
                error=str(e),
                error_type=type(e).__name__,
            )
        else:
            logger.info("github_homepage_updated", homepage=homepage)

    async def create_file_from_template(
        self,
        *,
        template: FileTemplate,
        modal_values: dict[str, str],
        trigger_message_ts: str | None,
        trigger_channel_id: str | None,
    ) -> None:
        """Create a file from a template."""
        # TODO(jonathansick): implement this
        await self._post_status_update(
            channel_id=trigger_channel_id,
            message_ts=trigger_message_ts,
            text=f"Creating a file from the {template.name} template.",
        )

    def _transform_modal_values(  # noqa: C901
        self, *, template: BaseTemplate, modal_values: dict[str, str]
    ) -> dict[str, str]:
        """Transform modal values into template variables."""
        # TODO(jonathansick): Relocate this into either TemplateVariablesModal
        # (if we parse submissions back into with a subclass providing state)
        # or into the Template class.

        # Drop any null fields so that we get the defaults from cookiecutter.
        data = {k: v for k, v in modal_values.items() if v is not None}

        for field in template.config["dialog_fields"]:
            if "preset_groups" in field:
                # Handle as a preset_groups select menu
                selected_label = data[field["label"]]
                for option_group in field["preset_groups"]:
                    for option in option_group["options"]:
                        if option["label"] == selected_label:
                            data.update(dict(option["presets"].items()))
                del data[field["label"]]

            elif "preset_options" in field:
                # Handle as a preset select menu
                selected_value = data[field["label"]]
                for option in field["preset_options"]:
                    if option["value"] == selected_value:
                        data.update(dict(option["presets"].items()))
                del data[field["label"]]

            elif field["component"] == "select":
                # Handle as a regular select menu
                try:
                    selected_value = data[field["key"]]
                except KeyError:
                    # If field not in data, then it was not set, use defaults
                    continue

                # Replace any truncated values from select fields
                # with full values
                for option in field["options"]:
                    if option["value"] == selected_value:
                        data[field["key"]] = option["template_value"]
                        continue

        return data

    async def _expand_author_id_variable(
        self, template_values: dict[str, str]
    ) -> None:
        """Expand the author_id variable into full author information
        from lsst-texmf's authordb.yaml.

        Raises
        ------
        templatebot.storage.authordb.AuthorNotFoundError
            Raised if the author database has no entry for the submitted
            author ID.
        templatebot.storage.authordb.AuthorServiceError
            Raised if the author database could not be consulted.
        """
        author_id = template_values.get("author_id")
        if not author_id:
            return

        authordb = AuthorDb(self._http_client, self._logger)
        author_info = await authordb.get_author(author_id)

        template_values["first_author_given"] = author_info.given_name or ""
        template_values["first_author_family"] = author_info.family_name
        template_values["first_author_orcid"] = (
            str(author_info.orcid) if author_info.orcid else ""
        )
        template_values["first_author_affil_name"] = (
            author_info.affiliations[0].name
            if author_info.affiliations
            else ""
        )
        template_values["first_author_affil_internal_id"] = (
            author_info.affiliations[0].internal_id
            if author_info.affiliations
            else ""
        )
        template_values["first_author_affil_address"] = (
            author_info.affiliations[0].address.city
            if author_info.affiliations
            and author_info.affiliations[0].address
            and author_info.affiliations[0].address.city
            else ""
        )

    async def _list_github_serial_numbers(
        self, *, github_org: str, series: str
    ) -> frozenset[int]:
        """List the serial numbers of a series' repositories in a GitHub
        organization.

        This walks every repository in the organization, so a creation does
        it once, however many numbers it tries.

        Parameters
        ----------
        github_org
            The GitHub organization.
        series
            The document series, such as ``SQR``, in any case.

        Returns
        -------
        frozenset of int
            The serial numbers of the series' repositories.
        """
        f = self._github_client_factory
        ghclient = await f.create_installation_client_for_org(github_org)
        repo_iter = ghclient.getiter(
            "/orgs{/org}/repos", url_vars={"org": github_org}
        )
        series_numbers: set[int] = set()
        async for repo_info in repo_iter:
            number = _parse_serial_number(series, repo_info["name"])
            if number is not None:
                series_numbers.add(number)

        self._logger.debug(
            "Collected existing numbers for series",
            series=series,
            series_numbers=sorted(series_numbers),
        )
        return frozenset(series_numbers)

    def _assign_technote_repo_serial(
        self,
        template_values: dict[str, str],
        *,
        series_numbers: Collection[int],
        exclude: Collection[int] = frozenset(),
    ) -> int:
        """Assign a repository serial number for a technote and update the
        template values.

        The following standard technote template values are updated:

        - ``serial_number``

        Parameters
        ----------
        template_values
            The template values, giving the GitHub organization and the
            series. Updated with the assigned serial number.
        series_numbers
            The serial numbers of the series' repositories in the GitHub
            organization, from `_list_github_serial_numbers`.
        exclude
            Numbers ruled out during this creation, which are never
            assigned even if no repository in the series has them.

        Returns
        -------
        int
            The assigned serial number.
        """
        org_name = template_values["github_org"]
        series = template_values["series"].lower()

        new_number = self._propose_number(series_numbers, exclude=exclude)
        serial_number = _format_serial_number(new_number)
        repo_name = _serial_repo_name(series, serial_number)

        self._logger.info(
            "Selected new technote repo name",
            name=repo_name,
            org=org_name,
            excluded_numbers=sorted(exclude),
        )

        # Update the template values. This relies on all technotes having
        # the same variables structure.
        template_values["serial_number"] = serial_number
        return new_number

    def _propose_number(
        self,
        series_numbers: Collection[int],
        *,
        exclude: Collection[int] = frozenset(),
    ) -> int:
        """Propose a technote number given the numbers already in use.

        The proposal is the lowest number, starting from 1, that is neither
        in use nor excluded. This fills in any gap in the numbering scheme,
        unless the number in the gap is excluded.

        Parameters
        ----------
        series_numbers
            The numbers of the existing documents in the series.
        exclude
            Numbers that must not be proposed, even to fill a gap.
        """
        unavailable = set(series_numbers) | set(exclude)
        number = 1
        while number in unavailable:
            number += 1
        return number

    async def _render_project(
        self,
        *,
        template: ProjectTemplate,
        template_values: dict[str, Any],
        git_ref: str,
        work_dir: Path,
    ) -> RenderedProject:
        """Render a project template into a fresh directory and keep the
        values it was rendered from.

        Cookiecutter renders in a worker thread, so the event loop stays
        free for other handlers and the Kafka consumer's heartbeats.

        Parameters
        ----------
        template
            The project template to render.
        template_values
            The cookiecutter template variables to render with. The returned
            `RenderedProject` keeps its own copy, so later changes to this
            dictionary show up as a difference rather than leaking in.
        git_ref
            The git ref of the templates repository, for logging and errors.
        work_dir
            A directory that outlives the render. Each render gets a new,
            empty subdirectory of it, so a second render never mixes with the
            files of an earlier one.

        Returns
        -------
        RenderedProject
            The rendered project and the values it was rendered from.

        Raises
        ------
        TemplateRenderError
            Raised if cookiecutter cannot render the template: a Jinja error,
            a failing hook, or an undefined variable.
        """
        logger = self._logger.bind(template=template.name, git_ref=git_ref)
        values = copy.deepcopy(template_values)
        render_dir = Path(mkdtemp(prefix="render-", dir=work_dir))
        try:
            # Cookiecutter renders synchronously and runs the template's
            # hooks, so it runs in a worker thread.
            project_dir = await _run_in_thread(
                self._render_template,
                template=template,
                template_values=copy.deepcopy(values),
                tmp_dir=render_dir,
            )
        except (CookiecutterException, TemplateError) as e:
            # Warning rather than error: the view service's seam logs the
            # abandoned creation itself at error level, and FastStream logs
            # the traceback of the re-raised error.
            logger.warning(
                "template_render_failed",
                error=str(e),
                error_type=type(e).__name__,
            )
            raise TemplateRenderError(
                template_name=template.name, git_ref=git_ref, cause=e
            ) from e
        logger.info("template_render_succeeded", project_dir=str(project_dir))
        return RenderedProject(project_dir=project_dir, template_values=values)

    async def _rerender_if_stale(
        self,
        rendered: RenderedProject,
        *,
        template: ProjectTemplate,
        template_values: dict[str, Any],
        git_ref: str,
        work_dir: Path,
    ) -> RenderedProject:
        """Guarantee a rendered project matches the current template values.

        This is the guard on the invariant that the pushed content is always
        rendered from the same template values as the created repository.
        Normally the values have not changed since the preflight render and
        that render is returned as is.

        Parameters
        ----------
        rendered
            The project rendered earlier, with the values it was rendered
            from.
        template
            The project template, should it need rendering again.
        template_values
            The template values the repository was created with.
        git_ref
            The git ref of the templates repository, for logging and errors.
        work_dir
            The directory holding renders, as for `_render_project`.

        Returns
        -------
        RenderedProject
            ``rendered`` itself if its values match ``template_values``,
            otherwise a new render from ``template_values``.

        Raises
        ------
        TemplateRenderError
            Raised if the template has to be rendered again and that render
            fails.
        """
        if rendered.template_values == template_values:
            return rendered
        changed = sorted(
            key
            for key in rendered.template_values.keys() | template_values.keys()
            if rendered.template_values.get(key) != template_values.get(key)
        )
        self._logger.info(
            "template_values_changed_since_render",
            template=template.name,
            git_ref=git_ref,
            changed_keys=changed,
        )
        return await self._render_project(
            template=template,
            template_values=template_values,
            git_ref=git_ref,
            work_dir=work_dir,
        )

    def _push_project(
        self,
        *,
        rendered: RenderedProject,
        template: ProjectTemplate,
        github_client: GitHubAPI,
        github_repo_url: str,
    ) -> None:
        """Commit a rendered project and push it to its new repository.

        LaTeX templates then get the lsst-texmf submodule as a second commit
        and push, since adding it needs the network and a git remote.

        This blocks on git and the network, so run it in a worker thread.
        """
        git_repo = GitClone.init_repo(
            path=rendered.project_dir, github_client=github_client
        )
        git_repo.commit("Initial commit")
        git_repo.push(remote_url=github_repo_url, branch="main")

        if template.name in LATEX_TEMPLATES:
            # Add the https://github.com/lsst/lsst-texmf repository as a
            # submodule and push it to the repository.
            git_repo.repo.create_submodule(
                name="lsst-texmf",
                path="lsst-texmf",
                url="https://github.com/lsst/lsst-texmf.git",
                branch="main",
            )
            git_repo.commit("Add lsst-texmf submodule")
            git_repo.push(remote_url=github_repo_url, branch="main")

    def _render_template(
        self,
        *,
        template: ProjectTemplate,
        template_values: dict[str, Any],
        tmp_dir: Path,
    ) -> Path:
        """Render a project template to a local directory.

        Returns
        -------
        pathlib.Path
            Path to the rendered project itself, which is a subdirectory of
            tmp_dir.
        """
        cookiecutter(
            str(template.path),
            output_dir=str(tmp_dir),
            overwrite_if_exists=True,
            no_input=True,
            extra_context=template_values,
        )
        self._logger.debug("Rendered cookiecutter project")

        # Find the rendered directory. The actual name is templated so its
        # easier to just find it.
        subdirs = [x for x in tmp_dir.iterdir() if x.is_dir()]
        if len(subdirs) > 1:
            self._logger.warning(
                "Found an unexpected number of possible repo dirs",
                dirs=subdirs,
            )
        return subdirs[0]
