"""Tests for the templatebot annotation in a template's templatekit.yaml."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from docverse.models import TrackingMode
from templatekit.repo import ProjectTemplate

from templatebot.templateannotation import (
    DocverseDocsSettings,
    LtdDocsSettings,
    TemplateAnnotationError,
    load_docs_settings,
)

TEMPLATES_DIR = Path(__file__).parent / "data" / "templates"


def make_template(
    tmp_path: Path, *, name: str, annotation: str | None = None
) -> ProjectTemplate:
    """Copy a plain project template under a new name, optionally appending a
    top-level ``templatebot:`` block to its templatekit.yaml.

    The template's name is its directory name, which is what the legacy name
    rules look at.
    """
    template_dir = tmp_path / name
    shutil.copytree(
        TEMPLATES_DIR / "project_templates" / "safir_fastapi_app", template_dir
    )
    if annotation is not None:
        templatekit_yaml = template_dir / "templatekit.yaml"
        templatekit_yaml.write_text(
            templatekit_yaml.read_text() + "\n" + annotation
        )
    return ProjectTemplate(str(template_dir))


def test_ltd_annotation(tmp_path: Path) -> None:
    """An ``ltd`` block resolves to LTD Keeper settings with its main mode."""
    template = make_template(
        tmp_path,
        name="some_document",
        annotation=(
            "templatebot:\n"
            "  docs:\n"
            "    platform: ltd\n"
            "    ltd:\n"
            "      main_mode: lsst_doc\n"
        ),
    )

    assert load_docs_settings(template) == LtdDocsSettings(
        main_mode="lsst_doc"
    )


def test_docverse_annotation(tmp_path: Path) -> None:
    """A ``docverse`` block resolves to Docverse settings, carrying the
    organization, the Gafaelfawr project template and the tracking mode.
    """
    template = make_template(
        tmp_path,
        name="some_document",
        annotation=(
            "templatebot:\n"
            "  docs:\n"
            "    platform: docverse\n"
            "    docverse:\n"
            "      org: rubin\n"
            "      github_project_template: technote\n"
            "      tracking_mode: git_ref\n"
        ),
    )

    assert load_docs_settings(template) == DocverseDocsSettings(
        org="rubin",
        github_project_template="technote",
        tracking_mode=TrackingMode.git_ref,
    )


def test_docverse_tracking_mode_is_optional(tmp_path: Path) -> None:
    """Without ``tracking_mode`` the organization's default edition
    configuration applies, so the setting resolves to `None`.
    """
    template = make_template(
        tmp_path,
        name="some_document",
        annotation=(
            "templatebot:\n"
            "  docs:\n"
            "    platform: docverse\n"
            "    docverse:\n"
            "      org: rubin\n"
            "      github_project_template: technote\n"
        ),
    )

    settings = load_docs_settings(template)

    assert isinstance(settings, DocverseDocsSettings)
    assert settings.tracking_mode is None


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("technote_rst", LtdDocsSettings(main_mode="git_refs")),
        ("technote_md", LtdDocsSettings(main_mode="git_refs")),
        ("technote_aastex", LtdDocsSettings(main_mode="git_refs")),
        ("latex_lsstdoc", LtdDocsSettings(main_mode="lsst_doc")),
        ("test_report", LtdDocsSettings(main_mode="lsst_doc")),
        ("safir_fastapi_app", None),
        ("stack_package", None),
    ],
)
def test_unannotated_template_falls_back_to_name_rules(
    tmp_path: Path, name: str, expected: LtdDocsSettings | None
) -> None:
    """Without an annotation the legacy name rules apply: ``technote_*``
    registers with LTD Keeper in ``git_refs`` mode, ``latex_lsstdoc`` and
    ``test_report`` in ``lsst_doc`` mode, and nothing else is registered.
    """
    template = make_template(tmp_path, name=name)

    assert load_docs_settings(template) == expected


def test_templatebot_block_without_docs_falls_back(tmp_path: Path) -> None:
    """A ``templatebot`` block with no ``docs`` key still leaves the decision
    to the legacy name rules.
    """
    template = make_template(
        tmp_path, name="technote_rst", annotation="templatebot: {}\n"
    )

    assert load_docs_settings(template) == LtdDocsSettings(
        main_mode="git_refs"
    )


def test_annotation_overrides_name_rules(tmp_path: Path) -> None:
    """An annotation is the template's own declaration, so it wins over the
    name rule a ``technote_*`` template would otherwise get.
    """
    template = make_template(
        tmp_path,
        name="technote_rst",
        annotation=(
            "templatebot:\n"
            "  docs:\n"
            "    platform: docverse\n"
            "    docverse:\n"
            "      org: rubin\n"
            "      github_project_template: technote\n"
        ),
    )

    assert isinstance(load_docs_settings(template), DocverseDocsSettings)


INVALID_ANNOTATIONS = [
    pytest.param(
        "templatebot:\n  docs:\n    platform: hugo\n    hugo: {}\n",
        id="unknown-platform",
    ),
    pytest.param(
        "templatebot:\n  docs:\n    ltd:\n      main_mode: git_refs\n",
        id="missing-platform",
    ),
    pytest.param(
        "templatebot:\n  docs:\n    platform: ltd\n",
        id="missing-ltd-block",
    ),
    pytest.param(
        "templatebot:\n  docs:\n    platform: docverse\n",
        id="missing-docverse-block",
    ),
    pytest.param(
        (
            "templatebot:\n"
            "  docs:\n"
            "    platform: ltd\n"
            "    docverse:\n"
            "      org: rubin\n"
            "      github_project_template: technote\n"
        ),
        id="block-for-the-other-platform",
    ),
    pytest.param(
        (
            "templatebot:\n"
            "  docs:\n"
            "    platform: ltd\n"
            "    ltd:\n"
            "      main_mode: git_refs\n"
            "      mainmode: lsst_doc\n"
        ),
        id="misspelled-key",
    ),
    pytest.param(
        (
            "templatebot:\n"
            "  doc:\n"
            "    platform: ltd\n"
            "    ltd:\n"
            "      main_mode: git_refs\n"
        ),
        id="unknown-top-level-key",
    ),
    pytest.param(
        (
            "templatebot:\n"
            "  docs:\n"
            "    platform: ltd\n"
            "    ltd:\n"
            "      main_mode: git_ref\n"
        ),
        id="unknown-ltd-main-mode",
    ),
    pytest.param(
        (
            "templatebot:\n"
            "  docs:\n"
            "    platform: docverse\n"
            "    docverse:\n"
            "      org: 42\n"
            "      github_project_template: technote\n"
        ),
        id="mistyped-org",
    ),
    pytest.param(
        (
            "templatebot:\n"
            "  docs:\n"
            "    platform: docverse\n"
            "    docverse:\n"
            "      github_project_template: technote\n"
        ),
        id="missing-org",
    ),
    pytest.param(
        (
            "templatebot:\n"
            "  docs:\n"
            "    platform: docverse\n"
            "    docverse:\n"
            "      org: rubin\n"
            "      github_project_template: technote\n"
            "      tracking_mode: main\n"
        ),
        id="unknown-docverse-tracking-mode",
    ),
    pytest.param("templatebot: docverse\n", id="not-a-mapping"),
    pytest.param("templatebot:\n", id="empty-block"),
]


@pytest.mark.parametrize("annotation", INVALID_ANNOTATIONS)
def test_invalid_annotation_raises(tmp_path: Path, annotation: str) -> None:
    """An invalid ``templatebot`` block is a typed error naming the template,
    rather than a silent fallback to the name rules.
    """
    template = make_template(
        tmp_path, name="technote_rst", annotation=annotation
    )

    with pytest.raises(TemplateAnnotationError) as exc_info:
        load_docs_settings(template)

    assert exc_info.value.template_name == "technote_rst"
    assert "technote_rst" in str(exc_info.value)
    assert "templatebot" in str(exc_info.value)


def docverse_annotation(
    *, org: str = "rubin", tracking_mode: str | None = None
) -> str:
    """Build a ``platform: docverse`` annotation with the given organization
    and, optionally, tracking mode.

    The organization is written as a JSON string, which YAML reads verbatim,
    so values with slashes, query strings or newlines reach the model as
    given.
    """
    annotation = (
        "templatebot:\n"
        "  docs:\n"
        "    platform: docverse\n"
        "    docverse:\n"
        f"      org: {json.dumps(org)}\n"
        "      github_project_template: technote\n"
    )
    if tracking_mode is not None:
        annotation += f"      tracking_mode: {tracking_mode}\n"
    return annotation


@pytest.mark.parametrize(
    "org",
    [
        pytest.param("rubin/projects", id="slash"),
        pytest.param("rubin/projects?x=", id="query-string"),
        pytest.param("rubin/", id="trailing-slash"),
        pytest.param("Rubin", id="upper-case"),
        pytest.param("-rubin", id="leading-hyphen"),
        pytest.param("rubin-", id="trailing-hyphen"),
        pytest.param("r", id="one-character"),
        pytest.param("r" * 65, id="65-characters"),
        pytest.param("rubin\n", id="trailing-newline"),
    ],
)
def test_docverse_org_must_be_an_organization_slug(
    tmp_path: Path, org: str
) -> None:
    """``docverse.org`` goes into Docverse URL paths unescaped, so a value
    that isn't a Docverse organization slug is rejected before anything is
    created, with a detail naming the key and the slug rule.
    """
    template = make_template(
        tmp_path, name="some_document", annotation=docverse_annotation(org=org)
    )

    with pytest.raises(TemplateAnnotationError) as exc_info:
        load_docs_settings(template)

    message = str(exc_info.value)
    assert "docverse.org\n" in message
    assert "Docverse organization slug" in message
    assert "2 to 64" in message


@pytest.mark.parametrize(
    "org",
    [
        pytest.param("rubin", id="word"),
        pytest.param("rubin-observatory", id="hyphenated"),
        pytest.param("r2", id="two-characters"),
        pytest.param("r" * 64, id="64-characters"),
    ],
)
def test_docverse_org_accepts_organization_slugs(
    tmp_path: Path, org: str
) -> None:
    """A Docverse organization slug is accepted as ``docverse.org``."""
    template = make_template(
        tmp_path, name="some_document", annotation=docverse_annotation(org=org)
    )

    settings = load_docs_settings(template)

    assert isinstance(settings, DocverseDocsSettings)
    assert settings.org == org


@pytest.mark.parametrize(
    "tracking_mode",
    [
        TrackingMode.git_ref,
        TrackingMode.lsst_doc,
        TrackingMode.eups_major_release,
        TrackingMode.eups_weekly_release,
        TrackingMode.eups_daily_release,
        TrackingMode.eups_release,
        TrackingMode.semver_release,
    ],
)
def test_docverse_parameterless_tracking_modes_are_accepted(
    tmp_path: Path, tracking_mode: TrackingMode
) -> None:
    """Every tracking mode that works without tracking parameters can be
    annotated.
    """
    template = make_template(
        tmp_path,
        name="some_document",
        annotation=docverse_annotation(tracking_mode=tracking_mode.value),
    )

    settings = load_docs_settings(template)

    assert isinstance(settings, DocverseDocsSettings)
    assert settings.tracking_mode == tracking_mode


@pytest.mark.parametrize(
    "tracking_mode",
    [
        TrackingMode.semver_major,
        TrackingMode.semver_minor,
        TrackingMode.alternate_git_ref,
    ],
)
def test_docverse_tracking_modes_needing_parameters_are_rejected(
    tmp_path: Path, tracking_mode: TrackingMode
) -> None:
    """Templatebot sends no tracking parameters, and the annotation can't
    give any, so a tracking mode that needs them is rejected before anything
    is created, with a detail naming the key and the mode.
    """
    template = make_template(
        tmp_path,
        name="some_document",
        annotation=docverse_annotation(tracking_mode=tracking_mode.value),
    )

    with pytest.raises(TemplateAnnotationError) as exc_info:
        load_docs_settings(template)

    message = str(exc_info.value)
    assert "docverse.tracking_mode\n" in message
    assert f"{tracking_mode.value} needs tracking parameters" in message
