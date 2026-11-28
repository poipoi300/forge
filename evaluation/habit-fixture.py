#!/usr/bin/python3
"""Offline harness and persistent CLI for the initial habit tracker demo."""

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path


def main() -> None:
    if len(sys.argv) == 1:
        command = Path("forge-app")
        command.write_bytes(Path(__file__).read_bytes())
        command.chmod(0o755)
        Path("pyproject.toml").write_text('[project]\nname = "habit-fixture"\nversion = "0.1.0"\n', encoding="utf-8")
        return

    parser = argparse.ArgumentParser(prog="forge-app")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("add").add_argument("name")
    check = commands.add_parser("check")
    check.add_argument("name")
    check.add_argument("--date", required=True, type=date.fromisoformat)
    status = commands.add_parser("status")
    status.add_argument("--today", required=True, type=date.fromisoformat)
    status.add_argument("--json", action="store_true")
    args = parser.parse_args()

    state = Path("habits.json")
    habits: dict[str, list[str]] = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
    if args.command == "status":
        streaks = {}
        for habit, history in habits.items():
            days = {date.fromisoformat(day) for day in history}
            today = args.today
            streak = 0
            while today in days:
                streak += 1
                today -= timedelta(days=1)
            streaks[habit] = streak
        print(json.dumps(streaks))
        return

    if args.command == "add":
        habits.setdefault(args.name, [])
    else:
        habits[args.name].append(args.date.isoformat())
    state.write_text(json.dumps(habits), encoding="utf-8")


if __name__ == "__main__":
    main()
