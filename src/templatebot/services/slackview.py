"""A service for handling Slack view interactions."""

from __future__ import annotations

import json
from collections.abc import Callable
from functools import partial

from httpx2 import HTTPError
from rubin.squarebot.models.kafka import SquarebotSlackViewSubmissionValue
from safir.slack.blockkit import (
    SlackBaseField,
    SlackCodeBlock,
    SlackMessage,
    SlackTextField,
)
from safir.slack.webhook import SlackWebhookClient
from structlog.stdlib import BoundLogger

from templatebot.constants import TEMPLATE_VARIABLES_MODAL_CALLBACK_ID
from templatebot.storage.authordb import (
    AuthorNotFoundError,
    AuthorServiceError,
)
from templatebot.storage.docverseclient import DocverseApiError
from templatebot.storage.gafaelfawrclient import GafaelfawrApiError
from templatebot.storage.githubrepo import GitHubRepoNameConflictError
from templatebot.storage.repo import RepoManager
from templatebot.storage.slack import (
    SlackApiError,
    SlackChatPostMessageRequest,
    SlackChatUpdateMessageRequest,
    SlackWebApiClient,
)
from templatebot.storage.slack.blockkit import (
    SECTION_TEXT_MAX_LENGTH,
    SlackBlock,
    SlackMrkdwnTextObject,
    SlackSectionBlock,
)
from templatebot.storage.slack.variablesmodal import (
    TemplateVariablesModalMetadata,
)
from templatebot.templateannotation import TemplateAnnotationError

from .alerts import request_alert_fields
from .creationprogress import (
    CreatedResources,
    PossibleResources,
    ProjectCreationError,
)
from .docsregistration import (
    DocsProjectField,
    DocverseNotConfiguredError,
    DocverseOrganizationError,
    DocverseSlugTakenError,
    UnusableDocsProjectError,
)
from .template import (
    NoFreeSerialNumberError,
    SkippedSerialNumber,
    TemplateRenderError,
    TemplateService,
    is_auto_numbered,
)

AUTHOR_LIST_URL = (
    "https://docs.google.com/spreadsheets/d/"
    "1_zXLp7GaIJnzihKsyEAz298_xdbrgxRgZ1_86kwhGPY/edit?pli=1&gid=0#gid=0"
)
"""The author list spreadsheet, where a user can look up their author ID."""

AUTHORDB_EDIT_URL = (
    "https://github.com/lsst/lsst-texmf/edit/main/etc/authordb.yaml"
)
"""GitHub's editor for lsst-texmf's ``etc/authordb.yaml``.

Opening this URL starts a pull request adding an author, which is the only
way a missing author ID gets fixed.
"""

SUBMITTED_VALUES_MAX_BLOCKS = 3
"""The most code blocks the dump of a user's submitted values may fill.

Besides its limit on each block, Slack refuses a message whose blocks add up
to too much text (``msg_blocks_too_long``). It doesn't document that limit,
which has been seen at around 13,200 characters, so the dump is kept well
under it, with room for the rest of the message.
"""

QUOTED_VALUE_MAX_LENGTH = 100
"""The most characters of a submitted value a failure message quotes.

A value the message names, such as a repository name that is too long, is
shortened past this, so the message stays within Slack's limits. The values
block still hands the whole value back.
"""

type UserMessageFormatter = Callable[[], tuple[str, list[SlackBlock]]]
"""Build the text and blocks of the Slack message reporting a failure to the
user.

Failure paths hand the reporter one of these rather than a finished message,
so the message is only built once the failure is on record for operators.
"""


def _service_error_type(error: Exception) -> tuple[str, str] | None:
    """Find the error type a Gafaelfawr or Docverse error response carried.

    Parameters
    ----------
    error
        The error that ended a creation attempt.

    Returns
    -------
    tuple of str, or None
        The name of the service and its error type, such as
        ``("Gafaelfawr", "github_project_overlap")``, or `None` if the error
        is not a Gafaelfawr or Docverse error, or its response carried no
        error type.
    """
    match error:
        case GafaelfawrApiError(error_type=str() as error_type):
            return "Gafaelfawr", error_type
        case DocverseApiError(error_type=str() as error_type):
            return "Docverse", error_type
        case _:
            return None


def _describe_docverse_project(*, org: str | None, slug: str) -> str:
    """Name a Docverse project, whether it was created or may exist."""
    return f"`{slug}` in the `{org}` organization"


def _format_resource_list(resources: list[tuple[str, str]]) -> str:
    """Format resources, as their headings and descriptions, as a bulleted
    list for the user's message.
    """
    return "\n".join(
        f"• *{heading}:* {description}" for heading, description in resources
    )


def _split_lines(text: str, max_length: int) -> list[str]:
    """Split text into pieces of at most ``max_length`` characters.

    Pieces break between lines where they can, dropping the line break, and
    inside a line only when that line alone is longer than ``max_length``.

    Parameters
    ----------
    text
        The text to split.
    max_length
        The most characters a piece may have.

    Returns
    -------
    list of str
        The pieces, in order.
    """
    pieces: list[str] = []
    for line in text.split("\n"):
        # An empty line still gets a piece, so it isn't lost.
        for start in range(0, max(len(line), 1), max_length):
            segment = line[start : start + max_length]
            # Only the last segment of a line can be shorter than the
            # maximum, so a line break is only ever restored between lines.
            if pieces and len(pieces[-1]) + 1 + len(segment) <= max_length:
                pieces[-1] += "\n" + segment
            else:
                pieces.append(segment)
    return pieces


def _shorten(value: str) -> str:
    """Shorten a submitted value to quote in a message, marking the cut with
    an ellipsis.
    """
    if len(value) <= QUOTED_VALUE_MAX_LENGTH:
        return value
    return value[: QUOTED_VALUE_MAX_LENGTH - 1] + "…"


def _code_list(items: list[str]) -> str:
    """Join items as inline code in a sentence, such as ``a``, ``b`` and
    ``c``.
    """
    quoted = [f"`{item}`" for item in items]
    if len(quoted) <= 1:
        return "".join(quoted)
    return f"{', '.join(quoted[:-1])} and {quoted[-1]}"


