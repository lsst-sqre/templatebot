"""Templatebot's own annotation in a template's ``templatekit.yaml``.

A template declares how templatebot should treat it in a top-level
``templatebot:`` block of its ``templatekit.yaml``. Only templatebot reads
this block: templatekit accepts unknown top-level keys but drops them from
``template.config``, so the block is read from the raw YAML file here.

Today the block only carries the documentation platform a project is
registered with, either Docverse:

.. code-block:: yaml

   templatebot:
     docs:
       platform: docverse
       docverse:
         org: rubin
         github_project_template: technote
         tracking_mode: git_ref  # optional

where ``org`` is a Docverse organization slug and ``tracking_mode`` is one
of the Docverse tracking modes that work without tracking parameters, or LSST
the Docs (LTD Keeper):

.. code-block:: yaml

   templatebot:
     docs:
       platform: ltd
       ltd:
         main_mode: git_refs  # or lsst_doc

This module is the single place that decides a template's documentation
platform, including the legacy name rules for templates without an
annotation.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Literal

import yaml
from docverse.models import TrackingMode
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)
from templatekit.repo import BaseTemplate

__all__ = [
    "DocsSettings",
    "DocverseDocsSettings",
    "LtdDocsSettings",
    "TemplateAnnotationError",
    "load_docs_settings",
]


class TemplateAnnotationError(Exception):
    """Raised when a template's ``templatebot`` annotation is invalid.

    An unknown platform, a missing platform block, or an unknown or mistyped
    key are all bugs in the template rather than in the values a user
    submitted, so retrying the same request cannot succeed.

    Parameters
    ----------
    template_name
        The name of the template with the invalid annotation.
    detail
        What is wrong with the annotation. It is part of this error's
        message, so an operator alert shows it.
    """

    def __init__(self, *, template_name: str, detail: str) -> None:
        self.template_name = template_name
        super().__init__(
            f"The {template_name} template has an invalid templatebot "
            f"annotation in templatekit.yaml: {detail}"
        )


class _AnnotationModel(BaseModel):
    """Base for the annotation models: unknown keys are errors, so a typo in
    a template is reported rather than silently ignored.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)


class LtdDocsSettings(_AnnotationModel):
    """Registration with LSST the Docs (LTD Keeper)."""

    main_mode: Literal["git_refs", "lsst_doc"]
    """The tracking mode of the product's main edition.

    ``git_refs`` tracks the ``main`` branch; ``lsst_doc`` tracks the latest
    semantic version tag of a change-controlled document.
    """


_ORG_SLUG_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]*[a-z0-9]")
"""Docverse's rule for an organization slug, apart from its maximum length."""

_ORG_SLUG_MAX_LENGTH = 64
"""The longest organization slug Docverse accepts."""

_PARAMETERLESS_TRACKING_MODES = frozenset(
    {
        TrackingMode.git_ref,
        TrackingMode.lsst_doc,
        TrackingMode.eups_major_release,
        TrackingMode.eups_weekly_release,
        TrackingMode.eups_daily_release,
        TrackingMode.eups_release,
        TrackingMode.semver_release,
    }
)
"""The Docverse tracking modes that work without tracking parameters.

Templatebot sends a tracking mode without tracking parameters, so only these
modes can be annotated. Docverse tracks ``main`` for ``git_ref`` when no
parameters are given. It is an allow list, so that a tracking mode a later
Docverse release adds is rejected until it is known to work without
parameters.
"""


