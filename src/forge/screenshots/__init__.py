"""Regenerate a project's README screenshots in a private headless desktop.

`forge screenshots run` reads the scenario (docs/screenshots/screenshots.toml by
default), fetches its fixtures, runs its setup commands, then captures each shot on
its own desk and rewrites the committed PNG only when the capture differs visibly.
"""
