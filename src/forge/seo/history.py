"""Snapshots of a repository's reach, kept on this machine because GitHub drops traffic after 14 days.

A repository's directory holds `<date>.traffic.json` and `<date>.snapshot.json` for each UTC date it was read.
Runs only ever write whole files, so concurrent runs cannot drop each other's history.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from forge.seo import github
from forge.seo.config import SeoConfig, SeoError

WINDOW_DAYS = 14


@dataclass
class History:
    """`days` holds traffic by UTC date; `snapshots` holds one reading per UTC date, oldest first."""

    repo: str
    days: dict[str, dict[str, int]] = field(default_factory=dict)
    snapshots: list[dict[str, Any]] = field(default_factory=list)


def history_dir(repo: str, environ: Mapping[str, str] = os.environ) -> Path:
    state = environ.get("XDG_STATE_HOME")
    root = Path(state) if state else Path.home() / ".local" / "state"
    # GitHub owners never contain an underscore, so two repositories cannot share a directory.
    return root / "forge" / "seo" / repo.lower().replace("/", "__")


def _read(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SeoError(f"{path} is not readable history: {e}") from e
    if not isinstance(raw, dict):
        raise SeoError(f"{path} is not readable history: expected an object")
    return raw


def _write(path: Path, content: Mapping[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False) as file:
            json.dump(content, file, indent=1)
        Path(file.name).replace(path)
    except OSError as e:
        raise SeoError(f"cannot write {path}: {e}") from e


def load(repo: str) -> History:
    directory = history_dir(repo)
    history = History(repo, snapshots=[_read(path) for path in sorted(directory.glob("*.snapshot.json"))])
    # Oldest reading first: a later one completes the day an earlier one saw half of.
    for path in sorted(directory.glob("*.traffic.json")):
        for day, counts in _read(path).items():
            history.days.setdefault(day, {}).update(counts)
    return history


def record(config: SeoConfig, call: github.Api = github.api, now: datetime | None = None) -> History:
    """Read GitHub and keep today's traffic and snapshot, replacing earlier ones from today."""
    today = (now or datetime.now(UTC)).date().isoformat()
    directory = history_dir(config.repo)
    current = github.live(config.repo, call)
    # Written before the searches, whose failure must not cost traffic that GitHub is about to drop.
    _write(directory / f"{today}.traffic.json", github.traffic(config.repo, call))
    snapshot = {
        "date": today,
        "description": current.description,
        "topics": list(current.topics),
        "stars": current.stars,
        "forks": current.forks,
        "searches": {search: asdict(github.placement(config.repo, search, call)) for search in config.searches},
    }
    _write(directory / f"{today}.snapshot.json", snapshot)
    return load(config.repo)


def window_total(history: History, key: str, end: date) -> int:
    """Sum of a traffic count over the 14 days before `end`, whose own day is still running."""
    first, last = (end - timedelta(days=WINDOW_DAYS)).isoformat(), end.isoformat()
    return sum(counts.get(key, 0) for day, counts in history.days.items() if first <= day < last)


def found(snapshot: Mapping[str, Any]) -> int:
    return sum(result["rank"] is not None for result in snapshot["searches"].values())
