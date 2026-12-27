"""`forge seo`: check, apply and follow a repository's search metadata."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from forge.seo import github, history
from forge.seo.config import CONFIG_NAME, SeoConfig, SeoError, load

# Each value is a dashboard MetricReading's `value`; every one grows as reach improves.
METRICS: dict[str, Callable[[history.History, Mapping[str, Any], date], int]] = {
    "views": lambda past, _, today: history.window_total(past, "views", today),
    "visitors": lambda past, _, today: history.window_total(past, "visitors", today),
    "clones": lambda past, _, today: history.window_total(past, "clones", today),
    "stars": lambda _past, latest, _today: int(latest["stars"]),
    "searches-found": lambda _past, latest, _today: history.found(latest),
}


def register(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    seo = sub.add_parser("seo", help="check, apply and follow a repository's GitHub search metadata")
    commands = seo.add_subparsers(dest="seo_command", required=True)

    def command(name: str, help_text: str) -> argparse.ArgumentParser:
        parser = commands.add_parser(name, help=help_text)
        parser.add_argument(
            "paths",
            type=Path,
            nargs="*",
            default=[Path()],
            help=f"{CONFIG_NAME}, or the project directory holding it (default: current directory)",
        )
        return parser

    check = command("check", "validate the config and compare it with GitHub")
    check.add_argument("--offline", action="store_true", help="validate the config only")
    apply = command("apply", "write the config's description and topics to GitHub")
    apply.add_argument("--dry-run", action="store_true", help="print the changes without making them")
    command("snapshot", "record stars, traffic and search ranks")
    command("report", "compare the first and latest snapshots")
    metric = commands.add_parser("metric", help="print one value as a forge dashboard metric reading")
    metric.add_argument("name", choices=sorted(METRICS))
    metric.add_argument("path", type=Path, nargs="?", default=Path(), help=f"{CONFIG_NAME} or its directory")


def changes(config: SeoConfig, current: github.Live) -> list[str]:
    lines = []
    if config.description != current.description:
        lines += [f"description on GitHub: {current.description!a}", f"description in config: {config.description!a}"]
    if added := sorted(set(config.topics) - set(current.topics)):
        lines.append(f"topics missing on GitHub: {', '.join(added)}")
    if removed := sorted(set(current.topics) - set(config.topics)):
        lines.append(f"topics only on GitHub: {', '.join(removed)}")
    return lines


def _check(config: SeoConfig, offline: bool) -> int:
    differences = [] if offline else changes(config, github.live(config.repo))
    print(f"{config.repo}: {'differs from GitHub' if differences else 'ok'}")
    for line in differences:
        print(f"  {line}")
    return int(bool(differences))


def _apply(config: SeoConfig, directory: Path, dry_run: bool) -> int:
    # The file may come from someone else's repository; it must not redirect the write to another one.
    if (origin := github.origin(directory) or "not on GitHub").lower() != config.repo.lower():
        raise SeoError(f"refusing to change {config.repo}: the origin of {directory} is {origin}")
    current = github.live(config.repo)
    differences = changes(config, current)
    if differences and current.archived:
        raise SeoError(f"{config.repo} is archived, so GitHub refuses changes to it")
    if differences and not dry_run:
        github.apply(config)
    print(f"{config.repo}: {'unchanged' if not differences else 'would change' if dry_run else 'applied'}")
    for line in differences:
        print(f"  {line}")
    return 0


def _snapshot(config: SeoConfig) -> int:
    latest = history.record(config).snapshots[-1]
    print(f"{config.repo}: found by {history.found(latest)} of {len(latest['searches'])} searches")
    return 0


def _rank(result: Mapping[str, Any] | None) -> str:
    if result is None:
        return "not tracked"
    return f"#{result['rank']} of {result['total']}" if result["rank"] else f"not found in {result['total']}"


def report(past: history.History) -> str:
    if not past.snapshots:
        raise SeoError(f"{past.repo} has no snapshots yet; run forge seo snapshot")
    first, latest = past.snapshots[0], past.snapshots[-1]
    start, end = date.fromisoformat(first["date"]), date.fromisoformat(latest["date"])
    lines = [f"{past.repo}: {first['date']} -> {latest['date']} ({len(past.snapshots)} snapshots)"]
    lines += [f"  {key}: {first[key]} -> {latest[key]}" for key in ("stars", "forks")]
    lines += [
        f"  {key}, previous {history.WINDOW_DAYS} days: "
        f"{history.window_total(past, key, start)} -> {history.window_total(past, key, end)}"
        for key in ("views", "visitors", "clones")
    ]
    for search, result in latest["searches"].items():
        lines.append(f"  search {search!a}: {_rank(first['searches'].get(search))} -> {_rank(result)}")
    for before, after in zip(past.snapshots, past.snapshots[1:], strict=False):
        if (before["description"], before["topics"]) != (after["description"], after["topics"]):
            lines.append(f"  metadata changed by {after['date']}")
    return "\n".join(lines)


def _report(config: SeoConfig) -> int:
    print(report(history.load(config.repo)))
    return 0


def _metric(config: SeoConfig, name: str) -> int:
    today = datetime.now(UTC).date()
    past = history.load(config.repo)
    if not past.snapshots or past.snapshots[-1]["date"] != today.isoformat():
        past = history.record(config)
    latest = past.snapshots[-1]
    detail = f"{history.found(latest)} of {len(latest['searches'])} searches find {config.repo}"
    print(json.dumps({"value": METRICS[name](past, latest, today), "detail": detail}))
    return 0


def run(args: argparse.Namespace) -> int:
    """Run the command on every path; one failing repository does not stop the others."""
    handlers: dict[str, Callable[[SeoConfig, Path], int]] = {
        "check": lambda config, _: _check(config, args.offline),
        "apply": lambda config, directory: _apply(config, directory, args.dry_run),
        "snapshot": lambda config, _: _snapshot(config),
        "report": lambda config, _: _report(config),
        "metric": lambda config, _: _metric(config, args.name),
    }
    code = 0
    for path in [args.path] if args.seo_command == "metric" else args.paths:
        try:
            code = max(code, handlers[args.seo_command](load(path), path if path.is_dir() else path.parent))
        except SeoError as e:
            print(f"forge seo: {e}", file=sys.stderr)
            code = 2
    return code
