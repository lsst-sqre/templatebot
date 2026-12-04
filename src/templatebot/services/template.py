"""Template service."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import Any

from cookiecutter.exceptions import CookiecutterException
from cookiecutter.main import cookiecutter
from gidgethub import GitHubException
from gidgethub.httpx import GitHubAPI
from httpx2 import AsyncClient, HTTPError
from jinja2 import TemplateError
from structlog.stdlib import BoundLogger
from templatekit.repo import BaseTemplate, FileTemplate, ProjectTemplate

from templatebot.storage.authordb import AuthorDb
from templatebot.storage.docverseclient import DocverseClient
from templatebot.storage.gafaelfawrclient import GafaelfawrClient
from templatebot.storage.gitclone import GitClone
from templatebot.storage.githubappclientfactory import GitHubAppClientFactory
from templatebot.storage.githubrepo import GitHubRepo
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

from .creationprogress import CreationProgress, CreationStep
from .docsregistration import (
    CreatedRepository,
    DocsProject,
    DocsRegistrar,
    DocsSite,
    DocverseDocsRegistrar,
    DocverseNotConfiguredError,
    LtdDocsRegistrar,
)

__all__ = ["RenderedProject", "TemplateRenderError", "TemplateService"]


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
    ) -> None:
        self._logger = logger
        self._http_client = http_client
        self._slack_client = slack_client
        self._github_client_factory = github_client_factory
        self._ltd_client = ltd_client
        self._docverse_client = docverse_client
        self._gafaelfawr_client = gafaelfawr_client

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

    async def create_project_from_template(  # noqa: PLR0912 PLR0915 C901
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
            Raised if the new project's slug is already taken in the
            template's Docverse organization, even by a soft-deleted
            project. Nothing has been created when this is raised.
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
        # documentation is registered. It doesn't depend on the submitted
        # values, so an invalid annotation is found before any other work.
        docs_registrar = self._create_docs_registrar(
            template=template, git_ref=git_ref
        )

        # Values for the repository creation. We'll set these during the
        # pre-processing steps.
        github_owner: str
        github_name: str
        github_description: str | None = None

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

        # Derive the repository's name and description. The documentation
        # platform was decided by the annotation above, not here.
        if template.name.startswith("technote_"):
            # Handle preprocessing steps for technotes. These have
            # automatically assigned repository/serial numbers
            await self._assign_technote_repo_serial(template_values)
            github_owner = template_values["github_org"]
            github_name = (
                f"{template_values['series'].lower()}"
                f"-{template_values['serial_number']}"
            )
            github_description = template_values["title"]

        elif template.name == "latex_lsstdoc":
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
            github_owner = template_values["github_org"]
            github_name = f"{series.lower()}-{serial_number}"
            github_description = template_values["title"]

        elif template.name == "test_report":
            # In test_report templates the series and serial_number are
            # manually assigned.
            github_name = (
                f"{template_values['series'].lower()}-"
                f"{template_values['serial_number']}"
            )
            github_owner = template_values["github_org"]
            github_description = template_values["title"]

        elif template.name == "stack_package":
            github_name = template_values["package_name"]
            github_owner = template_values["github_org"]
            github_description = "A package in the LSST Science Pipelines."

        else:
            # A generic repository template. By definition the "name"
            # is treated as teh github repo name, and the "github_org"
            # is the owner.
            github_name = template_values["name"]
            github_owner = template_values["github_org"]
            if "summary" in template_values:
                github_description = template_values["summary"]
            elif "description" in template_values:
                github_description = template_values["description"]

        # The documentation project is named for the repository. Document
        # templates have a title; any other template falls back to the
        # repository's description or name.
        docs_project = DocsProject(
            slug=github_name,
            title=template_values.get("title")
            or github_description
            or github_name,
        )

        # The rendered tree lives in this directory from the preflight render
        # until it has been pushed.
        with TemporaryDirectory() as tmp_dir:
            work_dir = Path(tmp_dir)

            # Preflight: render the template before anything is created, so a
            # broken template stops the creation while nothing exists yet.
            # A failure raises TemplateRenderError, which propagates to the
            # view service's seam: that seam owns the user-facing message.
            rendered = self._render_project(
                template=template,
                template_values=template_values,
                git_ref=git_ref,
                work_dir=work_dir,
            )
            if docs_registrar is not None:
                await docs_registrar.preflight(docs_project)

            # Create the repository on GitHub
            f = self._github_client_factory
            github_client = await f.create_installation_client_for_org(
                github_owner
            )
            github_repo = GitHubRepo(
                owner=github_owner,
                name=github_name,
                github_client=github_client,
                logger=self._logger,
            )
            homepage = (
                docs_registrar.repository_homepage(docs_project)
                if docs_registrar is not None
                else None
            )
            github_repo_info = await github_repo.create_repo(
                homepage=homepage, description=github_description
            )
            github_repo_url = github_repo_info["html_url"]
            if github_repo_url is None:
                raise RuntimeError("No GitHub repository URL was created.")

            # From here on the repository exists, and nothing is rolled
            # back. Each remaining step runs as a step of this progress, so
            # a failure raises ProjectCreationError naming the step and
            # everything created before it.
            progress = CreationProgress(github_repo_url=github_repo_url)
            docs_site: DocsSite | None = None
            if docs_registrar is not None:
                docs_site = await docs_registrar.register(
                    docs_project,
                    repository=CreatedRepository(
                        owner=github_owner,
                        name=github_name,
                        html_url=github_repo_url,
                        id=github_repo_info["id"],
                        owner_id=github_repo_info["owner"]["id"],
                    ),
                    user_id=user_id,
                    progress=progress,
                )
                # A platform that only knows the published URL once the
                # project is registered (Docverse) gets the repository's
                # homepage now.
                if (
                    docs_site.published_url is not None
                    and docs_site.published_url != homepage
                ):
                    with progress.step(CreationStep.update_homepage):
                        await self._update_homepage(
                            github_repo,
                            homepage=docs_site.published_url,
                            logger=self._logger.bind(
                                **docs_registrar.log_context,
                                github_repo=f"{github_owner}/{github_name}",
                            ),
                        )

            with progress.step(CreationStep.push):
                # The pushed tree must come from the same template values as
                # the repository that was created. Nothing changes them yet,
                # but if anything ever does, this renders the template again
                # first.
                rendered = self._rerender_if_stale(
                    rendered,
                    template=template,
                    template_values=template_values,
                    git_ref=git_ref,
                    work_dir=work_dir,
                )
                self._push_project(
                    rendered=rendered,
                    template=template,
                    github_client=github_client,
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

    async def _assign_technote_repo_serial(
        self, template_values: dict[str, str]
    ) -> None:
        """Assign a repository serial number for a technote and update the
        template values.

        The following standard technote template values are updated:

        - ``serial_number``
        """
        org_name = template_values["github_org"]
        series = template_values["series"].lower()

        series_pattern = re.compile(r"^" + series + r"-(?P<number>\d+)$")

        # Get repository names from GitHub for this org
        f = self._github_client_factory
        ghclient = await f.create_installation_client_for_org(org_name)
        repo_iter = ghclient.getiter(
            "/orgs{/org}/repos", url_vars={"org": org_name}
        )
        series_numbers = []
        async for repo_info in repo_iter:
            name = repo_info["name"].lower()
            m = series_pattern.match(name)
            if m is None:
                continue
            series_numbers.append(int(m.group("number")))

        self._logger.debug(
            "Collected existing numbers for series, series_numbers",
            series=series,
            series_numbers=series_numbers,
        )

        new_number = self._propose_number([int(n) for n in series_numbers])
        serial_number = f"{new_number:03d}"
        repo_name = f"{series.lower()}-{serial_number}"

        self._logger.info(
            "Selected new technote repo name", name=repo_name, org=org_name
        )

        # Update the template values. This relies on all technotes having
        # the same variables structure.
        template_values["serial_number"] = serial_number

    def _propose_number(self, series_numbers: list[int]) -> int:
        """Propose a technote number given the list of available document
        numbers.

        This algorithm starts from 1, increments numbers by 1, and will fill in
        any gaps in the numbering scheme.
        """
        series_numbers.sort()

        n_documents = len(series_numbers)

        if n_documents == 0:
            return 1

        for i in range(n_documents):
            serial_number = series_numbers[i]

            if i == 0 and serial_number > 1:
                return 1

            if i + 1 == n_documents:
                # it might be the next-highest number
                return series_numbers[i] + 1

            # check if the next number is missing
            if series_numbers[i + 1] != serial_number + 1:
                return serial_number + 1

        raise RuntimeError("propose_number should not be in this state.")

    def _render_project(
        self,
        *,
        template: ProjectTemplate,
        template_values: dict[str, Any],
        git_ref: str,
        work_dir: Path,
    ) -> RenderedProject:
        """Render a project template into a fresh directory and keep the
        values it was rendered from.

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
            project_dir = self._render_template(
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

    def _rerender_if_stale(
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
        return self._render_project(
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
