"""Tests for the application configuration."""

from __future__ import annotations

import pytest

from templatebot.config import Config


def test_http_timeout_default() -> None:
    assert Config().http_timeout == 30.0


def test_http_timeout_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEMPLATEBOT_HTTP_TIMEOUT", "45.5")
    assert Config().http_timeout == 45.5


def test_slack_alert_webhook_default() -> None:
    assert Config().slack_alert_webhook is None


def test_slack_alert_webhook_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "TEMPLATEBOT_SLACK_ALERT_WEBHOOK", "https://example.com/hook"
    )
    webhook = Config().slack_alert_webhook
    assert webhook is not None
    assert webhook.get_secret_value() == "https://example.com/hook"


def test_gafaelfawr_token_default() -> None:
    """Docverse registration is optional, so the token is too."""
    assert Config().gafaelfawr_token is None


def test_gafaelfawr_token_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEMPLATEBOT_GAFAELFAWR_TOKEN", "gt-secret")
    token = Config().gafaelfawr_token
    assert token is not None
    assert token.get_secret_value() == "gt-secret"


def test_template_repo_ref_default() -> None:
    assert Config().template_repo_ref == "main"


def test_template_repo_ref_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEMPLATEBOT_TEMPLATE_REPO_REF", "tickets/DM-57374")
    assert Config().template_repo_ref == "tickets/DM-57374"
