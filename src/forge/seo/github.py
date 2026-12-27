"""GitHub reads and writes, through the `gh` CLI and the account it is signed in to."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from forge.seo.config import RateLimited, SeoConfig, SeoError

# GitHub returns 100 results a page; a repository below that is not found in practice.
SEARCH_DEPTH = 100
# The search limit refills every minute.
RATE_LIMIT_WAIT = 61.0
PARTIAL_RESULTS_WAIT = 5.0
ATTEMPTS = 3

_GITHUB_REMOTE = re.compile(r"(?:https://(?:[^@/]+@)?|ssh://git@|git@)github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?")

Api = Callable[..., Any]


@dataclass(frozen=True)
class Live:
    description: str
    topics: tuple[str, ...]
    stars: int
    forks: int
    archived: bool


@dataclass(frozen=True)
class Placement:
    """Where a search lists the repository; `rank` is None below the first 100 results."""

    rank: int | None
    total: int


def api(path: str, *, method: str = "GET", fields: Mapping[str, str] | None = None, body: object = None) -> Any:
    # Without the hostname, GH_HOST could send a github.com repository's update to another server.
    argv = ["gh", "api", path, "--hostname", "github.com", "--method", method]
    for key, value in (fields or {}).items():
        argv += ["--raw-field", f"{key}={value}"]
    if body is not None:
        argv += ["--input", "-"]
    try:
        result = subprocess.run(
            argv,
            input=None if body is None else json.dumps(body),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
    except FileNotFoundError as e:
        raise SeoError("the GitHub CLI (gh) is not installed") from e
    except subprocess.TimeoutExpired as e:
        raise SeoError(f"GitHub did not answer {path} within 60 seconds") from e
    if result.returncode != 0:
        message = result.stderr.strip()
        kind = RateLimited if "rate limit" in message.lower() else SeoError
        raise kind(f"{method} {path}: {message}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def live(repo: str, call: Api = api) -> Live:
    raw = call(f"repos/{repo}")
    # GitHub redirects a renamed repository here, but searches list only its new name.
    if raw["full_name"].lower() != repo.lower():
        raise SeoError(f"{repo} is now {raw['full_name']}; update repo in the config and rename its history directory")
    return Live(
        description=raw["description"] or "",
        topics=tuple(sorted(raw["topics"])),
        stars=raw["stargazers_count"],
        forks=raw["forks_count"],
        archived=raw["archived"],
    )


def origin(directory: Path) -> str | None:
    """The owner/name of the checkout's `origin` remote, or None when it is not a GitHub repository."""
    # A clone can commit a bare repository whose config names any origin, and an inherited GIT_DIR overrides -C.
    environ = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        result = subprocess.run(
            ["git", "-c", "safe.bareRepository=explicit", "-C", str(directory), "remote", "get-url", "origin"],
            env=environ,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except FileNotFoundError as e:
        raise SeoError("git is not installed") from e
    match = _GITHUB_REMOTE.fullmatch(result.stdout.strip())
    return match.group(1) if match else None


def apply(config: SeoConfig, call: Api = api) -> None:
    call(f"repos/{config.repo}", method="PATCH", body={"description": config.description})
    call(f"repos/{config.repo}/topics", method="PUT", body={"names": list(config.topics)})


def traffic(repo: str, call: Api = api) -> dict[str, dict[str, int]]:
    """Views and clones by day. GitHub keeps 14 days and shows them only to people who can push."""
    days: dict[str, dict[str, int]] = {}
    for kind, total, unique in (("views", "views", "visitors"), ("clones", "clones", "cloners")):
        for day in call(f"repos/{repo}/traffic/{kind}")[kind]:
            days.setdefault(day["timestamp"][:10], {}).update({total: day["count"], unique: day["uniques"]})
    return days


def placement(repo: str, search: str, call: Api = api, sleep: Callable[[float], None] = time.sleep) -> Placement:
    # The signed-in account also sees its private repositories, which would shift every rank.
    fields = {"q": f"{search} is:public", "per_page": str(SEARCH_DEPTH)}
    for attempt in range(ATTEMPTS):
        try:
            raw = call("search/repositories", fields=fields)
        except RateLimited:
            if attempt == ATTEMPTS - 1:
                raise
            sleep(RATE_LIMIT_WAIT)
            continue
        # A search that timed out on GitHub's side proves nothing about rank or absence.
        if raw["incomplete_results"]:
            if attempt < ATTEMPTS - 1:
                sleep(PARTIAL_RESULTS_WAIT)
            continue
        names = [item["full_name"].lower() for item in raw["items"]]
        return Placement(names.index(repo.lower()) + 1 if repo.lower() in names else None, raw["total_count"])
    raise SeoError(f"GitHub returned only partial results for {search!r}; try again later")