class SlackViewService:
    """A service for handling Slack view interactions."""

    def __init__(
        self,
        logger: BoundLogger,
        slack_client: SlackWebApiClient,
        repo_manager: RepoManager,
        template_service: TemplateService,
        slack_alert_client: SlackWebhookClient | None = None,
    ) -> None:
        self._logger = logger
        self._slack_client = slack_client
        self._repo_manager = repo_manager
        self._template_service = template_service
        self._slack_alert_client = slack_alert_client

    async def handle_view_submission(
        self, payload: SquarebotSlackViewSubmissionValue
    ) -> None:
        """Handle a Slack view submission interaction.

        This is a glue layer that the Kafka consumer can call directly to
        handle view submission events. This service then delegates to the
        appropriate domain-specific service like TemplateService to handle
        the submission. This serivce is also responsible for extracting
        information from the view submission payload so that the domain
        service can focus on the business logic.
        """
        self._logger.debug(
            "Got view submission", payload=payload.model_dump(mode="json")
        )
        if payload.view["callback_id"] == TEMPLATE_VARIABLES_MODAL_CALLBACK_ID:
            await self._handle_template_render(payload)

    async def _handle_template_render(  # noqa: C901 PLR0912
        self, payload: SquarebotSlackViewSubmissionValue
    ) -> None:
        """Handle the submission of a template variables modal to create
        either a new file or project.

        See `TemplateVariablesModal` for more information on the modal.
        """
        if "private_metadata" not in payload.view:
            self._logger.error(
                "No private metadata in variables modal view submission",
                payload=payload.model_dump(mode="json"),
            )
            return
        private_metadata = TemplateVariablesModalMetadata.model_validate_json(
            payload.view["private_metadata"]
        )
        templates_repo = self._repo_manager.get_repo(private_metadata.git_ref)
        template = templates_repo[private_metadata.template_name]

        modal_values = self._extract_modal_values(payload)

        # This is the seam where a terminal failure becomes visible. It is
        # the outermost place that still knows which Slack message triggered
        # the modal, and it covers both the file and the project path.
        try:
            if private_metadata.type == "file":
                await self._template_service.create_file_from_template(
                    template=template,
                    modal_values=modal_values,
                    trigger_message_ts=private_metadata.trigger_message_ts,
                    trigger_channel_id=private_metadata.trigger_channel_id,
                )
            elif private_metadata.type == "project":
                await self._template_service.create_project_from_template(
                    template=template,
                    git_ref=private_metadata.git_ref,
                    modal_values=modal_values,
                    trigger_message_ts=private_metadata.trigger_message_ts,
                    trigger_channel_id=private_metadata.trigger_channel_id,
                    user_id=payload.user.id,
                )
        except AuthorNotFoundError as e:
            # A typo, or an author who is not in lsst-texmf yet. The
            # submission is just as lost as any other failure, but the fix
            # belongs to the user, so they get instructions instead of an
            # apology and the operator gets a soft alert instead of an
            # incident. Returning normally keeps a user's typo out of
            # FastStream's traceback log; the offset was committed before
            # this handler ran either way.
            await self._report_author_not_found(
                error=e,
                metadata=private_metadata,
                modal_values=modal_values,
                user_id=payload.user.id,
            )
        except AuthorServiceError as e:
            # The author database never answered, so nothing is known about
            # the author ID: sending the user to the author list would waste
            # their time on an ID that is probably fine. The operator side is
            # unchanged, though -- an outage really is an incident -- and the
            # error is re-raised so FastStream logs the traceback.
            await self._report_abandoned_creation(
                error=e,
                metadata=private_metadata,
                user_id=payload.user.id,
                user_message=partial(
                    self._format_author_service_error_message,
                    metadata=private_metadata,
                    modal_values=modal_values,
                ),
            )
            raise
        except TemplateRenderError as e:
            # The template itself is broken, which preflight found before
            # anything was created. The user can't fix it and a retry renders
            # the same broken template, so the message says so; the operator
            # gets the full alert with the exception, since someone has to
            # fix the template.
            await self._report_abandoned_creation(
                error=e,
                metadata=private_metadata,
                user_id=payload.user.id,
                user_message=partial(
                    self._format_template_render_error_message,
                    metadata=private_metadata,
                    modal_values=modal_values,
                ),
            )
            raise
        except TemplateAnnotationError as e:
            # The template's templatebot annotation is invalid, which
            # preflight found before anything was created. Like a render
            # failure, it is a template bug: the operator alert carries the
            # validation error so someone can fix the annotation.
            await self._report_abandoned_creation(
                error=e,
                metadata=private_metadata,
                user_id=payload.user.id,
                user_message=partial(
                    self._format_template_annotation_error_message,
                    metadata=private_metadata,
                    modal_values=modal_values,
                ),
            )
            raise
        except DocverseNotConfiguredError as e:
            # The template is fine, but this environment can't register its
            # documentation. That is a setup problem for the operators.
            await self._report_abandoned_creation(
                error=e,
                metadata=private_metadata,
                user_id=payload.user.id,
                user_message=partial(
                    self._format_docverse_not_configured_message,
                    metadata=private_metadata,
                    modal_values=modal_values,
                ),
            )
            raise
        except DocverseOrganizationError as e:
            # The annotated Docverse organization doesn't exist, templatebot
            # can't reach it, or templatebot isn't an admin of it. Preflight
            # found it before anything was created, and only an operator can
            # fix it: the alert carries the error, which names the
            # organization and, for a missing role, the admin role.
            await self._report_abandoned_creation(
                error=e,
                metadata=private_metadata,
                user_id=payload.user.id,
                user_message=partial(
                    self._format_docverse_org_error_message,
                    error=e,
                    metadata=private_metadata,
                    modal_values=modal_values,
                ),
            )
            raise
        except DocverseSlugTakenError as e:
            # The document name the user chose is taken in Docverse, which
            # preflight found before anything was created. Nothing is broken,
            # so like an unknown author ID this is a warning and a message
            # for the user, not an incident. (Auto-numbered templates never
            # get here: they move on to the next number instead.)
            await self._report_docverse_slug_taken(
                error=e,
                metadata=private_metadata,
                modal_values=modal_values,
                user_id=payload.user.id,
            )
        except UnusableDocsProjectError as e:
            if DocsProjectField.repository_name in e.fields and (
                is_auto_numbered(template)
            ):
                # Templatebot assigned the repository name, so the user
                # can't choose another one: the template is at fault, and
                # someone has to fix it. Preflight found it before anything
                # was created.
                await self._report_abandoned_creation(
                    error=e,
                    metadata=private_metadata,
                    user_id=payload.user.id,
                    user_message=partial(
                        self._format_assigned_name_unusable_message,
                        error=e,
                        metadata=private_metadata,
                        modal_values=modal_values,
                    ),
                )
                raise
            # The user chose the values that can't be used (the title is
            # always theirs), which preflight found before anything was
            # created. Like a taken name, this is a warning and a message for
            # the user, not an incident.
            await self._report_unusable_docs_project(
                error=e,
                metadata=private_metadata,
                modal_values=modal_values,
                user_id=payload.user.id,
            )
        except GitHubRepoNameConflictError as e:
            # The repository name the user chose already exists on GitHub,
            # which refused to create it, so nothing was created. Like a
            # taken Docverse slug, the fix is the user's: a warning and a
            # message for them, not an incident. (Auto-numbered templates
            # never get here: they move on to the next number instead.)
            await self._report_github_repo_name_taken(
                error=e,
                metadata=private_metadata,
                modal_values=modal_values,
                user_id=payload.user.id,
            )
        except NoFreeSerialNumberError as e:
            # Every serial number tried was taken, on GitHub or in Docverse,
            # so nothing was created. Losing the request this way is no
            # ordinary race, so the operators get the full alert with the
            # numbers tried and why each was skipped.
            await self._report_abandoned_creation(
                error=e,
                metadata=private_metadata,
                user_id=payload.user.id,
                user_message=partial(
                    self._format_no_free_serial_number_message,
                    error=e,
                    metadata=private_metadata,
                    modal_values=modal_values,
                ),
            )
            raise
        except ProjectCreationError as e:
            # A step failed after the GitHub repository was created, and
            # nothing is rolled back. The user must not hear that nothing
            # was created: both they and the operators hear which step
            # failed, what already exists and what may exist, so an operator
            # can finish or clean up the project by hand.
            await self._report_abandoned_creation(
                error=e,
                metadata=private_metadata,
                user_id=payload.user.id,
                user_message=partial(
                    self._format_partial_creation_message,
                    error=e,
                    metadata=private_metadata,
                    modal_values=modal_values,
                ),
            )
            raise
        except Exception as e:
            await self._report_abandoned_creation(
                error=e,
                metadata=private_metadata,
                user_id=payload.user.id,
            )
            raise

    def _extract_modal_values(
        self, payload: SquarebotSlackViewSubmissionValue
    ) -> dict[str, str]:
        """Flatten a view submission's block state into a value per action.

        Note that these submission values aren't the same as the template
        variables, because templatekit offers compound variables like
        preset_groups and preset_options that effectively set multiple
        cookiecutter template variables based on one modal value. The
        template service is responsible for translating these submission
        values into template variables.
        """
        modal_values: dict[str, str] = {}
        for block_state in payload.view["state"]["values"].values():
            for action_id, action_state in block_state.items():
                if action_state["type"] == "plain_text_input":
                    modal_values[action_id] = action_state["value"]
                elif action_state["type"] == "static_select":
                    modal_values[action_id] = action_state["selected_option"][
                        "value"
                    ]
                else:
                    self._logger.warning(
                        "Unhandled action type in view submission",
                        action_id=action_id,
                        action_type=action_state["type"],
                        action_state=action_state,
                    )
        return modal_values

    async def _report_author_not_found(
        self,
        *,
        error: AuthorNotFoundError,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
        user_id: str,
    ) -> None:
        """Tell the user how to fix an author ID the author database does
        not know, and let the operator know it happened.

        This is the only writer of a failure message for this case: the
        template service leaves the exception untouched precisely so that
        one message, written here, wins the trigger message.

        Parameters
        ----------
        error
            The lookup failure, carrying the author ID that was not found.
        metadata
            The modal's private metadata, carrying the template name and the
            Slack message that triggered it.
        modal_values
            The values the user submitted, echoed back so they can be pasted
            into a retry.
        user_id
            The Slack ID of the user whose submission was lost.
        """
        # Warning, not error: nothing is broken, and no operator has to act.
        self._logger.warning(
            "author_id_not_found",
            template=metadata.template_name,
            template_type=metadata.type,
            channel=metadata.trigger_channel_id,
            message_ts=metadata.trigger_message_ts,
            user=user_id,
            author_id=error.author_id,
        )
        if self._slack_alert_client is not None:
            # Safir's webhook client logs and swallows its own failures, so
            # this cannot turn into a second error on the failure path and
            # needs no guard of its own.
            await self._slack_alert_client.post(
                self._format_author_not_found_alert(
                    error=error, metadata=metadata, user_id=user_id
                )
            )
        await self._report_to_user(
            message=partial(
                self._format_author_not_found_message,
                error=error,
                metadata=metadata,
                modal_values=modal_values,
            ),
            metadata=metadata,
        )

    def _format_author_not_found_alert(
        self,
        *,
        error: AuthorNotFoundError,
        metadata: TemplateVariablesModalMetadata,
        user_id: str,
    ) -> SlackMessage:
        """Compose the soft operator alert for an author ID that was not
        found.

        Unlike `_format_operator_alert` this carries no exception block: the
        lookup worked and gave a definite answer, so there is no failure for
        an operator to investigate. The alert exists only so the team can
        notice a pattern -- an author who keeps being asked for and is still
        missing from lsst-texmf.
        """
        noun = "file" if metadata.type == "file" else "project"
        channel = metadata.trigger_channel_id or "unknown"
        return SlackMessage(
            message=(
                f"Templatebot could not find author ID `{error.author_id}` "
                f"for a `{metadata.template_name}` {noun} requested by "
                f"{user_id} in {channel}. The user was told how to find or "
                "add the author ID."
            ),
            fields=self._alert_fields(metadata=metadata, user_id=user_id),
        )

    def _format_author_not_found_message(
        self,
        *,
        error: AuthorNotFoundError,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
    ) -> tuple[str, list[SlackBlock]]:
        """Compose the Slack message that tells the user how to fix an
        unknown author ID.

        The submitted values are dumped for the user to paste into a retry,
        the same as on every other failure path through this seam.
        """
        noun = "file" if metadata.type == "file" else "project"
        text = (
            f"I couldn't find information for author ID `{error.author_id}`."
        )
        guidance = (
            f"{text}\n\n"
            f"Check <{AUTHOR_LIST_URL}|the author list> for the correct "
            f"author ID, or <{AUTHORDB_EDIT_URL}|open a pull request for "
            "`etc/authordb.yaml` in lsst/lsst-texmf> to add a new author."
            f"\n\nNo {noun} was created. Here are the values you submitted, "
            "so you can paste them back in when you try again:"
        )
        return text, [
            SlackSectionBlock(text=SlackMrkdwnTextObject(text=guidance)),
            *self._submitted_values_blocks(modal_values),
        ]

    def _submitted_values_blocks(
        self, modal_values: dict[str, str]
    ) -> list[SlackBlock]:
        """Dump the values a user submitted into fenced code blocks.

        These are the raw modal values -- what the user actually typed --
        rather than the expanded cookiecutter variables, so the blocks paste
        straight back into a second attempt.

        A single Slack input holds up to 3000 characters, and JSON escapes
        add more, so one long value can overflow a section block. The dump
        is therefore split across code blocks, between lines where it can,
        so that no block exceeds Slack's limit. Past
        `SUBMITTED_VALUES_MAX_BLOCKS` blocks the rest of the dump is cut
        off, with a note saying so, to keep the message small enough for
        Slack to accept. This never raises, whatever the user submitted.
        """
        dump = json.dumps(modal_values, indent=2, ensure_ascii=False)
        fence = "```"
        max_length = SECTION_TEXT_MAX_LENGTH - len(f"{fence}\n\n{fence}")
        pieces = _split_lines(dump, max_length)
        blocks: list[SlackBlock] = [
            SlackSectionBlock(
                text=SlackMrkdwnTextObject(text=f"{fence}\n{piece}\n{fence}")
            )
            for piece in pieces[:SUBMITTED_VALUES_MAX_BLOCKS]
        ]
        if len(pieces) > SUBMITTED_VALUES_MAX_BLOCKS:
            note = (
                "_The values you submitted are too long to show in full, so "
                "the rest of them are cut off here._"
            )
            blocks.append(
                SlackSectionBlock(text=SlackMrkdwnTextObject(text=note))
            )
        return blocks

    async def _report_abandoned_creation(
        self,
        *,
        error: Exception,
        metadata: TemplateVariablesModalMetadata,
        user_id: str,
        user_message: UserMessageFormatter | None = None,
    ) -> None:
        """Record and report a creation attempt that was abandoned partway.

        Nothing here re-runs the work: `create_project_from_template` is not
        idempotent, so the only useful responses to a terminal failure are to
        tell the user their request is gone and to leave the operator a
        searchable marker.

        The marker log and the operator alert come first, and the user's
        message is only built after them, so nothing that goes wrong with
        the user's message can cost the operator the record of a lost
        request -- or of a repository it left behind.

        Parameters
        ----------
        error
            The exception that ended the creation attempt. It is reported by
            type rather than by message, since its text is not written for
            the user. For a `ProjectCreationError` the marker log and the
            operator alert report the failed step's own error, along with
            the step, what had been created and what may exist.
        metadata
            The modal's private metadata, carrying the template name and the
            Slack message that triggered it.
        user_id
            The Slack ID of the user whose submission was lost.
        user_message
            Builds the text and blocks to show the user, for a failure that
            has a more useful account than "something went wrong". Defaults
            to the generic abandoned-creation message. The operator side of
            the report is the same either way.
        """
        # The traceback is deliberately left to the re-raise in the caller,
        # which FastStream logs; this event is the searchable marker that
        # names the request that was lost.
        self._logger.error(
            "project_creation_abandoned",
            template=metadata.template_name,
            template_type=metadata.type,
            channel=metadata.trigger_channel_id,
            message_ts=metadata.trigger_message_ts,
            user=user_id,
            **self._error_log_context(error),
        )
        if self._slack_alert_client is not None:
            # Safir's webhook client logs and swallows its own failures, so
            # this cannot turn into a second error on the failure path and
            # needs no guard of its own.
            await self._slack_alert_client.post(
                self._format_operator_alert(
                    error=error, metadata=metadata, user_id=user_id
                )
            )
        await self._report_to_user(
            message=user_message
            or partial(
                self._format_failure_message, error=error, metadata=metadata
            ),
            metadata=metadata,
        )

    def _error_log_context(self, error: Exception) -> dict[str, str | int]:
        """Describe the error that abandoned a creation for its marker log.

        Parameters
        ----------
        error
            The exception that ended the creation attempt.

        Returns
        -------
        dict
            The error's message and type. For a `ProjectCreationError`
            these are of the failed step's own error, joined by the failed
            step, every created resource and every resource that may exist.
            A Gafaelfawr or Docverse error adds the service's error type.
        """
        context: dict[str, str | int] = {}
        cause = error
        if isinstance(error, ProjectCreationError):
            cause = error.cause
            context["failed_step"] = error.step.value
            context.update(error.created.log_context)
            context.update(error.may_exist.log_context)
        context["error"] = str(cause)
        context["error_type"] = type(cause).__name__
        service_error = _service_error_type(cause)
        if service_error is not None:
            service, error_type = service_error
            context[f"{service.lower()}_error_type"] = error_type
        return context

    def _format_author_service_error_message(
        self,
        *,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
    ) -> tuple[str, list[SlackBlock]]:
        """Compose the Slack message for an author database that could not
        be reached.

        The lookup never got an answer, so this message says nothing about
        the author ID that was submitted: it is probably fine, and it is not
        the user's to fix either way. What the message does say is that the
        request is gone and worth retrying later, and it hands the submitted
        values back so that retry is a paste rather than a retype.
        """
        noun = "file" if metadata.type == "file" else "project"
        text = "I couldn't reach the author database."
        detail = (
            f"{text}\n\nNo {noun} was created, and your submission wasn't "
            "saved, so please try again later. If it keeps happening, report "
            "it in #dm-square.\n\nHere are the values you submitted, so you "
            "can paste them back in when you try again:"
        )
        return text, [
            SlackSectionBlock(text=SlackMrkdwnTextObject(text=detail)),
            *self._submitted_values_blocks(modal_values),
        ]

    def _format_template_render_error_message(
        self,
        *,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
    ) -> tuple[str, list[SlackBlock]]:
        """Compose the Slack message for a template that failed to render.

        The fault is in the template, not in what the user submitted, so
        the message says that retrying won't help. It only claims operators
        were notified when an alert webhook is configured; otherwise it asks
        the user to report the problem. The submitted values are handed back
        for a retry once the template is fixed.
        """
        noun = "file" if metadata.type == "file" else "project"
        text = f"The `{metadata.template_name}` template failed to render."
        detail = (
            f"{text}\n\nNo {noun} was created. The problem is in the "
            "template itself, not in the values you entered, so trying "
            "again won't help until the template is fixed. "
            f"{self._operator_follow_up()}"
            "\n\nHere are the values you submitted, so you can paste them "
            "back in once the template is fixed:"
        )
        return text, [
            SlackSectionBlock(text=SlackMrkdwnTextObject(text=detail)),
            *self._submitted_values_blocks(modal_values),
        ]

    def _format_template_annotation_error_message(
        self,
        *,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
    ) -> tuple[str, list[SlackBlock]]:
        """Compose the Slack message for a template whose ``templatebot``
        annotation is invalid.

        Like a render failure, this is a fault in the template that the user
        cannot fix, so the message says that retrying won't help and hands
        the submitted values back for a retry once the template is fixed.
        """
        noun = "file" if metadata.type == "file" else "project"
        text = f"The `{metadata.template_name}` template is misconfigured."
        detail = (
            f"{text}\n\nIts `templatebot` settings in `templatekit.yaml` "
            "are invalid, so I can't tell where to publish its "
            f"documentation. No {noun} was created. The problem is in the "
            "template itself, not in the values you entered, so trying "
            "again won't help until the template is fixed. "
            f"{self._operator_follow_up()}"
            "\n\nHere are the values you submitted, so you can paste them "
            "back in once the template is fixed:"
        )
        return text, [
            SlackSectionBlock(text=SlackMrkdwnTextObject(text=detail)),
            *self._submitted_values_blocks(modal_values),
        ]

    def _format_docverse_not_configured_message(
        self,
        *,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
    ) -> tuple[str, list[SlackBlock]]:
        """Compose the Slack message for a Docverse-annotated template in an
        environment that cannot register projects with Docverse.

        Neither the user nor the template is at fault: templatebot's own
        setup is missing, which only operators can fix.
        """
        return self._format_setup_problem_message(
            text=(
                f"The `{metadata.template_name}` template publishes its "
                "documentation with Docverse, but Docverse registration "
                "isn't configured for templatebot here."
            ),
            metadata=metadata,
            modal_values=modal_values,
        )

    def _format_docverse_org_error_message(
        self,
        *,
        error: DocverseOrganizationError,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
    ) -> tuple[str, list[SlackBlock]]:
        """Compose the Slack message for a Docverse organization that
        templatebot cannot create projects in.

        Whether the organization is missing, unreachable, or templatebot
        lacks the admin role, the user hears the same thing: it is a setup
        problem that only operators can fix. The operator alert carries the
        details.
        """
        return self._format_setup_problem_message(
            text=(
                f"The `{metadata.template_name}` template publishes its "
                f"documentation in the `{error.org}` organization on "
                "Docverse, but templatebot can't create projects there."
            ),
            metadata=metadata,
            modal_values=modal_values,
        )

    def _format_setup_problem_message(
        self,
        *,
        text: str,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
    ) -> tuple[str, list[SlackBlock]]:
        """Compose the Slack message for a failure in templatebot's own
        setup, found before anything was created.

        Parameters
        ----------
        text
            What went wrong, in plain terms. It is the message's text and
            the start of its detail.
        metadata
            The modal's private metadata.
        modal_values
            The values the user submitted, handed back for a retry once the
            setup is fixed.
        """
        noun = "file" if metadata.type == "file" else "project"
        detail = (
            f"{text}\n\nNo {noun} was created. This is a setup problem for "
            "the templatebot operators, not something you can fix. "
            f"{self._operator_follow_up()}"
            "\n\nHere are the values you submitted, so you can paste them "
            "back in once it's fixed:"
        )
        return text, [
            SlackSectionBlock(text=SlackMrkdwnTextObject(text=detail)),
            *self._submitted_values_blocks(modal_values),
        ]

    def _format_partial_creation_message(
        self,
        *,
        error: ProjectCreationError,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
    ) -> tuple[str, list[SlackBlock]]:
        """Compose the Slack message for a creation that failed after its
        GitHub repository was created.

        Unlike every other failure message, this one cannot say that nothing
        was created. It names the failed step in plain terms and lists what
        already exists, which is not removed, and then anything the failed
        step may have created. Since a new attempt would start a second
        project alongside the first, the user is asked to wait for the
        operators rather than try again, and the submitted values are handed
        back in case they are asked to.
        """
        text = (
            "I couldn't finish creating your project from the "
            f"`{metadata.template_name}` template."
        )
        resources = _format_resource_list(
            self._describe_created_resources(error.created)
        )
        possible_resources = self._describe_possible_resources(error.may_exist)
        may_exist = (
            "\n\nI also asked for the following, but couldn't confirm "
            "whether it was created, so it may exist too:\n\n"
            f"{_format_resource_list(possible_resources)}"
            if possible_resources
            else ""
        )
        detail = (
            f"{text}\n\nSomething went wrong while {error.step.description}. "
            "By then, part of your project had already been created, and it "
            f"hasn't been removed:\n\n{resources}{may_exist}\n\n"
            f"{self._operator_follow_up()} It's best not to try again until "
            "it's been sorted out."
            "\n\nHere are the values you submitted, in case you're asked to "
            "try again:"
        )
        return text, [
            SlackSectionBlock(text=SlackMrkdwnTextObject(text=detail)),
            *self._submitted_values_blocks(modal_values),
        ]

    def _describe_created_resources(
        self, created: CreatedResources
    ) -> list[tuple[str, str]]:
        """Describe each resource a failed creation left behind.

        Both the user's message and the operator alert list the resources
        this way, so the two always agree on what exists.

        Parameters
        ----------
        created
            What the creation had created when it failed.

        Returns
        -------
        list of tuple of str
            A heading and a description for each resource, starting with the
            GitHub repository.
        """
        resources = [("Repository", created.github_repo_url)]
        if created.gafaelfawr_project_id is not None:
            gafaelfawr_project = (
                f"ID `{created.gafaelfawr_project_id}`, bot user "
                f"`{created.gafaelfawr_username}`"
            )
            resources.append(("Gafaelfawr GitHub project", gafaelfawr_project))
        if created.docverse_slug is not None:
            docverse_project = _describe_docverse_project(
                org=created.docverse_org, slug=created.docverse_slug
            )
            if created.docverse_published_url is not None:
                docverse_project += (
                    f", published at {created.docverse_published_url}"
                )
            resources.append(("Docverse project", docverse_project))
        if created.ltd_product_slug is not None:
            resources.append(
                ("LSST the Docs product", f"`{created.ltd_product_slug}`")
            )
        return resources

    def _describe_possible_resources(
        self, may_exist: PossibleResources
    ) -> list[tuple[str, str]]:
        """Describe each resource a failed creation may have left behind.

        Like `_describe_created_resources`, this serves both the user's
        message and the operator alert, which list these resources apart
        from the created ones.

        Parameters
        ----------
        may_exist
            What the failed step may have created.

        Returns
        -------
        list of tuple of str
            A heading and a description for each resource that may exist,
            with the same headings as the created resources.
        """
        resources = []
        if may_exist.gafaelfawr_username is not None:
            resources.append(
                (
                    "Gafaelfawr GitHub project",
                    f"bot user `{may_exist.gafaelfawr_username}`",
                )
            )
        if may_exist.docverse_slug is not None:
            resources.append(
                (
                    "Docverse project",
                    _describe_docverse_project(
                        org=may_exist.docverse_org,
                        slug=may_exist.docverse_slug,
                    ),
                )
            )
        if may_exist.ltd_product_slug is not None:
            resources.append(
                ("LSST the Docs product", f"`{may_exist.ltd_product_slug}`")
            )
        return resources

    async def _report_docverse_slug_taken(
        self,
        *,
        error: DocverseSlugTakenError,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
        user_id: str,
    ) -> None:
        """Tell the user their document's name is already in use in
        Docverse.

        Nothing is broken, so this is logged as a warning, without an
        operator alert.

        Parameters
        ----------
        error
            The preflight failure, carrying the organization and slug.
        metadata
            The modal's private metadata, carrying the template name and the
            Slack message that triggered it.
        modal_values
            The values the user submitted, echoed back so they can be pasted
            into a retry.
        user_id
            The Slack ID of the user whose submission was stopped.
        """
        self._logger.warning(
            "docverse_slug_taken",
            template=metadata.template_name,
            template_type=metadata.type,
            channel=metadata.trigger_channel_id,
            message_ts=metadata.trigger_message_ts,
            user=user_id,
            docverse_org=error.org,
            docverse_slug=error.slug,
            docverse_project_deleted=error.deleted,
        )
        await self._report_to_user(
            message=partial(
                self._format_docverse_slug_taken_message,
                error=error,
                metadata=metadata,
                modal_values=modal_values,
            ),
            metadata=metadata,
        )

    def _format_docverse_slug_taken_message(
        self,
        *,
        error: DocverseSlugTakenError,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
    ) -> tuple[str, list[SlackBlock]]:
        """Compose the Slack message for a document name the user chose that
        is already in use in Docverse.

        A soft-deleted project still holds its name, which would puzzle a
        user who can't find it, so the message explains that case.
        """
        noun = "file" if metadata.type == "file" else "project"
        text = (
            f"The document name `{error.slug}` is already in use in Docverse."
        )
        if error.deleted:
            holder = (
                f"A project named `{error.slug}` in the `{error.org}` "
                "organization was deleted, but Docverse never reuses a "
                "project's name."
            )
        else:
            holder = (
                f"There is already a project named `{error.slug}` in the "
                f"`{error.org}` organization."
            )
        detail = (
            f"{text}\n\n{holder} No {noun} was created. Try again with a "
            "different name.\n\nHere are the values you submitted, so you "
            "can paste them back in when you try again:"
        )
        return text, [
            SlackSectionBlock(text=SlackMrkdwnTextObject(text=detail)),
            *self._submitted_values_blocks(modal_values),
        ]

    async def _report_unusable_docs_project(
        self,
        *,
        error: UnusableDocsProjectError,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
        user_id: str,
    ) -> None:
        """Tell the user the repository name or title they chose can't be
        used for the project's documentation, and why.

        Nothing is broken, so this is logged as a warning, without an
        operator alert.

        Parameters
        ----------
        error
            The preflight failure, carrying the project and every rule its
            repository name or title breaks.
        metadata
            The modal's private metadata, carrying the template name and the
            Slack message that triggered it.
        modal_values
            The values the user submitted, echoed back so they can be pasted
            into a retry.
        user_id
            The Slack ID of the user whose submission was stopped.
        """
        self._logger.warning(
            "docs_project_unusable",
            template=metadata.template_name,
            template_type=metadata.type,
            channel=metadata.trigger_channel_id,
            message_ts=metadata.trigger_message_ts,
            user=user_id,
            github_repo=f"{error.github_owner}/{error.project.slug}",
            unusable_fields=sorted(field.value for field in error.fields),
            error=str(error),
        )
        await self._report_to_user(
            message=partial(
                self._format_unusable_docs_project_message,
                error=error,
                metadata=metadata,
                modal_values=modal_values,
            ),
            metadata=metadata,
        )

    def _format_unusable_docs_project_message(
        self,
        *,
        error: UnusableDocsProjectError,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
    ) -> tuple[str, list[SlackBlock]]:
        """Compose the Slack message for a repository name or title the user
        chose that can't be used for the project's documentation.

        The message names what can't be used and gives each rule it breaks,
        so the user's next choice can keep to all of them.
        """
        noun = "file" if metadata.type == "file" else "project"
        name = f"the repository name `{_shorten(error.project.slug)}`"
        if DocsProjectField.title not in error.fields:
            subject, retry = name, "name"
        elif DocsProjectField.repository_name not in error.fields:
            subject, retry = "the title you entered", "title"
        else:
            subject = f"{name} and the title you entered"
            retry = "name and title"
        text = f"{subject[0].upper()}{subject[1:]} can't be used."
        detail = (
            f"{text}\n\n{self._list_docs_project_problems(error)}\n\n"
            f"No {noun} was created. Try again with a different {retry}."
            "\n\nHere are the values you submitted, so you can paste them "
            "back in when you try again:"
        )
        return text, [
            SlackSectionBlock(text=SlackMrkdwnTextObject(text=detail)),
            *self._submitted_values_blocks(modal_values),
        ]

    def _format_assigned_name_unusable_message(
        self,
        *,
        error: UnusableDocsProjectError,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
    ) -> tuple[str, list[SlackBlock]]:
        """Compose the Slack message for a repository name an auto-numbered
        template assigned that can't be used for the project's
        documentation.

        The user didn't choose the name and can't change it, so the message
        says the template has to be fixed first, and hands the submitted
        values back for then.
        """
        noun = "file" if metadata.type == "file" else "project"
        text = (
            f"The `{metadata.template_name}` template named your repository "
            f"`{_shorten(error.project.slug)}`, but that name can't be used."
        )
        detail = (
            f"{text}\n\n{self._list_docs_project_problems(error)}\n\n"
            f"No {noun} was created. The template chooses this name, not "
            "you, so trying again won't help until the template is fixed. "
            f"{self._operator_follow_up()}"
            "\n\nHere are the values you submitted, so you can paste them "
            "back in once the template is fixed:"
        )
        return text, [
            SlackSectionBlock(text=SlackMrkdwnTextObject(text=detail)),
            *self._submitted_values_blocks(modal_values),
        ]

    def _list_docs_project_problems(
        self, error: UnusableDocsProjectError
    ) -> str:
        """List each rule that a project's repository name or title breaks,
        as a bullet.
        """
        return "\n".join(f"• {problem.reason}" for problem in error.problems)

    async def _report_github_repo_name_taken(
        self,
        *,
        error: GitHubRepoNameConflictError,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
        user_id: str,
    ) -> None:
        """Tell the user the repository name they chose already exists on
        GitHub.

        Nothing is broken, so this is logged as a warning, without an
        operator alert.

        Parameters
        ----------
        error
            GitHub's refusal, carrying the owner and the name.
        metadata
            The modal's private metadata, carrying the template name and the
            Slack message that triggered it.
        modal_values
            The values the user submitted, echoed back so they can be pasted
            into a retry.
        user_id
            The Slack ID of the user whose submission was stopped.
        """
        self._logger.warning(
            "github_repo_name_taken",
            template=metadata.template_name,
            template_type=metadata.type,
            channel=metadata.trigger_channel_id,
            message_ts=metadata.trigger_message_ts,
            user=user_id,
            github_repo=f"{error.owner}/{error.name}",
        )
        await self._report_to_user(
            message=partial(
                self._format_github_repo_name_taken_message,
                error=error,
                metadata=metadata,
                modal_values=modal_values,
            ),
            metadata=metadata,
        )

    def _format_github_repo_name_taken_message(
        self,
        *,
        error: GitHubRepoNameConflictError,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
    ) -> tuple[str, list[SlackBlock]]:
        """Compose the Slack message for a repository name the user chose
        that already exists on GitHub.
        """
        noun = "file" if metadata.type == "file" else "project"
        text = (
            f"The repository name `{error.name}` already exists in the "
            f"`{error.owner}` GitHub organization."
        )
        detail = (
            f"{text}\n\nNo {noun} was created. Try again with a different "
            "name.\n\nHere are the values you submitted, so you can paste "
            "them back in when you try again:"
        )
        return text, [
            SlackSectionBlock(text=SlackMrkdwnTextObject(text=detail)),
            *self._submitted_values_blocks(modal_values),
        ]

    def _format_no_free_serial_number_message(
        self,
        *,
        error: NoFreeSerialNumberError,
        metadata: TemplateVariablesModalMetadata,
        modal_values: dict[str, str],
    ) -> tuple[str, list[SlackBlock]]:
        """Compose the Slack message for an auto-numbered document whose
        every serial number tried was taken.

        The message names the repositories that were tried and where each
        name was already taken, on GitHub or in Docverse, so the user can see
        the numbers were taken rather than lost, and hands the submitted
        values back for a retry.
        """
        noun = "file" if metadata.type == "file" else "project"
        text = "I couldn't find a free document number for your new document."
        taken = "\n".join(
            f"• `{skip.repository_name}`: {self._describe_skip_holder(skip)}"
            for skip in error.skipped
        )
        detail = (
            f"{text}\n\nI tried {_code_list(list(error.repository_names))}, "
            f"but each name was already taken:\n\n{taken}\n\n"
            f"No {noun} was created. {self._operator_follow_up()}"
            "\n\nHere are the values you submitted, so you can paste them "
            "back in when you try again:"
        )
        return text, [
            SlackSectionBlock(text=SlackMrkdwnTextObject(text=detail)),
            *self._submitted_values_blocks(modal_values),
        ]

    def _describe_skip_holder(self, skip: SkippedSerialNumber) -> str:
        """Say, in plain terms for the user, what already has the name of a
        skipped serial number.
        """
        error = skip.error
        if isinstance(error, GitHubRepoNameConflictError):
            return (
                f"a repository in the `{error.owner}` GitHub organization "
                "already has this name"
            )
        holder = "a deleted project" if error.deleted else "a project"
        return (
            f"{holder} in the `{error.org}` organization on Docverse already "
            "has this name"
        )

    def _operator_follow_up(self) -> str:
        """Tell the user who will fix a problem only an operator can fix.

        It only claims operators were notified when an alert webhook is
        configured; otherwise it asks the user to report the problem.
        """
        if self._slack_alert_client is not None:
            return "The templatebot operators have been notified."
        return "Please report it in #dm-square so it can be fixed."

    def _format_operator_alert(
        self,
        *,
        error: Exception,
        metadata: TemplateVariablesModalMetadata,
        user_id: str,
    ) -> SlackMessage:
        """Compose the operator alert for an abandoned creation.

        The alert names the request precisely enough to recreate it by hand:
        which template, in which channel, for which user. The exception is
        reported by type and message, matching the marker log; the traceback
        stays in the application logs, where it cannot leak into a Slack
        channel. A Gafaelfawr or Docverse error also gets the service's
        error type as a field of its own.

        For a `ProjectCreationError` the alert also names the failed step
        and gives a field to each resource that already exists, and to each
        resource that may exist, marked as such, so an operator can finish
        or clean up the project by hand; the exception is the failed step's
        own error. Each of the four kinds of resource gets one field at
        most, since it is either created or may exist, so with the four
        fields naming the request, the failed step and the service's error
        type, the alert never has more than the 10 fields Slack allows.
        """
        noun = "file" if metadata.type == "file" else "project"
        message = (
            f"Abandoned {noun} creation from the "
            f"`{metadata.template_name}` template."
        )
        fields = self._alert_fields(metadata=metadata, user_id=user_id)
        cause = error
        if isinstance(error, ProjectCreationError):
            cause = error.cause
            message += (
                f" It failed while {error.step.description}, after the "
                "resources below were created. They were not removed."
            )
            fields.append(
                SlackTextField(
                    heading="Failed step", text=error.step.description
                )
            )
            fields.extend(
                SlackTextField(heading=heading, text=text)
                for heading, text in self._describe_created_resources(
                    error.created
                )
            )
            possible_resources = self._describe_possible_resources(
                error.may_exist
            )
            if possible_resources:
                message += (
                    " Those marked (may exist) were requested but not "
                    "confirmed, and may have been created too: check for "
                    "them."
                )
            fields.extend(
                SlackTextField(heading=f"{heading} (may exist)", text=text)
                for heading, text in possible_resources
            )
        if isinstance(cause, NoFreeSerialNumberError):
            fields.append(
                SlackTextField(
                    heading="Serial numbers tried",
                    text="\n".join(
                        f"{skip.formatted_number}: {skip.summary}"
                        for skip in cause.skipped
                    ),
                )
            )
        service_error = _service_error_type(cause)
        if service_error is not None:
            service, error_type = service_error
            fields.append(
                SlackTextField(
                    heading=f"{service} error type", text=error_type
                )
            )
        return SlackMessage(
            message=message,
            fields=fields,
            blocks=[
                SlackCodeBlock(
                    heading="Exception",
                    code=f"{type(cause).__name__}: {cause!s}",
                )
            ],
        )

    def _alert_fields(
        self,
        *,
        metadata: TemplateVariablesModalMetadata,
        user_id: str,
    ) -> list[SlackBaseField]:
        """Name the request an operator alert is about, as every operator
        alert about a submission does.
        """
        return request_alert_fields(
            template_name=metadata.template_name,
            template_type=metadata.type,
            channel_id=metadata.trigger_channel_id,
            user_id=user_id,
        )

    async def _report_to_user(
        self,
        *,
        message: UserMessageFormatter,
        metadata: TemplateVariablesModalMetadata,
    ) -> None:
        """Build and deliver a failure report to the user, without ever
        raising.

        Every failure path through this seam writes the trigger message
        through here, exactly once, so the user is never shown two competing
        accounts of what happened. Each calls it last, after its marker log
        and any operator alert, and the message is built here rather than by
        the caller, so that nothing that goes wrong with the user's message
        can come before the operator's record of the failure.

        A failure to build the message is logged as an error, and the user
        gets a short fallback message instead (see `_build_user_message`).
        Slack failures delivering it are handled by `_deliver_to_user`, and
        anything else that goes wrong is logged as an error too. All of them
        are swallowed, so that the caller re-raises the original error, or
        returns, exactly as it would have.

        Parameters
        ----------
        message
            Builds the text and blocks of the message.
        metadata
            The modal's private metadata, carrying the template name and the
            Slack message that triggered it.
        """
        try:
            text, blocks = self._build_user_message(
                message=message, metadata=metadata
            )
            await self._deliver_to_user(
                text=text, blocks=blocks, metadata=metadata
            )
        except Exception:
            self._logger.exception(
                "slack_failure_report_error",
                template=metadata.template_name,
                template_type=metadata.type,
                channel=metadata.trigger_channel_id,
                message_ts=metadata.trigger_message_ts,
            )

    def _build_user_message(
        self,
        *,
        message: UserMessageFormatter,
        metadata: TemplateVariablesModalMetadata,
    ) -> tuple[str, list[SlackBlock]]:
        """Build a failure report for the user, falling back to a generic
        one if that fails.

        A message that can't be built is a bug, which is logged as an error
        with its traceback. The user still hears that something went wrong,
        rather than being left with "I'm creating your new project..."
        """
        try:
            return message()
        except Exception:
            self._logger.exception(
                "slack_failure_report_format_failed",
                template=metadata.template_name,
                template_type=metadata.type,
                channel=metadata.trigger_channel_id,
                message_ts=metadata.trigger_message_ts,
            )
            return self._format_fallback_message(metadata=metadata)

    def _format_fallback_message(
        self, *, metadata: TemplateVariablesModalMetadata
    ) -> tuple[str, list[SlackBlock]]:
        """Compose the Slack message for a failure whose own message could
        not be built.

        It stands in for the message of any failure path, including one that
        left a repository behind, so it says nothing about what was or
        wasn't created, and asks the user to check before trying again.
        """
        noun = "file" if metadata.type == "file" else "project"
        text = (
            f"Sorry, something went wrong creating your {noun} from the "
            f"`{metadata.template_name}` template."
        )
        detail = (
            f"{text}\n\nI couldn't put together the details of what went "
            "wrong. Please ask in #dm-square before you try again."
        )
        return text, [
            SlackSectionBlock(text=SlackMrkdwnTextObject(text=detail))
        ]

    async def _deliver_to_user(
        self,
        *,
        text: str,
        blocks: list[SlackBlock],
        metadata: TemplateVariablesModalMetadata,
    ) -> None:
        """Deliver a failure report to the user.

        The trigger message is updated in place when there is one. If that
        ``chat.update`` fails even after the client's retries — the exact
        failure mode that made this reporting necessary in the first place —
        the report is posted as a new message in the same channel instead.
        Both Slack failures are logged and swallowed so that the caller
        re-raises the original error rather than this one.
        """
        channel_id = metadata.trigger_channel_id
        if channel_id is None:
            # Nowhere to report: the modal was opened without a trigger
            # message, so the marker log is all the operator gets.
            return

        if metadata.trigger_message_ts is not None:
            try:
                await self._slack_client.update_message(
                    message_update_request=SlackChatUpdateMessageRequest(
                        channel=channel_id,
                        ts=metadata.trigger_message_ts,
                        text=text,
                        blocks=blocks,
                    )
                )
            except (HTTPError, SlackApiError) as e:
                self._logger.warning(
                    "slack_failure_report_update_failed",
                    slack_method="chat.update",
                    channel=channel_id,
                    message_ts=metadata.trigger_message_ts,
                    error=str(e),
                    error_type=type(e).__name__,
                )
            else:
                return

        try:
            await self._slack_client.send_chat_post_message(
                message_request=SlackChatPostMessageRequest(
                    channel=channel_id,
                    text=text,
                    blocks=blocks,
                )
            )
        except (HTTPError, SlackApiError) as e:
            self._logger.warning(
                "slack_failure_report_failed",
                slack_method="chat.postMessage",
                channel=channel_id,
                error=str(e),
                error_type=type(e).__name__,
            )

    def _format_failure_message(
        self,
        *,
        error: Exception,
        metadata: TemplateVariablesModalMetadata,
    ) -> tuple[str, list[SlackBlock]]:
        """Compose the Slack message reporting an abandoned creation."""
        noun = "file" if metadata.type == "file" else "project"
        text = (
            f"Sorry, something went wrong creating your {noun} from the "
            f"`{metadata.template_name}` template."
        )
        detail = (
            f"{text}\n\nThe error was `{type(error).__name__}`. Nothing was "
            "created, and your submission wasn't saved, so please try again. "
            "If it keeps happening, report it in #dm-square."
        )
        blocks: list[SlackBlock] = [
            SlackSectionBlock(text=SlackMrkdwnTextObject(text=detail))
        ]
        return text, blocks
