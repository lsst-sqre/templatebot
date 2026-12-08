# Mock templates repository

This repo is modelled after https://github.com/lsst/templates to test generating Slack messages based on templatekit modelling of a templates repository.

Two project templates are deliberately broken, so tests can render them with real cookiecutter and watch the render fail:

- `technote_broken` has a Jinja syntax error in a rendered file. Its `technote_*` name makes it register with LSST the Docs.
- `broken_hook` has a `pre_gen_project` hook that always fails. It gets no documentation registration.

Three project templates carry a top-level `templatebot:` annotation in their `templatekit.yaml`:

- `ltd_annotated` is annotated `platform: ltd` with `main_mode: lsst_doc`. No legacy name rule would register it, so only the annotation does.
- `technote_docverse` is annotated `platform: docverse` (org `rubin`, Gafaelfawr GitHub project template `technote`, `tracking_mode: git_ref`). Its `technote_*` name would register it with LSST the Docs, so it shows the annotation winning over the name rule. It is the template for the Docverse registration tests; a test that needs the annotation without `tracking_mode` copies it and drops that line.
- `technote_invalid_annotation` names an unknown platform. It must fail in preflight rather than fall back to the `technote_*` name rule.
