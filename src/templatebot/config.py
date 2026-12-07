"""Application settings."""

from __future__ import annotations

import ssl
from enum import StrEnum
from pathlib import Path

from pydantic import DirectoryPath, Field, FilePath, HttpUrl, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from safir.logging import LogLevel, Profile

__all__ = ["Config", "config"]


class KafkaSecurityProtocol(StrEnum):
    """Kafka security protocols understood by aiokafka."""

    PLAINTEXT = "PLAINTEXT"
    """Plain-text connection."""

    SSL = "SSL"
    """TLS-encrypted connection."""


class KafkaSaslMechanism(StrEnum):
    """Kafka SASL mechanisms understood by aiokafka."""

    PLAIN = "PLAIN"
    """Plain-text SASL mechanism."""

    SCRAM_SHA_256 = "SCRAM-SHA-256"
    """SCRAM-SHA-256 SASL mechanism."""

    SCRAM_SHA_512 = "SCRAM-SHA-512"
    """SCRAM-SHA-512 SASL mechanism."""


class KafkaConnectionSettings(BaseSettings):
    """Settings for connecting to Kafka."""

    bootstrap_servers: str = Field(
        ...,
        title="Kafka bootstrap servers",
        description=(
            "A comma-separated list of Kafka brokers to connect to. "
            "This should be a list of hostnames or IP addresses, "
            "each optionally followed by a port number, separated by "
            "commas. "
            "For example: `kafka-1:9092,kafka-2:9092,kafka-3:9092`."
        ),
    )

    security_protocol: KafkaSecurityProtocol = Field(
        KafkaSecurityProtocol.PLAINTEXT,
        description="The security protocol to use when connecting to Kafka.",
    )

    cert_temp_dir: DirectoryPath | None = Field(
        None,
        description=(
            "Temporary writable directory for concatenating certificates."
        ),
    )

    cluster_ca_path: FilePath | None = Field(
        None,
        title="Path to CA certificate file",
        description=(
            "The path to the CA certificate file to use for verifying the "
            "broker's certificate. "
            "This is only needed if the broker's certificate is not signed "
            "by a CA trusted by the operating system."
        ),
    )

    client_ca_path: FilePath | None = Field(
        None,
        title="Path to client CA certificate file",
        description=(
            "The path to the client CA certificate file to use for "
            "authentication. "
            "This is only needed when the client certificate needs to be"
            "concatenated with the client CA certificate, which is common"
            "for Strimzi installations."
        ),
    )

    client_cert_path: FilePath | None = Field(
        None,
        title="Path to client certificate file",
        description=(
            "The path to the client certificate file to use for "
            "authentication. "
            "This is only needed if the broker is configured to require "
            "SSL client authentication."
        ),
    )

    client_key_path: FilePath | None = Field(
        None,
        title="Path to client key file",
        description=(
            "The path to the client key file to use for authentication. "
            "This is only needed if the broker is configured to require "
            "SSL client authentication."
        ),
    )

    client_key_password: SecretStr | None = Field(
        None,
        title="Password for client key file",
        description=(
            "The password to use for decrypting the client key file. "
            "This is only needed if the client key file is encrypted."
        ),
    )

    sasl_mechanism: KafkaSaslMechanism | None = Field(
        KafkaSaslMechanism.PLAIN,
        title="SASL mechanism",
        description=(
            "The SASL mechanism to use for authentication. "
            "This is only needed if SASL authentication is enabled."
        ),
    )

    sasl_username: str | None = Field(
        None,
        title="SASL username",
        description=(
            "The username to use for SASL authentication. "
            "This is only needed if SASL authentication is enabled."
        ),
    )

    sasl_password: SecretStr | None = Field(
        None,
        title="SASL password",
        description=(
            "The password to use for SASL authentication. "
            "This is only needed if SASL authentication is enabled."
        ),
    )

    model_config = SettingsConfigDict(
        env_prefix="KAFKA_", case_sensitive=False
    )

    @property
    def ssl_context(self) -> ssl.SSLContext | None:
        """An SSL context for connecting to Kafka with aiokafka, if the
        Kafka connection is configured to use SSL.
        """
        if (
            self.security_protocol != KafkaSecurityProtocol.SSL
            or self.cluster_ca_path is None
            or self.client_cert_path is None
            or self.client_key_path is None
        ):
            return None

        client_cert_path = Path(self.client_cert_path)

        if self.client_ca_path is not None:
            # Need to contatenate the client cert and CA certificates. This is
            # typical for Strimzi-based Kafka clusters.
            if self.cert_temp_dir is None:
                raise RuntimeError(
                    "KAFKIT_KAFKA_CERT_TEMP_DIR must be set when "
                    "a client CA certificate is provided."
                )
            client_ca = Path(self.client_ca_path).read_text()
            client_cert = Path(self.client_cert_path).read_text()
            sep = "" if client_ca.endswith("\n") else "\n"
            new_client_cert = sep.join([client_cert, client_ca])
            new_client_cert_path = Path(self.cert_temp_dir) / "client.crt"
            new_client_cert_path.write_text(new_client_cert)
            client_cert_path = Path(new_client_cert_path)

        # Create an SSL context on the basis that we're the client
        # authenticating the server (the Kafka broker).
        ssl_context = ssl.create_default_context(
            purpose=ssl.Purpose.SERVER_AUTH, cafile=str(self.cluster_ca_path)
        )
        # Add the certificates that the Kafka broker uses to authenticate us.
        ssl_context.load_cert_chain(
            certfile=str(client_cert_path), keyfile=str(self.client_key_path)
        )

        return ssl_context