class DocverseDocsSettings(_AnnotationModel):
    """Registration with Docverse."""

    org: str
    """The slug of the Docverse organization the project belongs to.

    It must be a Docverse organization slug: 2 to 64 lowercase letters,
    digits and hyphens, starting and ending with a letter or digit. The
    client puts it in Docverse URL paths as is, so this rule keeps it from
    pointing requests at another path.
    """

    github_project_template: str = Field(min_length=1)
    """The Gafaelfawr GitHub project template the repository is provisioned
    from, which grants its upload workflow access to Docverse.
    """

    tracking_mode: TrackingMode | None = None
    """The tracking mode of the project's default edition, one of the
    Docverse tracking modes that work without tracking parameters:
    ``git_ref`` (tracking ``main``), ``lsst_doc``, ``eups_major_release``,
    ``eups_weekly_release``, ``eups_daily_release``, ``eups_release`` or
    ``semver_release``.

    Templatebot sends no tracking parameters, so ``semver_major``,
    ``semver_minor`` and ``alternate_git_ref`` are rejected. When omitted,
    the organization's default edition configuration applies.
    """

    @field_validator("org")
    @classmethod
    def _validate_org(cls, v: str) -> str:
        if (
            len(v) > _ORG_SLUG_MAX_LENGTH
            or _ORG_SLUG_PATTERN.fullmatch(v) is None
        ):
            raise ValueError(
                f"{v!r} is not a Docverse organization slug, which must be"
                f" 2 to {_ORG_SLUG_MAX_LENGTH} lowercase letters, digits"
                " and hyphens, starting and ending with a letter or digit"
            )
        return v

    @field_validator("tracking_mode")
    @classmethod
    def _validate_tracking_mode(
        cls, v: TrackingMode | None
    ) -> TrackingMode | None:
        if v is not None and v not in _PARAMETERLESS_TRACKING_MODES:
            accepted = ", ".join(
                m.value
                for m in TrackingMode
                if m in _PARAMETERLESS_TRACKING_MODES
            )
            raise ValueError(
                f"the tracking mode {v.value} needs tracking parameters,"
                " which templatebot does not send; use one of the modes that"
                f" work without them: {accepted}"
            )
        return v


class LtdDocsAnnotation(_AnnotationModel):
    """The ``docs`` block of a template that registers with LTD Keeper."""

    platform: Literal["ltd"]

    ltd: LtdDocsSettings


class DocverseDocsAnnotation(_AnnotationModel):
    """The ``docs`` block of a template that registers with Docverse."""

    platform: Literal["docverse"]

    docverse: DocverseDocsSettings


class TemplatebotAnnotation(_AnnotationModel):
    """The top-level ``templatebot:`` block of a ``templatekit.yaml``."""

    docs: (
        Annotated[
            LtdDocsAnnotation | DocverseDocsAnnotation,
            Field(discriminator="platform"),
        ]
        | None
    ) = None
    """Where the project's documentation is registered.

    The ``platform`` key picks the platform, and the block of the same name
    holds its settings. Without a ``docs`` block the legacy name rules
    apply.
    """


type DocsSettings = LtdDocsSettings | DocverseDocsSettings
"""The resolved documentation registration for a template."""


def load_docs_settings(template: BaseTemplate) -> DocsSettings | None:
    """Resolve where a template's projects register their documentation.

    Parameters
    ----------
    template
        The template, whose ``templatekit.yaml`` may carry a ``templatebot``
        annotation.

    Returns
    -------
    DocsSettings or None
        The settings for the platform the template's projects are registered
        with, or `None` if they get no documentation registration.

    Raises
    ------
    TemplateAnnotationError
        Raised if the template has a ``templatebot`` block that is not a
        valid annotation.

    Notes
    -----
    A template without a ``templatebot.docs`` annotation keeps the rules
    templatebot used before the annotation existed, so that unannotated
    templates and older git refs of the templates repository keep working:
    ``technote_*`` templates register with LTD Keeper in ``git_refs`` mode,
    ``latex_lsstdoc`` and ``test_report`` in ``lsst_doc`` mode, and every
    other template gets no documentation registration.
    """
    data = yaml.safe_load(
        Path(template.templatekit_yaml_path).read_text(encoding="utf-8")
    )
    try:
        annotation = TemplatebotAnnotation.model_validate(
            data.get("templatebot", {})
        )
    except ValidationError as e:
        raise TemplateAnnotationError(
            template_name=template.name, detail=str(e)
        ) from e
    match annotation.docs:
        case LtdDocsAnnotation(ltd=settings):
            return settings
        case DocverseDocsAnnotation(docverse=settings):
            return settings
        case None:
            return _legacy_docs_settings(template.name)


def _legacy_docs_settings(template_name: str) -> DocsSettings | None:
    """Resolve the documentation registration of an unannotated template
    from its name, as templatebot did before the annotation existed.
    """
    if template_name.startswith("technote_"):
        return LtdDocsSettings(main_mode="git_refs")
    if template_name in ("latex_lsstdoc", "test_report"):
        return LtdDocsSettings(main_mode="lsst_doc")
    return None
