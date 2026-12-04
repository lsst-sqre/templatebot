# Mock templates repository

This repo is modelled after https://github.com/lsst/templates to test generating Slack messages based on templatekit modelling of a templates repository.

Two project templates are deliberately broken, so tests can render them with real cookiecutter and watch the render fail:

- `technote_broken` has a Jinja syntax error in a rendered file. Its `technote_*` name makes it register with LSST the Docs.
- `broken_hook` has a `pre_gen_project` hook that always fails. It gets no documentation registration.