class Config(BaseSettings):
    """Configuration for templatebot."""

    name: str = Field("templatebot", title="Name of application")

    path_prefix: str = Field(
        "/templatebot", title="URL prefix for application"
    )

    profile: Profile = Field(
        Profile.development, title="Application logging profile"
    )

    log_level: LogLevel = Field(
        LogLevel.INFO, title="Log level of the application's logger"
    )

    http_timeout: float = Field(
        30.0,
        title="HTTP timeout (seconds)",
        description=(
            "Timeout, in seconds, applied to every outbound request made "
            "with the shared HTTP client (Slack, GitHub, LSST the Docs, "
            "Repertoire, Gafaelfawr, and Docverse). "
            "The connection phase of a request uses its own fixed timeout; "
            "see `templatebot.factory.CONNECT_TIMEOUT`."
        ),
    )

    kafka: KafkaConnectionSettings = Field(
        default_factory=KafkaConnectionSettings,
        title="Kafka connection configuration.",
    )

    ltd_username: str = Field(
        ...,
        description="The username for the LSST the Docs API.",
    )

    ltd_password: SecretStr = Field(
        ...,
        description="The password for the LSST the Docs API user.",
    )

    github_app_id: int = Field(
        ...,
        description=(
            "The GitHub App ID, as determined by GitHub when setting up a "
            "GitHub App."
        ),
    )

    github_app_private_key: SecretStr = Field(
        ..., description="The GitHub app private key."
    )

    github_username: str = Field(
        "squarebot[bot]",
        description=(
            "Username, used as the name for GitHub commits "
            "the email address if `commit_email` is not set "
            "case, must be the same as the login attribute in the GitHub"
            "users API."
        ),
    )

    slack_token: SecretStr = Field(title="Slack bot token")

    slack_app_id: str = Field(title="Slack app ID")

    slack_alert_webhook: SecretStr | None = Field(
        None,
        title="Slack alert webhook URL",
        description=(
            "URL of a Slack incoming webhook used to alert operators about "
            "terminal failures, such as a project creation that was "
            "abandoned partway. When unset, operator alerting is disabled "
            "and those failures are only recorded in the logs."
        ),
    )

    gafaelfawr_token: SecretStr | None = Field(
        None,
        title="Gafaelfawr token",
        description=(
            "Gafaelfawr token templatebot uses as a bearer token for the "
            "Gafaelfawr GitHub project API and the Docverse API. It needs "
            "the `admin:github-oidc-provision` scope to provision GitHub "
            "projects, and access to Docverse. Docverse registration also "
            "needs the `REPERTOIRE_BASE_URL` environment variable for "
            "service discovery. When either is unset, templatebot runs "
            "normally but rejects templates that register their "
            "documentation with Docverse before creating anything."
        ),
    )

    template_repo_url: HttpUrl = Field(
        description="URL of the template repository"
    )

    template_repo_ref: str = Field(
        "main",
        title="Template repository Git ref",
        description=(
            "Git ref of the template repository that templatebot offers "
            "templates from. It takes a branch or tag name, not a commit "
            "SHA, since the repository is cloned with `git clone --branch`. "
            "Set it to a branch to try template changes in a deployment "
            "before they are merged to `main`."
        ),
    )

    template_cache_dir: Path = Field(
        description="Directory where template repositories are cloned.",
    )

    consumer_group_id: str = Field(
        "templatebot",
        title="Kafka consumer group ID",
        description=(
            "Each Kafka subscriber has a unique consumer group ID, which "
            "uses this configuration as a prefix."
        ),
    )

    app_mention_topic: str = Field(
        "squarebot.app.mention",
        title="app_mention Kafka topic",
        description="Kafka topic name for `app_mention` Slack events.",
    )

    message_im_topic: str = Field(
        "squarebot.message.im",
        title="message.im Kafka topic",
        description=(
            "Kafka topic name for `message.im` Slack events (direct message "
            " channels)."
        ),
    )

    block_actions_topic: str = Field(
        "squarebot.block-actions",
        description=(
            "Kafka topic name for Slack block actions interaction Slack events"
        ),
    )

    view_submission_topic: str = Field(
        "squarebot.view-submission",
        description=(
            "Kafka topic name for Slack view submission interaction "
            "Slack events"
        ),
    )

    model_config = SettingsConfigDict(
        env_prefix="TEMPLATEBOT_", case_sensitive=False
    )


config = Config()
"""Configuration for templatebot."""
