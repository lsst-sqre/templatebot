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
    "organization_json",
    "organization_summary_json",
    "project_json",
]

REPERTOIRE_URL = "https://roundtable.example.org/repertoire"
"""Base URL of the mocked Repertoire discovery service."""

DOCVERSE_API_URL = "https://roundtable.example.org/docverse/api"
"""Base URL of the Docverse API, as the mocked discovery reports it."""


def mock_discovery(
    httpx2_mock: respx.MockRouter,
    *,
    docverse: bool = True,
    gafaelfawr: bool = True,
) -> None:
    """Mock Repertoire service discovery at `REPERTOIRE_URL`.

    Parameters
    ----------
    httpx2_mock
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
        httpx2_mock,
        {"services": {"internal": internal}},
        base_url=REPERTOIRE_URL,
    )


def organization_json(*, org: str) -> dict[str, Any]:
    """Build the body of a Docverse organization resource.

    Parameters
    ----------
    org
        The organization's slug.
    """
    org_url = f"{DOCVERSE_API_URL}/orgs/{org}"
    timestamp = "2026-12-04T12:00:00Z"
    return {
        "self_url": org_url,
        "dashboard_template_url": f"{org_url}/dashboard-template",
        "keeper_sync_url": f"{org_url}/keeper-sync",
        "id": "1w01-nw5r-173e-0r",
        "slug": org,
        "title": "Rubin Observatory",
        "base_domain": "lsst.io",
        "url_scheme": "subdomain",
        "root_path_prefix": "/",
        "slug_rewrite_rules": None,
        "lifecycle_rules": None,
        "default_edition_config": None,
        "edition_autocreation": None,
        "purgatory_retention": 2592000,
        "publishing_store": None,
        "staging_store": None,
        "cdn_service": None,
        "dns_service": None,
        "date_created": timestamp,
        "date_updated": timestamp,
    }


def organization_summary_json(*, org: str, role: str) -> dict[str, Any]:
    """Build an entry of Docverse's ``GET /orgs`` listing.

    Parameters
    ----------
    org
        The organization's slug.
    role
        The caller's effective role in the organization: ``reader``,
        ``uploader`` or ``admin``.
    """
    return {
        "self_url": f"{DOCVERSE_API_URL}/orgs/{org}",
        "id": "1w01-nw5r-173e-0r",
        "slug": org,
        "title": f"The {org} organization",
        "role": role,
    }


def project_json(
    *,
    org: str,
    slug: str,
    title: str,
    owner: str,
    published_url: str | None,
    tracking_mode: str = "git_ref",
    deleted: bool = False,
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
    deleted
        Whether the project is soft-deleted. A soft-deleted project has a
        deletion date and, its editions deleted with it, no default
        edition.
    """
    project_url = f"{DOCVERSE_API_URL}/orgs/{org}/projects/{slug}"
    edition_url = f"{project_url}/editions/__main"
    timestamp = "2026-12-04T12:00:00Z"
    project: dict[str, Any] = {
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
        "date_deleted": None,
    }
    if deleted:
        project["default_edition"] = None
        project["date_deleted"] = timestamp
    return project
