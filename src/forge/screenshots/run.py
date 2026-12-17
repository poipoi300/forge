"""Run a scenario: fixtures, setup, then every shot on its own desk."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import tempfile
import traceback
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from types import FrameType

from forge.screenshots import fixtures, images, isolation
from forge.screenshots.desk import (
    NULL_ALSA,
    TERMINATION,
    Desk,
    DeskError,
    exit_status,
    free_port,
    setup_environment,
)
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


def run_setup(command: Command, values: Mapping[str, str], root: Path, emit: Print, *, alsa_config: Path) -> None:
    argv = [expand(arg, values) for arg in command.argv]
    # Setup gets no session buses; ALSA would otherwise fall back to the sound card.
    alsa_config.write_text(NULL_ALSA, encoding="utf-8")
    env = setup_environment(os.environ) | {"ALSA_CONFIG_PATH": str(alsa_config)}
    env.update({key: expand(value, values) for key, value in command.env.items()})
    cwd = Path(expand(command.cwd, values)) if command.cwd else root
    emit(f"setup: {' '.join(argv)}")
    try:
        result = subprocess.run(argv, env=env, cwd=cwd, check=False, stdin=subprocess.DEVNULL)
    except OSError as e:
        raise ScenarioError(f"setup command could not start ({e.strerror}): {' '.join(argv)}") from e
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
                quote = re.escape if service.ready.kind == "log" else str
                desk.wait_ready(service.name, process, service.ready, expand(service.ready.value, local, quote))
        app = _start(desk, "app", shot.app.command, local)
        if shot.app.window:
            desk.wait_window(shot.app.window, app, shot.app.timeout)
        desk.sleep(shot.app.startup)
        for step in shot.steps:
            desk.play(step)
        desk.sleep(shot.settle)
        status = exit_status(app)
        if status is not None:
            raise DeskError(f"the app exited with {status} before the capture:\n{desk.log_tail('app')}")
        desk.capture(output)


def _start(desk: Desk, name: str, command: Command, values: Mapping[str, str]) -> subprocess.Popen[bytes]:
    argv = [expand(arg, values) for arg in command.argv]
    env = desk.app_env({key: expand(value, values) for key, value in command.env.items()})
    cwd = Path(expand(command.cwd, values)) if command.cwd else Path(values["repo"])
    process: subprocess.Popen[bytes] = desk.spawn(name, argv, env, cwd)
    desk.verify(process)
    return process


@contextlib.contextmanager
def _exit_on_termination() -> Iterator[None]:
    """Turn SIGINT, SIGTERM and SIGHUP into SystemExit so cleanup runs.

    Desk processes live in their own sessions, so a signal to the run's process group never
    reaches them: only Desk.close can stop them. Python's default handlers exit without it,
    and a second signal must not cut Desk.close short (see desk.Termination).
    """

    def stop(signum: int, _frame: FrameType | None) -> None:
        TERMINATION.request(signum)

    TERMINATION.pending = None
    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        TERMINATION.pending = None


def run(
    scenario: Scenario,
    *,
    force: bool = False,
    keep_run: bool = False,
    run_root: Path | None = None,
    changed_list: Path | None = None,
    emit: Print = print,
    isolate: Callable[[], None] = isolation.enter_private_network,
    capture: Callable[[Shot, Mapping[str, str], Path, Path], None] = capture_shot,
) -> int:
    """Capture every shot; return 1 if any failed.

    The run's files go in a new directory under `run_root` (default: the temp dir) and stay
    there when a shot fails or `keep_run` is set. `changed_list` receives the
    repository-relative paths of the images this run wrote, one per line.
    """
    root = scenario.root
    cache = cache_dir(root)
    session = Path(tempfile.mkdtemp(prefix="forge-shots-", dir=run_root))
    values = {"repo": str(root), "fixtures": str(session / "fixtures"), "cache": str(cache)}
    failed = []
    written: list[Path] = []
    try:
        with _exit_on_termination():
            fixtures.lay_out(scenario.fixtures, cache / "fixtures", session / "fixtures")
            for command in scenario.setup:
                run_setup(command, values, root, emit, alsa_config=session / "setup-alsa.conf")
            if scenario.network == "isolated":
                isolate()
            for shot in scenario.shots:
                run_dir = session / "shots" / shot.name
                run_dir.mkdir(parents=True)
                capture_path = session / f"{shot.name}.png"
                target = scenario.output_dir / f"{shot.name}.{scenario.encoding.extension}"
                try:
                    capture(shot, values, run_dir, capture_path)
                    outcome = images.publish(capture_path, target, scenario.threshold, scenario.encoding, force=force)
                except (DeskError, ScenarioError, OSError, subprocess.CalledProcessError) as e:
                    failed.append(shot.name)
                    emit(f"{shot.name}: failed: {e}")
                    for log in sorted((run_dir / "logs").glob("*.log")):
                        tail = log.read_text(encoding="utf-8", errors="replace")[-3000:]
                        emit(f"--- {log.name} (last 3000 characters)\n{tail}")
                    if isinstance(e, OSError):
                        emit(traceback.format_exc())
                    continue
                if outcome != "unchanged":
                    written.append(target.relative_to(root))
                emit(f"{shot.name}: {outcome} {target.relative_to(root)}")
    finally:
        if changed_list is not None:
            changed_list.write_text("".join(f"{path.as_posix()}\n" for path in written), encoding="utf-8")
        if keep_run or failed:
            emit(f"run files kept in {session}")
        else:
            shutil.rmtree(session, ignore_errors=True)
    return 1 if failed else 0
