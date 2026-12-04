"""Parts shared by the operator alerts about template submissions."""

from __future__ import annotations

from safir.slack.blockkit import SlackBaseField, SlackTextField

__all__ = ["request_alert_fields"]


def request_alert_fields(
    *,
    template_name: str,
    template_type: str,
    channel_id: str | None,
    user_id: str,
) -> list[SlackBaseField]:
    """Name the template submission an operator alert is about.

    Every operator alert about a submission identifies it the same way,
    whatever it reports, so the alert channel stays skimmable.

    Parameters
    ----------
    template_name
        The name of the submitted template.
    template_type
        The kind of template: ``file`` or ``project``.
    channel_id
        The Slack channel the submission was triggered from, if known.
    user_id
        The Slack ID of the user who submitted the template.

    Returns
    -------
    list of safir.slack.blockkit.SlackBaseField
        The alert fields naming the template, its type, the channel and the
        user.
    """
    return [
        SlackTextField(heading="Template", text=template_name),
        SlackTextField(heading="Type", text=template_type),
        SlackTextField(heading="Channel", text=channel_id or "unknown"),
        SlackTextField(heading="User", text=user_id),
    ]
