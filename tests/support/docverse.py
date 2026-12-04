"""Mocks of Repertoire service discovery and the Docverse API."""

from __future__ import annotations

from typing import Any

import respx
from rubin.repertoire import register_mock_discovery

from .gafaelfawr import GAFAELFAWR_API_URL, GAFAELFAWR_URL

__all__ = [
    "DOCVERSE_API_URL",
    "REPERTOIRE_URL",
    "mock_discovery",
    "project_json",
]

REPERTOIRE_URL = "https://roundtable.example.org/repertoire"
"""Base URL of the mocked Repertoire discovery service."""

DOCVERSE_API_URL = "https://roundtable.example.org/docverse/api"
"""Base URL of the Docverse API, as the mocked discovery reports it."""


def mock_discovery(
    respx_mock: respx.MockRouter,
    *,
    docverse: bool = True,
    gafaelfawr: bool = True,
) -> None:
    """Mock Repertoire service discovery at `REPERTOIRE_URL`.

    Parameters
    ----------
    respx_mock
        The respx router.
    docverse
        Whether discovery lists the internal ``docverse`` service, at
        `DOCVERSE_API_URL`.
    gafaelfawr
        Whether discovery lists version ``v1`` of the internal
        ``gafaelfawr`` service, at
        `~tests.support.gafaelfawr.GAFAELFAWR_API_URL`. Without it, the
        ``gafaelfawr`` service is still listed, but with no ``v1``.
    """
    internal: dict[str, Any] = {
        "gafaelfawr": {
            "url": GAFAELFAWR_URL,
            "versions": (
                {"v1": {"url": GAFAELFAWR_API_URL}} if gafaelfawr else {}
            ),
        }
    }
    if docverse:
        internal["docverse"] = {"url": DOCVERSE_API_URL}
    register_mock_discovery(
        respx_mock,
        {"services": {"internal": internal}},
        base_url=REPERTOIRE_URL,
    )


def project_json(
    *,
    org: str,
    slug: str,
    title: str,
    owner: str,
    published_url: str | None,
    tracking_mode: str = "git_ref",
) -> dict[str, Any]:
    """Build the body of a Docverse project resource.

    Parameters
    ----------
    org
        The organization's slug.
    slug
        The project's slug, which is also its GitHub repository name.
    title
        The project's title.
    owner
        The owner of the project's GitHub repository.
    published_url
        The published URL of the project's default edition.
    tracking_mode
        The tracking mode of the project's default edition.
    """
    project_url = f"{DOCVERSE_API_URL}/orgs/{org}/projects/{slug}"
    edition_url = f"{project_url}/editions/__main"
    timestamp = "2026-12-04T12:00:00Z"
    return {
        "self_url": project_url,
        "org_url": f"{DOCVERSE_API_URL}/orgs/{org}",
        "editions_url": f"{project_url}/editions",
        "builds_url": f"{project_url}/builds",
        "dashboard_template_url": f"{project_url}/dashboard-template",
        "id": "1w01-nw5r-173e-35",
        "slug": slug,
        "title": title,
        "source_url": f"https://github.com/{owner}/{slug}",
        "github": {
            "owner": owner,
            "repo": slug,
            "installation_status": "not_installed",
        },
        "default_edition": {
            "self_url": edition_url,
            "project_url": project_url,
            "published_url": published_url,
            "history_url": f"{edition_url}/history",
            "rollback_url": f"{edition_url}/rollback",
            "slug": "__main",
            "title": "Main",
            "kind": "main",
            "tracking_mode": tracking_mode,
            "lifecycle_exempt": True,
            "date_created": timestamp,
            "date_updated": timestamp,
        },
        "date_created": timestamp,
        "date_updated": timestamp,
    }
