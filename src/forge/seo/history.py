"""Snapshots of a repository's reach, kept on this machine because GitHub drops traffic after 14 days.

Each run adds its own `<UTC time>-<id>.traffic.json` and `.snapshot.json` to the repository's directory and never
touches another run's files, so concurrent runs cannot drop each other's history.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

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
        # Renamed into place, so a reader never sees half a file.
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(content, indent=1), encoding="utf-8")
        temporary.rename(path)
    except OSError as e:
        raise SeoError(f"cannot write {path}: {e}") from e


def load(repo: str) -> History:
    directory = history_dir(repo)
    # File names sort by time, so the last snapshot of a date wins and later traffic completes a half-seen day.
    by_date = {snapshot["date"]: snapshot for snapshot in map(_read, sorted(directory.glob("*.snapshot.json")))}
    history = History(repo, snapshots=list(by_date.values()))
    for path in sorted(directory.glob("*.traffic.json")):
        for day, counts in _read(path).items():
            history.days.setdefault(day, {}).update(counts)
    return history


def record(config: SeoConfig, call: github.Api = github.api, now: datetime | None = None) -> History:
    """Read GitHub and add its traffic and a snapshot to the history."""
    now = now or datetime.now(UTC)
    run = history_dir(config.repo) / f"{now:%Y-%m-%dT%H%M%S.%f}-{uuid4().hex[:8]}"
    current = github.live(config.repo, call)
    # Written before the searches, whose failure must not cost traffic that GitHub is about to drop.
    _write(run.with_name(f"{run.name}.traffic.json"), github.traffic(config.repo, call))
    snapshot = {
        "date": now.date().isoformat(),
        "description": current.description,
        "topics": list(current.topics),
        "stars": current.stars,
        "forks": current.forks,
        "searches": {search: asdict(github.placement(config.repo, search, call)) for search in config.searches},
    }
    _write(run.with_name(f"{run.name}.snapshot.json"), snapshot)
    return load(config.repo)


def window_total(history: History, key: str, end: date) -> int:
    """Sum of a traffic count over the 14 days before `end`, whose own day is still running."""
    first, last = (end - timedelta(days=WINDOW_DAYS)).isoformat(), end.isoformat()
    return sum(counts.get(key, 0) for day, counts in history.days.items() if first <= day < last)


def found(snapshot: Mapping[str, Any]) -> int:
    return sum(result["rank"] is not None for result in snapshot["searches"].values())
