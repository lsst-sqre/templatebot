"""Test helpers for the templates repository."""

from __future__ import annotations

from pathlib import Path

import pytest
from templatekit.repo import Repo

from templatebot.config import config

__all__ = [
    "CONFIGURED_TEMPLATE_REPO_REF",
    "TEMPLATES_DIR",
    "TEMPLATE_REPO_REFS",
    "RecordingRepoManager",
    "configure_template_repo_ref",
]

TEMPLATES_DIR = Path(__file__).parent.parent / "data" / "templates"
"""The test templates repository."""

CONFIGURED_TEMPLATE_REPO_REF = "tickets/DM-57374"
"""A templates repository branch other than ``main`` to configure."""

TEMPLATE_REPO_REFS = [
    pytest.param(None, "main", id="default-ref"),
    pytest.param(
        CONFIGURED_TEMPLATE_REPO_REF,
        CONFIGURED_TEMPLATE_REPO_REF,
        id="configured-ref",
    ),
]
"""Parameters for `configure_template_repo_ref`: the ref to configure, or
`None` to leave the setting at its default, and the ref templatebot is
expected to read the templates from.
"""


def configure_template_repo_ref(
    monkeypatch: pytest.MonkeyPatch, ref: str | None
) -> None:
    """Configure the templates repository Git ref, unless ``ref`` is `None`.

    The services read `~templatebot.config.Config.template_repo_ref` from
    the process-wide configuration, which is loaded before any test runs,
    so this sets the attribute rather than the environment variable.
    """
    if ref is not None:
        monkeypatch.setattr(config, "template_repo_ref", ref)


class RecordingRepoManager:
    """Stand-in for `~templatebot.storage.repo.RepoManager` that serves the
    test templates repository at any Git ref, recording the refs asked for.
    """

    def __init__(self) -> None:
        self.gitrefs: list[str] = []

    def get_repo(self, gitref: str) -> Repo:
        self.gitrefs.append(gitref)
        return Repo(str(TEMPLATES_DIR))
