# Change log

<!-- scriv-insert-here -->

<a id='changelog-0.7.4'></a>
## 0.7.4 (2026-12-08)

### Other changes

- Templatebot now uses [HTTPX2](https://pydantic.dev/docs/httpx2/get-started/) instead of HTTPX for its requests to Slack, GitHub, LSST the Docs, and the Ook author service, following Safir 16.0.0, which switched all of its interfaces to HTTPX2 because HTTPX is no longer publicly maintained. Safir 16.0.0 or later is now required. The retry helper and the Slack status-update paths now catch the HTTPX2 exception classes, which are unrelated to the HTTPX ones. The API of the HTTP client is otherwise unchanged, but there are a few differences that operators may notice: HTTPX2 verifies TLS certificates against the operating system's trust store rather than the certifi bundle, its loggers are named `httpx2` and `httpcore2` rather than `httpx` and `httpcore`, and its default `User-Agent` is `python-httpx2`.
- Update pinned dependencies, including Safir 16.0.0, FastAPI 0.165.2, faststream 0.7.9, faststream-fastapi 1.5.0, aiokafka 0.15.0, gidgethub 6.0.1, Uvicorn 0.56.0, and uv 0.13.13.

<a id='changelog-0.7.3'></a>
## 0.7.3 (2026-12-07)

### Bug fixes

- Creating a project from the `latex_lsstdoc` template works again. Since [lsst/templates](https://github.com/lsst/templates) replaced the template's free-text handle field with a "Document series" menu and a serial number field, every creation failed with `KeyError: 'handle'` before anything was created, because templatebot still read the handle from the submitted values. Templatebot now names the repository and the LSST the Docs product from the series and serial number, and the template derives the handle from them when it is rendered. A serial number that is not all digits, such as `RDO-171` or `171 draft`, stops the creation before anything is created; surrounding whitespace is ignored.

<a id='changelog-0.7.2'></a>
## 0.7.2 (2026-11-19)

### Other changes

- Update pinned dependencies, including FastAPI 0.165, faststream 0.7.8, faststream-fastapi 1.4.0, gidgethub 6.0, Safir 15.2.3, Pydantic 2.14, and uv 0.13.9. Ruff is updated to 0.17 in both the lint dependency group and the pre-commit configuration.

<a id='changelog-0.7.1'></a>
## 0.7.1 (2026-10-21)

### Other changes

- Update certifi to 2026.10.19 and uv to 0.13.4 ([GHSA-6q48-6c7w-9gw2](https://github.com/advisories/GHSA-6q48-6c7w-9gw2), [GHSA-hq85-5cpj-mr62](https://github.com/advisories/GHSA-hq85-5cpj-mr62)). Earlier versions of both trust the `emSign ECC Root CA - G3` root certificate, whose intermediate CAs have compromised private keys. uv is updated in the Dockerfile, CI, and pre-commit configuration as well as `uv.lock`. The rebuilt image also picks up Debian's `ca-certificates` security update ([DSA-6572-1](https://security-tracker.debian.org/tracker/DSA-6572-1)), which removes the same root from the system trust store.
- Include the Dependabot security updates for PyJWT 2.15.0.

<a id='changelog-0.7.0'></a>
## 0.7.0 (2026-09-28)

### New features

- New projects created from the `technote_epjconf` template (EPJ Web of Conferences LaTeX technotes) now include the [lsst-texmf](https://github.com/lsst/lsst-texmf) submodule, like the other LaTeX templates.

### Bug fixes

- New projects created from the `technote_adasstex` template now include the [lsst-texmf](https://github.com/lsst/lsst-texmf) submodule that their Makefile expects. The template was missing from the list of LaTeX templates, which instead listed `technote_latex` twice.

### Other changes

- Update to faststream 0.7.5 and faststream-fastapi 1.3.1. Kafka consumers now learn which message they are handling from a broker middleware, `MessageContextMiddleware`, instead of from `faststream_fastapi.Context("message")`. faststream 0.7.5 scopes per-message context inside a `ContextRepoComposition` that faststream-fastapi's application-level `ContextRepo` cannot see, so that `Context()` resolved to nothing and every consumer failed with `AttributeError: 'EmptyPlaceholder' object has no attribute 'raw_message'`. faststream-fastapi 1.3.1 also now starts the broker inside the application lifespan rather than around it, so nothing in Templatebot's startup may rely on a connected broker (nothing did).
- Update to faststream 0.7.6. That release gives `KafkaBroker` a broker-config type argument that faststream-fastapi 1.3.1's `FastStreamAPI` signature does not accept yet, so the `FastStreamAPI(...)` call in `templatebot.main` now carries a documented `# type: ignore[arg-type,unused-ignore]`. This is a type-checking accommodation only; there is no change in behavior.

<a id='changelog-0.6.1'></a>
## 0.6.1 (2026-09-08)

### Bug fixes

- A technote submission naming an author ID that isn't in lsst-texmf's `etc/authordb.yaml` now shows the user how to fix it instead of a generic "Sorry, something went wrong" message. The trigger message is replaced, exactly once, with the author ID that wasn't found, a link to the author list spreadsheet, a link to open a pull request against `etc/authordb.yaml`, and a copy of the values that were submitted. Operators get a soft alert naming the author ID rather than an abandoned-creation incident, and the event is logged at warning level as `author_id_not_found`.
- An author database that can't be reached at all now gets its own message, asking the user to try again later and handing back the values they submitted, rather than sending them off to check an author ID that is probably fine. Operators still get the full abandoned-creation alert for this case, since an outage is a real incident.

### Other changes

- Author lookups against Ook now retry transient failures — 5xx responses, connection errors, and timeouts — before giving up, so a brief hiccup no longer costs a user their submission.

<a id='changelog-0.6.0'></a>
## 0.6.0 (2026-08-18)

### New features

- Optionally alert operators in Slack when a creation is abandoned, so the failure is a push signal rather than something to notice in the logs. Set `TEMPLATEBOT_SLACK_ALERT_WEBHOOK` to a Slack incoming webhook URL and each abandoned creation posts a message naming the template, the type, the channel, the user, and the exception — enough to recreate the request by hand. Alerting is off when the variable is unset, and Safir's `SlackWebhookClient` logs and swallows its own errors, so an alert can never become a second failure on the failure path.

### Bug fixes

- Stop dropping project and file creation requests when an outbound Slack call fails. A slow `chat.update` raised an uncaught `httpx.ReadTimeout` out of the very first statement of `TemplateService.create_project_from_template`, discarding a user's technote request with no repository, no error message, and no Kafka redelivery. Four changes close that hole:

   - Retry transient failures on Slack Web API calls. `SlackWebApiClient.post_json` and `SlackWebApiClient.get` now route their requests through a new `templatebot.storage.retry.retry_async` helper, which makes up to three attempts, treats connection failures, timeouts, 5xx responses, and 429 responses as transient, honors a `Retry-After` header, backs off exponentially with jitter, and logs each retry. httpx's own transport-level retries only cover connection errors, so a `ReadTimeout` waiting on a slow Slack response was previously fatal. Retries stay opt-in per call site: the GitHub and LSST the Docs clients create real side effects with their POSTs and deliberately do not use the helper.

   - Raise `templatebot.storage.slack.SlackApiError` when the Slack Web API rejects a call with `{"ok": false}`. Slack reports application-level failures on an HTTP 200, so `raise_for_status` never fires for them; `SlackWebApiClient.post_json` previously only logged the rejection and returned the payload, making a failed `chat.update` indistinguishable from a successful one, and `SlackWebApiClient.get` did not check `ok` at all. Both now raise, and the exception carries the Slack API method, Slack's error code, and the request payload as attributes for structured logging.

   - Stop cosmetic Slack status updates from discarding project creation. `TemplateService` now routes every `chat.update` progress message through a new `_post_status_update` helper that logs and swallows `httpx.HTTPError` and `SlackApiError`. GitHub, LSST the Docs, render, and push failures still fail the job as before.

   - Report abandoned project and file creation instead of dropping it silently. `SlackViewService` now wraps its dispatch to `TemplateService` in a `try`/`except` that logs a structured `project_creation_abandoned` event naming the template, channel, message timestamp, user, and exception type; tells the user in Slack with a `chat.update` on the trigger message, falling back to a new `chat.postMessage` in the same channel if that update fails after its retries; and then re-raises so FastStream still logs the traceback. Previously a failure anywhere inside `create_project_from_template` (a GitHub outage while assigning a technote serial, for instance) left the user with nothing at all.

### Other changes

- Include the repository URL in the `slack_status_update_failed` log event for the final "Your new project is ready!" summary. That update is the one swallowed failure that costs the user something, so the operator now has the URL to hand over.

- Record in `handlers/kafka.py` why the view-submission consumer keeps FastStream's default `ACK_FIRST` (at-most-once) acknowledgement. `create_project_from_template` is not idempotent, so a redelivery would claim a second technote serial through `_assign_technote_repo_serial` and could create a duplicate GitHub repository; the new `project_creation_abandoned` marker log is the operator's recovery path instead.

- Close Safir's `http_client_dependency` in the application lifespan. The operator alert client is templatebot's first user of that dependency, and its HTTP client is separate from the one held by the process context.

<a id='changelog-0.5.7'></a>
## 0.5.7 (2026-08-15)

### Bug fixes

- Make the shared HTTP client's timeout explicit and configurable. The client was constructed without a timeout, so httpx's 5 second default applied to every outbound call in the process — Slack, GitHub, and LSST the Docs alike — and a slow Slack API call could raise `httpx.ReadTimeout` in the middle of project creation. The total timeout is now 30 seconds by default and is configurable with `TEMPLATEBOT_HTTP_TIMEOUT`; connecting is bounded separately by a fixed 10 second `CONNECT_TIMEOUT`, so the environment variable is the single operator-facing knob. `LtdClient.get_token` no longer overrides the timeout with its own 10 second value.

<a id='changelog-0.5.6'></a>
## 0.5.6 (2026-08-13)

### Other changes

- Adopted [`faststream_fastapi`](https://faststream-community.github.io/faststream_fastapi/) in place of FastStream's now-deprecated built-in FastAPI plugin (`faststream.kafka.fastapi.KafkaRouter`). The Kafka subscribers now hang off a plain `KafkaBroker`, and `FastStreamAPI` wraps the FastAPI app to start/stop the broker around its lifespan. This also lifts the `fastapi<0.140` cap that was needed to work around the deprecated plugin.

<a id='changelog-0.5.5'></a>
## 0.5.5 (2026-08-04)

### Bug fixes

- Update `gitpython` to 3.1.58, resolving four high-severity advisories that applied to templatebot. The most directly relevant is [GHSA-94p4-4cq8-9g67](https://github.com/advisories/GHSA-94p4-4cq8-9g67) (CVSS 7.5), environment-variable exfiltration through a crafted URL passed to `Repo.create_remote()` / `Remote.add()`: templatebot reaches that call from `GitClone.add_remote()` in `templatebot.storage.gitclone` when it attaches an authenticated remote to a cloned repository, so the affected code path runs during ordinary project creation. Also fixed are [GHSA-r9mr-m37c-5fr3](https://github.com/advisories/GHSA-r9mr-m37c-5fr3) (git option guard bypass via single-character kwarg token smuggling), [GHSA-6p8h-3wgx-97gf](https://github.com/advisories/GHSA-6p8h-3wgx-97gf) (`--template` missing from the unsafe clone-option denylist, allowing arbitrary command execution through clone hooks), and [GHSA-fjr4-x663-mwxc](https://github.com/advisories/GHSA-fjr4-x663-mwxc) (arbitrary file overwrite via `git diff --output` argument injection).

### Other changes

- Update pinned dependencies and pre-commit hooks. Beyond the `gitpython` bump above, the notable moves are uv 0.11.29 to 0.12.1 — applied consistently across `.pre-commit-config.yaml`, the `Dockerfile`, and `UV_VERSION` in both CI workflows — together with websockets 16.1.1 to 17.0.1, uvicorn 0.51.0 to 0.52.1, testcontainers 4.14.2 to 4.15.0, and redis 8.0.1 to 8.1.0.

- Cap `fastapi` below 0.140, and keep it capped through this refresh. FastAPI 0.140.0 made `Dependant` a slotted dataclass, which breaks FastStream's FastAPI plugin because it sets extra attributes on `Dependant` instances (`AttributeError: 'Dependant' object has no attribute 'model' and no __dict__ for setting new attributes`). The upper bound stops `make update` from baking a broken FastAPI into `uv.lock`. Remove it once [ag2ai/faststream#2959](https://github.com/ag2ai/faststream/issues/2959) is fixed.

- Move the linting toolchain to ruff 0.16 (0.15.22 to 0.16.1). The vendored `ruff-shared.toml` is re-synced with the `lsst/templates` `fastapi_safir_app` template to add `CPY001` (`missing-copyright-notice`) to the ignore list, since ruff 0.16 stabilized that rule out of preview and it would otherwise fire on every source file. The `ruff` pin in the `lint` dependency group moves to `>=0.16,<0.17` to stay in sync with the `ruff-pre-commit` rev.

- Use [prek](https://github.com/j178/prek) in place of `pre-commit` to run the hooks, in the `lint` dependency group, the `Makefile`, the noxfile `lint` session, and CI. `.pre-commit-config.yaml` is unchanged — prek consumes it as-is — so the hook set and its revisions are the same. This also lets the `uv` pin move to the `dev` group while `scripts/update-uv-version.sh` (refreshed to the current `lsst/templates` version) continues to read the frozen uv version.

<a id='changelog-0.5.4'></a>
## 0.5.4 (2026-07-20)

### Other changes

- Update pinned dependencies and pre-commit hooks.

<a id='changelog-0.5.3'></a>
## 0.5.3 (2026-06-30)

### Bug fixes

- Updated dependencies with security fixes.

<a id='changelog-0.5.2'></a>
## 0.5.2 (2026-06-22)

### Other changes

- Require Python 3.14 (`requires-python >=3.14`), bumping `.python-version` and the PyPI classifiers to 3.14.
- Raise the runtime dependency floors to the current Squarebot archetype: `safir[redis]>=15`, `fastapi>=0.137.0`, `uvicorn[standard]>=0.38.0`, `pydantic>=2.12.0`, and `pydantic-settings>=2.11.0`. The `cookiecutter<2.2` pin (matching the lsst/templates repo) and the other template-rendering dependency constraints are unchanged, and `uv.lock` is regenerated on Python 3.14.

- Re-align `noxfile.py` to the current Squarebot archetype: add the macOS Colima testcontainers helpers (`_setup_testcontainers_logging()` and `_setup_testcontainers_env()`) that derive `TESTCONTAINERS_HOST_OVERRIDE` from `colima ls -j`, so `nox -s test` works on macOS with Colima without manual environment exports. The `KafkaContainer` import now lives inside the sessions that use it, and a new `test-coverage` session runs the test suite followed by `coverage report` for CI to consume.

- Refresh pre-commit and ruff for Python 3.14: bump `pre-commit-hooks` to v6, pin `uv-pre-commit` to 0.11.21, pin `ruff-pre-commit` to v0.15.18, and target ruff at `py314` in `ruff-shared.toml`. `pre-commit-uv` is dropped from the `lint` dependency group because its uv-created hook venvs fail pre-commit's health check on Python 3.14; uv is added directly to the `lint` group instead so `scripts/update-uv-version.sh` can still resolve the frozen uv version. The two Kafka config enums move from `(str, Enum)` to `enum.StrEnum`. Under Python 3.14 (PEP 758) `ruff format` may drop the parentheses around multiple exception types without an `as` clause (e.g. `except (A, B):` becomes `except A, B:`), which is valid 3.14 syntax.

- Refresh the developer surface for the Python 3.14 / uv 0.11 workflow. The `Makefile` `help` text now reads "templatebot" (it previously read "Ook"), and adds `lint` / `typing` / `test` / `run` convenience targets that delegate to `uv run --only-group=…` (matching the Squarebot archetype). The `.devcontainer` base image moves to `mcr.microsoft.com/devcontainers/python:1-3.14-bookworm` with uv pinned to 0.11.21, kept COPY-free so the human and stoker-sandbox builds stay identical. `README.md`, `AGENTS.md`, and `CLAUDE.md` are updated to describe the modern stack, the new `make` targets, and the `test-coverage` nox session.

- Publish multi-platform Docker images for both `linux/amd64` and `linux/arm64`. The GitHub Actions build now uses the reusable `lsst-sqre/multiplatform-build-and-push` workflow.

<a id='changelog-0.5.1'></a>

## 0.5.1 (2025-07-10)

### Bug fixes

- Fix parsing of the `ror` field from the Ook `/authors/:id` API endpoint.

<a id='changelog-0.5.0'></a>

## 0.5.0 (2025-07-09)

### New features

- Added ability to create the [lsst-texmf](https://github.com/lsst/lsst-texmf) submodule in new LaTeX projects.

<a id='changelog-0.4.0'></a>

## 0.4.0 (2025-07-08)

### New features

- Author information is now retrieved from Ook's `/authors/` API, rather than directly through `authordb.yaml` in https://github.com/lsst/lsst-texmf.
- Improved Slack user feedback when they enter an incorrect author ID, including information on how to find or add an author, and a copy of their original submission for reference.

### Other changes

- Adopt uv.lock for managing dependencies, in conjunction with dependency groups. nox-uv allows us to run nox sessions with uv groups installed. The Docker image build also uses uv to install the project.

<a id='changelog-0.3.0'></a>

## 0.3.0 (2024-10-08)

### New features

- This is an all-new version of templatebot built for the modern Squarebot. It uses Faststream and FastAPI with Pydantic models for modelling the event payloads. Templatebot now also combines the previous templatebot with lsst-templatebot-aide to provide a single backend to handle project bootstrapping for Rubin Observatory projects.

## 0.2.0 (2021-12-01)

- Change PR for lsst-texmf to use main branches, not master.
- Update to GitHub Actions from Travis CI
- Modernize packaging to meet SQuaRE's current standards (tox, pre-commit, formatting with Black and isort, pip-tools compiled dependencies and multi-stage docker image build).

## 0.1.2 (2020-06-30)

- Improve messaging to the Slack user (always "at" the user).

## 0.1.1 (2020-06-15)

- Update aiokafka to 0.6.0.
  This should resolve the uncaught UnknownMemberId exception that was causing the templatebot Kafka consumer to drop its connection to the Kafka brokers.

- Update kafkit to 0.2.0b3.

- Updated testing stack to pytest 5.4.3 and pytest-flake8 to 1.0.6.

- Updated GitPython to 3.1.3 to resolve a floating dependency error related to the `gitdb.utils.compat` module.

- Updated templatekit to 0.4.1, matching the version used by [lsst/templates](https://github.com/lsst/templates). This change also allowed us to float the version of Click so that it would be set by cookiecutter/templatekit.

## 0.1.0 (2019-11-29)

This release focuses on improving the deployment with Kustomize, better configurability, and support for connecting to Kafka brokers through TLS.

- Templatebot can now be deployed through Kustomize. The base is located at `/manifests/base`. This means that you can incorporate this application into a specific Kustomize-based application (such as one deployed by Argo CD) with a URL such as `github.com/lsst-sqre/templatebot.git//manifests/base?ref=0.1.0`. There is a separate template for the Secret resource expected by the deployment at `/manifest/base/secret.template.yaml`.

- Topics names can now be configured directly. See the environment variables:

  - `TEMPLATEBOT_TOPIC_PRERENDER`
  - `TEMPLATEBOT_TOPIC_RENDERREADY`
  - `TEMPLATEBOT_TOPIC_POSTRENDER`
  - `SQRBOTJR_TOPIC_APP_MENTION`
  - `SQRBOTJR_TOPIC_MESSAGE_IM`
  - `SQRBOTJR_TOPIC_INTERACTION`

  This granular configuration allows you to consume production topics, but output development topics, for example.

- The old "staging version" configuration is now the `TEMPLATEBOT_SUBJECT_SUFFIX` environment variable. This configuration is used solely as a suffix on the fully-qualified name of a schema when determining its subject name at the Schema Registry. Previously it also impacted topic names. Use a subject suffix when trying out new Avro schemas to avoid polluting the production subject in the registry.

- Templatebot can now connect to Kafka brokers through SSL. Set the `KAFKA_PROTOCOL` environment variable to `SSL`. Then set these environment variables to the paths of specific TLS certificates and keys:

  - `KAFKA_CLUSTER_CA` (the Kafka cluster's CA certificate)
  - `KAFKA_CLIENT_CA` (Templatebot's client CA certificate)
  - `KAFKA_CLIENT_CERT` (Templatebot's client certificate)
  - `KAFKA_CLIENT_KEY` (Templatebot's client key)

- The consumer group IDs of the sqrbot-topic and templatebot-aide topic consumers can now be set independently with these environment variables:

  - `TEMPLATEBOT_SLACK_GROUP_ID`
  - `TEMPLATEBOT_EVENTS_GROUP_ID`

  It's a good idea to set these consumers to have different groups to avoid apparent race conditions when starting up.

- Individual features can be enabled or disabled:

  - `TEMPLATEBOT_ENABLE_SLACK_CONSUMER`: set to `"0"` to disable consuming events from sqrbot.
  - `TEMPLATEBOT_ENABLE_EVENTS_CONSUMER`: set to `"0"` to disable consuming events from templatebot-aide.
  - `TEMPLATEBOT_TOPIC_CONFIG`: set to `"0"` to disable configuring topics if they do not already exist.

## 0.0.8 (2019-11-04)

- Templatebot now responds to the user typing "help."

## 0.0.7 (2019-11-04)

- Templatebot now routinely checks if the template repository clone is up-to-date with the origin remote.
  These checks are done whenever the template repository is being accessed, for instance in the handlers that list templates, that present template dialogs in Slack, or in rendering a template.
  A template repository is only re-cloned if the local SHA does not match the SHA of the symbolic Git ref (branch or tag) on the origin.

## 0.0.6 (2019-10-14)

- Update templatekit to 0.3.0.

## 0.0.5 (2019-05-02)

- Templatebot now uses the `master` branch of https://github.com/lsst/templates by default.

- Templatebot now responds to `app_mention` Slack events. This means that you can be in a public channel and type `@sqrbot-jr create file`. Templatebot continues to monitor direct messages.

## 0.0.4 (2019-04-16)

This release builds out the ability for Templatebot to trigger pre- and post-rendering events to domain-specific helper applications. For LSST, this helper microservice is [lsst-templatebot-aide](https://github.com/lsst-sqre/lsst-templatebot-aide). The sequence of events is:

1. Templatebot receives the `sqrbot-interaction` event from Slack dialog closure for files or projects. For project templates, Templatebot emits a `templatebot-prerender` event that gets picked up by the `lsst-templatebot-aide` or equivalent external microservice.

2. The helper microservice provisions the repository on GitHub. This allows a helper to do specialized work to select and provision a GitHub repository. For example, to determine the serial number for a template's repository. The helper emits a `templatebot-render_ready` event.

3. Templatebot creates the first commit for the new repository based on the Cookiecutter template and then emits a `templatebot-postrender` event.

4. The helper application receives the `templatebot-postrender` event and does additional configuration, such as activating CI and documentation services.

This release also includes Kubernetes deployment manifests.

## 0.0.3 (2019-03-18)

This release focuses on refining the user experience of creating a file or project from Slack using the `templatekit.yaml` configuration files introduced in Templatekit 0.2.0.

- In the initial template selection menus, template names and groupings are derived from `templatekit.yaml` configurations. Templates are now better organized and better labeled!

- Fields in the dialog are driven by the `dialog_fields` field in `templatekit.yaml` configurations (Templatekit will still provide a default set of fields if none are set). These configurations, defined in Templatekit 0.2.0+ allow for exciting UI features like labels, placeholders, and hints. The schema validator in Templatekit ensures that labels aren't too long, and that there aren't too many dialog fields — this makes the dialog implementation in Templatebot much simpler.

  These configurations also introduce the concept of _preset menus_, which combine multiple cookiecutter variable presets into selection menu options. This feature lets us handle complicated templates, which many boolean or constrained option variables, within the five-field limit imposed by Slack dialogs.

- This release also includes a handler for project templates, though only as a proof-of-concept for showing that cookiecutter variables for complex templates like `stack_package` can be successfully captured.

## 0.0.2 (2019-03-12)

This release focuses on file template creation (`@sqrbot-jr create file`):

- A new `RepoManager` class manages clones of the template repository (a Git repo). The `RepoManager` caches clones by Git SHA and clones are immutable. What this means is that one handler can be rendering a template from the `master` branch while a new handler sees that `master` is updated and begins a new clone of `master`.

- The file template handler now populates the Slack dialog with actual fields from the template's `cookiecutter.json` file and renders the actual template with templatekit. The filename is also rendered from the cookiecutter context.

## 0.0.1 (2019-02-21)

This is the initial proof-of-concept of Templatebot. It implements a SQuaRE Events (Kafka) listener and mocks up an interaction with a Slack-based user creating a file template. Templatebot opens a Slack dialog to get specific information needed by a template, and then uploads the generated file back to the channel. [See this PR for a demo gif](https://github.com/lsst-sqre/templatebot/pull/1#issuecomment-466219231).
