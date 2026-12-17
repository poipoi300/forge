"""Run a scenario: fixtures, setup, then every shot on its own desk."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import traceback
from collections.abc import Callable, Mapping
from pathlib import Path

from forge.screenshots import fixtures, images, isolation
from forge.screenshots.desk import Desk, DeskError, free_port
from forge.screenshots.scenario import Command, Scenario, ScenarioError, Shot, expand

Print = Callable[[str], None]


def cache_dir(root: Path, environ: Mapping[str, str] = os.environ) -> Path:
    """Survives between runs: CI checkouts wipe untracked files, so build output lives here."""
    if environ.get("FORGE_SCREENSHOTS_CACHE"):
        return Path(environ["FORGE_SCREENSHOTS_CACHE"])
    base = Path(environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "forge-screenshots" / root.name


def _scale(value: float) -> str:
    return str(int(value)) if value == int(value) else str(value)


def run_setup(command: Command, values: Mapping[str, str], root: Path, emit: Print) -> None:
    argv = [expand(arg, values) for arg in command.argv]
    env = dict(os.environ)
    env.update({key: expand(value, values) for key, value in command.env.items()})
    cwd = Path(expand(command.cwd, values)) if command.cwd else root
    emit(f"setup: {' '.join(argv)}")
    result = subprocess.run(argv, env=env, cwd=cwd, check=False, stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        raise ScenarioError(f"setup command failed with exit code {result.returncode}: {' '.join(argv)}")


def capture_shot(shot: Shot, values: Mapping[str, str], run_dir: Path, output: Path) -> None:
    """Start the shot's services and app on a fresh desk, replay its steps and save the screen."""
    with Desk(
        run_dir, shot.desk.width, shot.desk.height, renderer=shot.desk.renderer, display=shot.desk.display
    ) as desk:
        local = dict(
            values,
            run=str(run_dir),
            home=str(desk.home),
            xdg=str(desk.xdg),
            port=str(free_port()),
            scale=_scale(shot.desk.scale),
            width=str(shot.desk.width),
            height=str(shot.desk.height),
        )
        for seed in shot.files:
            path = Path(expand(seed.path, local))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(expand(seed.content, local), encoding="utf-8")
        for service in shot.services:
            process = _start(desk, service.name, service.command, local)
            if service.ready:
                desk.wait_ready(service.name, process, service.ready, expand(service.ready.value, local))
        app = _start(desk, "app", shot.app.command, local)
        if shot.app.window:
            desk.wait_window(shot.app.window, app, shot.app.timeout)
        desk.sleep(shot.app.startup)
        for step in shot.steps:
            desk.play(step)
        desk.sleep(shot.settle)
        if app.poll() is not None:
            raise DeskError(f"the app exited with {app.returncode} before the capture:\n{desk.log_tail('app')}")
        desk.capture(output)


def _start(desk: Desk, name: str, command: Command, values: Mapping[str, str]) -> subprocess.Popen[bytes]:
    argv = [expand(arg, values) for arg in command.argv]
    env = desk.app_env({key: expand(value, values) for key, value in command.env.items()})
    cwd = Path(expand(command.cwd, values)) if command.cwd else Path(values["repo"])
    process: subprocess.Popen[bytes] = desk.spawn(name, argv, env, cwd)
    desk.verify(process)
    return process


def run(
    scenario: Scenario,
    *,
    force: bool = False,
    keep_run: bool = False,
    emit: Print = print,
    isolate: Callable[[], None] = isolation.enter_private_network,
    capture: Callable[[Shot, Mapping[str, str], Path, Path], None] = capture_shot,
) -> int:
    root = scenario.root
    cache = cache_dir(root)
    session = Path(tempfile.mkdtemp(prefix="forge-shots-"))
    values = {"repo": str(root), "fixtures": str(session / "fixtures"), "cache": str(cache)}
    failed = []
    try:
        fixtures.lay_out(scenario.fixtures, cache / "fixtures", session / "fixtures")
        for command in scenario.setup:
            run_setup(command, values, root, emit)
        if scenario.network == "isolated":
            isolate()
        for shot in scenario.shots:
            run_dir = session / "shots" / shot.name
            run_dir.mkdir(parents=True)
            capture_path = session / f"{shot.name}.png"
            try:
                capture(shot, values, run_dir, capture_path)
            except (DeskError, ScenarioError, OSError, subprocess.CalledProcessError) as e:
                failed.append(shot.name)
                emit(f"{shot.name}: failed: {e}")
                for log in sorted((run_dir / "logs").glob("*.log")):
                    tail = log.read_text(encoding="utf-8", errors="replace")[-3000:]
                    emit(f"--- {log.name} (last 3000 characters)\n{tail}")
                if isinstance(e, OSError):
                    emit(traceback.format_exc())
                continue
            target = scenario.output_dir / f"{shot.name}.{scenario.encoding.extension}"
            outcome = images.publish(capture_path, target, scenario.threshold, scenario.encoding, force=force)
            emit(f"{shot.name}: {outcome} {target.relative_to(root)}")
    finally:
        if keep_run or failed:
            emit(f"run files kept in {session}")
        else:
            shutil.rmtree(session, ignore_errors=True)
    return 1 if failed else 0
