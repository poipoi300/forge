"""A private headless desktop for one shot.

Every desk is its own sway with Xwayland in a fresh XDG_RUNTIME_DIR. Desk processes get
only an allowlisted slice of the caller's environment, so no session socket address
(display, compositor, D-Bus, SSH or GPG agent, audio) reaches them; apps get a
throwaway HOME, audio goes to an ALSA null device, and every process it started is
killed when the desk closes. Coordinates in input steps are output pixels.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from types import TracebackType
from typing import IO
from urllib.parse import unquote

from forge.screenshots.scenario import Click, Drag, Key, Look, Move, Ready, Step, Type, Wait

# The only caller variables a desk process sees: locale, terminal, identity, GPU driver
# selection, and the CI runner's process tracking, which lets it reap a cancelled job's
# desk. Anything else could name a session socket (D-Bus, SSH agent, compositor, audio).
INHERITED_VARIABLES = frozenset(
    {"PATH", "LANG", "LANGUAGE", "TERM", "TZ", "USER", "LOGNAME", "SHELL", "RUNNER_TRACKING_ID", "DRI_PRIME"}
)
INHERITED_VARIABLES |= {"GBM_BACKEND"}
INHERITED_PREFIXES = (
    "LC_",
    "__NV_",
    "__GLX_",
    "__EGL_",
    "__GL_",
    "__VK_",
    "VK_",
    "MESA_",
    "LIBGL_",
    "LIBVA_",
    "WGPU_",
    "CUDA_",
)
# Variables that name the caller's display, compositor, buses or audio. Setup commands run
# outside any desk, before isolation: without these, a GUI one starts cannot open a window
# on the caller's screen.
SESSION_VARIABLES = frozenset(
    {
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "WAYLAND_SOCKET",
        "XAUTHORITY",
        "XDG_RUNTIME_DIR",
        "NIRI_SOCKET",
        "SWAYSOCK",
        "I3SOCK",
        "HYPRLAND_INSTANCE_SIGNATURE",
        "DBUS_SESSION_BUS_ADDRESS",
        "DBUS_SYSTEM_BUS_ADDRESS",
        "SSH_AUTH_SOCK",
        "GPG_AGENT_INFO",
        "PULSE_SERVER",
        "PULSE_RUNTIME_PATH",
        "PIPEWIRE_REMOTE",
        "PIPEWIRE_RUNTIME_DIR",
    }
)
# Session buses an app may reach; inside the desk only the desk's own runtime dir is allowed.
BUS_VARIABLES = (b"DBUS_SESSION_BUS_ADDRESS", b"DBUS_SYSTEM_BUS_ADDRESS")
# Paths go unquoted into the sway config and its exec line.
_PLAIN_PATH = re.compile(r"[A-Za-z0-9._/+-]+")
# Each desk process's stdout/stderr log is capped at 1 GiB by a pipe writer rather than
# RLIMIT_FSIZE (ulimit -f), which also breaks ftruncate() on anonymous memfd allocations
# used by software Vulkan drivers such as Mesa lavapipe (SIGXFSZ / EFBIG).
LOG_SIZE_LIMIT_BYTES = 1024**3
# Unix socket paths hold at most 107 bytes; leave room for the socket names.
MAX_RUNTIME_DIR = 80
# A sandboxed host may only let a job connect to some ports; shots then listen in this range.
PORTS_VARIABLE = "FORGE_SCREENSHOTS_PORTS"
# Playback goes nowhere; with no control device defined, apps cannot touch the real mixer.
NULL_ALSA = "pcm.!default { type null }\n"

Sleep = Callable[[float], None]


def without_own_venv(environ: Mapping[str, str]) -> dict[str, str]:
    """`environ` minus the virtualenv forge runs in, so `python` and `uv` mean the project's own."""
    env = {k: v for k, v in environ.items() if k != "VIRTUAL_ENV"}
    if sys.prefix != sys.base_prefix and "PATH" in env:
        own = str(Path(sys.prefix) / "bin")
        env["PATH"] = os.pathsep.join(entry for entry in env["PATH"].split(os.pathsep) if entry != own)
    return env


def inherited_environment(environ: Mapping[str, str]) -> dict[str, str]:
    env = without_own_venv(environ)
    return {k: v for k, v in env.items() if k in INHERITED_VARIABLES or k.startswith(INHERITED_PREFIXES)}


def setup_environment(environ: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in without_own_venv(environ).items() if k not in SESSION_VARIABLES}


def bus_outside(address: str, runtime_dir: Path) -> bool:
    """Whether a D-Bus address could reach a bus other than one under `runtime_dir`."""
    for entry in filter(None, address.split(";")):
        transport, _, options = entry.partition(":")
        # D-Bus escapes bytes in values as %XX; decode before judging the path.
        values = {key: unquote(value) for key, _, value in (option.partition("=") for option in options.split(","))}
        if transport != "unix" or "path" not in values or set(values) - {"path", "guid"}:
            return True
        if not Path(os.path.normpath(values["path"])).is_relative_to(runtime_dir):
            return True
    return False


class Termination:
    """run() turns termination signals into SystemExit; inside hold() the exit waits.

    Starting a desk process and recording it, or stopping them all, must not be cut short,
    or a process would outlive the desk in a session of its own.

    The handler raises asynchronously, so a second signal in the few bytecodes between the
    first exit and the start of close()'s hold still skips the teardown. Closing that gap
    takes a handler that only records the signal and loops that check it.
    """

    def __init__(self) -> None:
        self.depth = 0
        self.pending: int | None = None

    @contextlib.contextmanager
    def hold(self) -> Iterator[None]:
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1
            # Also when an error is leaving the block: the exit replaces it.
            if self.depth == 0 and self.pending is not None:
                signum, self.pending = self.pending, None
                raise SystemExit(128 + signum)

    def request(self, signum: int) -> None:
        if self.depth:
            self.pending = signum
        else:
            raise SystemExit(128 + signum)


TERMINATION = Termination()


class DeskError(RuntimeError):
    """The desk, a service or the app failed; the message says which and why."""


def port_range(spec: str) -> range:
    low, _, high = spec.partition("-")
    try:
        first, last = int(low), int(high or low)
    except ValueError:
        raise DeskError(f"{PORTS_VARIABLE}={spec!r}: expected PORT or FIRST-LAST") from None
    if not 0 < first <= last < 65536:
        raise DeskError(f"{PORTS_VARIABLE}={spec!r}: ports must be 1-65535, first <= last")
    return range(first, last + 1)


def free_port(environ: Mapping[str, str] = os.environ) -> int:
    """A free loopback port, from the range in FORGE_SCREENSHOTS_PORTS when the host sets one."""
    spec = environ.get(PORTS_VARIABLE)
    for port in port_range(spec) if spec else (0,):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            chosen: int = s.getsockname()[1]
            return chosen
    raise DeskError(f"no free port in {PORTS_VARIABLE}={spec}")


def window_titles(tree: Mapping[str, object]) -> Iterator[str]:
    """Every window title in a `swaymsg -t get_tree` reply."""
    name = tree.get("name")
    if isinstance(name, str) and (tree.get("pid") or tree.get("window")):
        yield name
    for key in ("nodes", "floating_nodes"):
        children = tree.get(key)
        if isinstance(children, list):
            for child in children:
                if isinstance(child, dict):
                    yield from window_titles(child)


def xdotool_commands(step: Step, width: int, height: int) -> Iterator[tuple[list[str], float]]:
    """The xdotool invocations for one step, each with the pause that follows it."""
    if isinstance(step, Key):
        for key in step.keys:
            yield ["key", "--clearmodifiers", key], step.gap
    elif isinstance(step, Type):
        yield ["type", "--delay", "30", step.text], 0.3
    elif isinstance(step, Wait):
        yield [], step.seconds
    elif isinstance(step, Move):
        yield ["mousemove", str(step.x), str(step.y)], 0.2
    elif isinstance(step, Click):
        # Some toolkits ignore a click until they have seen the pointer move.
        yield ["mousemove", str(step.x - 4), str(step.y - 4)], 0.15
        yield ["mousemove", str(step.x), str(step.y)], 0.15
        yield ["mousedown", str(step.button)], 0.12
        yield ["mouseup", str(step.button)], 0.5
    elif isinstance(step, Drag):
        (x1, y1), (x2, y2) = step.start, step.end
        yield ["mousemove", str(x1), str(y1)], 0.1
        yield ["mousedown", str(step.button)], 0.1
        for i in range(1, 21):
            yield ["mousemove", str(x1 + (x2 - x1) * i // 20), str(y1 + (y2 - y1) * i // 20)], 0.03
        yield ["mouseup", str(step.button)], 0.3
    elif isinstance(step, Look):
        x, y = step.at or (width // 2, height // 2)
        yield ["mousemove", str(x), str(y)], 0.6
        yield ["mousedown", "3"], 0.2
        # Mouse-look reads raw motion: a big jump becomes a huge spin, so move in small steps.
        count = max(abs(step.dx), abs(step.dy)) // 4 or 1
        for i in range(count):
            dx = round(step.dx * (i + 1) / count) - round(step.dx * i / count)
            dy = round(step.dy * (i + 1) / count) - round(step.dy * i / count)
            yield ["mousemove_relative", "--", str(dx), str(dy)], 0.02
        yield ["mouseup", "3"], 0.3
    else:
        yield ["keydown", step.key], step.seconds
        yield ["keyup", step.key], 0.3


def sway_config(width: int, height: int, display_file: Path) -> str:
    return (
        f"output HEADLESS-1 mode {width}x{height} scale 1\n"
        "xwayland enable\n"
        "default_border none\n"
        "default_floating_border none\n"
        "focus_follows_mouse no\n"
        "seat * hide_cursor 1\n"
        f"exec sh -c 'echo \"$DISPLAY\" > {display_file}'\n"
    )


class Desk:
    """Context manager for one private desktop; see the module docstring."""

    def __init__(
        self,
        run_dir: Path,
        width: int,
        height: int,
        *,
        renderer: str = "gles2",
        display: str = "x11",
        sleep: Sleep = time.sleep,
        startup_timeout: float = 20.0,
        stop_timeout: float = 5.0,
    ) -> None:
        self.run_dir = run_dir
        self.width = width
        self.height = height
        self.renderer = renderer
        self.mode = display
        self.sleep = sleep
        self.startup_timeout = startup_timeout
        self.stop_timeout = stop_timeout
        self.home = run_dir / "home"
        self.tmp = run_dir / "tmp"
        self.logs = run_dir / "logs"
        self.processes: list[tuple[str, subprocess.Popen[bytes]]] = []
        self._log_threads: dict[str, threading.Thread] = {}
        self.xdg = Path()
        self.wayland = ""
        self.display = ""
        self.base_env: dict[str, str] = {}

    def __enter__(self) -> Desk:
        try:
            self._start()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        self.close()

    def _start(self) -> None:
        if not _PLAIN_PATH.fullmatch(str(self.run_dir)):
            raise DeskError(f"run directory {self.run_dir} has characters sway cannot take; set TMPDIR=/tmp")
        self.home.mkdir(parents=True)
        self.tmp.mkdir()
        self.logs.mkdir()
        self.xdg = Path(tempfile.mkdtemp(prefix="forge-desk-"))
        self.xdg.chmod(0o700)
        if len(str(self.xdg)) > MAX_RUNTIME_DIR:
            raise DeskError(f"runtime directory {self.xdg} is too long for Wayland sockets; set TMPDIR=/tmp")
        alsa = self.run_dir / "asound.conf"
        alsa.write_text(NULL_ALSA, encoding="utf-8")
        display_file = self.run_dir / "display"
        config = self.run_dir / "sway.conf"
        config.write_text(sway_config(self.width, self.height, display_file), encoding="utf-8")
        env = inherited_environment(os.environ)
        env.update(
            XDG_RUNTIME_DIR=str(self.xdg),
            WLR_BACKENDS="headless",
            WLR_RENDERER=self.renderer,
            WLR_LIBINPUT_NO_DEVICES="1",
            ALSA_CONFIG_PATH=str(alsa),
        )
        self.base_env = env
        sway = self.spawn("sway", ["sway", "-c", str(config)], env)
        deadline = time.monotonic() + self.startup_timeout
        while True:
            sockets = sorted(p.name for p in self.xdg.glob("wayland-*") if not p.name.endswith(".lock"))
            ipc = sorted(self.xdg.glob("sway-ipc.*"))
            display = display_file.read_text(encoding="utf-8").strip() if display_file.exists() else ""
            if sockets and ipc and display:
                break
            if exit_status(sway) is not None or time.monotonic() > deadline:
                raise DeskError(f"sway did not start:\n{self.log_tail('sway')}")
            self.sleep(0.1)
        self.wayland = sockets[0]
        self.display = display
        self.base_env["SWAYSOCK"] = str(ipc[0])

    def app_env(self, extra: Mapping[str, str]) -> dict[str, str]:
        env = dict(self.base_env)
        env.update(
            HOME=str(self.home),
            XDG_CONFIG_HOME=str(self.home / ".config"),
            XDG_DATA_HOME=str(self.home / ".local/share"),
            XDG_STATE_HOME=str(self.home / ".local/state"),
            XDG_CACHE_HOME=str(self.home / ".cache"),
            # Removed with the run, unlike files left in /tmp.
            TMPDIR=str(self.tmp),
        )
        # Offer apps exactly one display: given both, toolkits pick Wayland, where X11 input cannot reach.
        if self.mode == "x11":
            env["DISPLAY"] = self.display
        else:
            env["WAYLAND_DISPLAY"] = self.wayland
        env.update(extra)
        return env

    def spawn(
        self, name: str, argv: Sequence[str], env: Mapping[str, str], cwd: Path | None = None
    ) -> subprocess.Popen[bytes]:
        if any(name == known for known, _ in self.processes):
            raise DeskError(f"two desk processes are both named {name!r}")
        log = (self.logs / f"{name}.log").open("wb", buffering=0)
        # Held so the process is recorded, and close() will stop it, before run() may exit.
        with TERMINATION.hold():
            try:
                process = subprocess.Popen(
                    ["sh", "-c", 'exec "$@"', "sh", *argv],
                    env=dict(env),
                    cwd=cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    bufsize=0,
                    start_new_session=True,
                )
            except BaseException:
                log.close()
                raise
            self.processes.append((name, process))
            assert process.stdout is not None
            thread = threading.Thread(
                target=_drain_log,
                args=(process.stdout, log, LOG_SIZE_LIMIT_BYTES),
                name=f"forge-desk-log-{name}",
                daemon=True,
            )
            try:
                thread.start()
            except BaseException:
                log.close()
                process.stdout.close()
                raise
            self._log_threads[name] = thread
        return process

    def verify(self, process: subprocess.Popen[bytes]) -> None:
        """Refuse to go on if a process could reach a runtime directory or bus other than the desk's."""
        raw = self._environment_after_exec(process)
        env = dict(entry.split(b"=", 1) for entry in raw.split(b"\0") if b"=" in entry)
        if env.get(b"XDG_RUNTIME_DIR") != str(self.xdg).encode():
            found = env.get(b"XDG_RUNTIME_DIR", b"").decode()
            raise DeskError(f"pid {process.pid} has XDG_RUNTIME_DIR={found!r}, not the desk's")
        for key, value in ((b"WAYLAND_DISPLAY", self.wayland), (b"DISPLAY", self.display)):
            if key in env and env[key] != value.encode():
                raise DeskError(f"pid {process.pid} has {key.decode()}={env[key].decode()!r}, not the desk's")
        for key in BUS_VARIABLES:
            if key in env and bus_outside(env[key].decode(errors="replace"), self.xdg):
                raise DeskError(f"pid {process.pid} has {key.decode()}={env[key].decode()!r} outside the desk")

    def _environment_after_exec(self, process: subprocess.Popen[bytes], timeout: float = 5.0) -> bytes:
        """The process's environment once it has left the forked copy of this one.

        Until the child's first exec, /proc shows this process's own environment, and while
        an exec is under way it can read as empty or be unreadable. The command line changes
        at the first exec, so read it before the environment; later execs (the sh wrapper,
        env, an interpreter) keep the environment the desk passed.
        """
        own = Path("/proc/self/cmdline").read_bytes()
        proc = Path(f"/proc/{process.pid}")
        deadline = time.monotonic() + timeout
        while True:
            with contextlib.suppress(PermissionError, ProcessLookupError, FileNotFoundError):
                command = proc.joinpath("cmdline").read_bytes()
                if command and command != own:
                    raw = proc.joinpath("environ").read_bytes()
                    if raw:
                        return raw
            status = exit_status(process)
            if status is not None:
                raise DeskError(f"pid {process.pid} exited with {status} before its environment was checked")
            if time.monotonic() > deadline:
                raise DeskError(f"cannot read the environment of pid {process.pid}")
            time.sleep(0.01)

    def wait_ready(self, name: str, process: subprocess.Popen[bytes], ready: Ready, value: str) -> None:
        deadline = time.monotonic() + ready.timeout
        log = self.logs / f"{name}.log"
        if ready.kind == "port" and not value.isdigit():
            raise DeskError(f"{name}: ready port {value!r} is not a number")
        while True:
            if ready.kind == "path":
                done = Path(value).exists()
            elif ready.kind == "port":
                with socket.socket() as s:
                    done = s.connect_ex(("127.0.0.1", int(value))) == 0
            else:
                done = re.search(value, log.read_text(encoding="utf-8", errors="replace")) is not None
            if done:
                return
            status = exit_status(process)
            if status is not None:
                if ready.kind == "log":
                    self._join_log(name)
                    if re.search(value, log.read_text(encoding="utf-8", errors="replace")) is not None:
                        return
                raise DeskError(f"{name} exited with {status} before it was ready:\n{self.log_tail(name)}")
            if time.monotonic() > deadline:
                raise DeskError(f"{name} was not ready ({ready.kind} {value}) after {ready.timeout:g}s")
            self.sleep(0.2)

    def swaymsg(self, *args: str) -> str:
        result = subprocess.run(["swaymsg", *args], env=self.base_env, capture_output=True, text=True, check=True)
        return result.stdout

    def wait_window(self, title: str, process: subprocess.Popen[bytes], timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while True:
            if any(title in name for name in window_titles(json.loads(self.swaymsg("-t", "get_tree")))):
                return
            status = exit_status(process)
            if status is not None:
                raise DeskError(f"the app exited with {status} before showing {title!r}")
            if time.monotonic() > deadline:
                raise DeskError(f"no window titled {title!r} after {timeout:g}s")
            self.sleep(0.5)

    def play(self, step: Step) -> None:
        env = dict(self.base_env, DISPLAY=self.display)
        for args, pause in xdotool_commands(step, self.width, self.height):
            if args:
                subprocess.run(["xdotool", *args], env=env, check=True, capture_output=True)
            self.sleep(pause)

    def capture(self, path: Path) -> None:
        env = dict(self.base_env, WAYLAND_DISPLAY=self.wayland)
        subprocess.run(["grim", "-o", "HEADLESS-1", str(path)], env=env, check=True, capture_output=True)

    def _join_log(self, name: str, timeout: float = 1.0) -> None:
        thread = self._log_threads.get(name)
        if thread is not None:
            thread.join(timeout=timeout)

    def log_tail(self, name: str, limit: int = 4000) -> str:
        process = next((p for known, p in self.processes if known == name), None)
        if process is not None and exit_status(process) is not None:
            self._join_log(name)
        path = self.logs / f"{name}.log"
        if not path.exists():
            return "(no log)"
        return path.read_text(encoding="utf-8", errors="replace")[-limit:]

    def close(self) -> None:
        # A termination signal waits until every process is gone (see Termination).
        with TERMINATION.hold():
            # Leaders are reaped only after their groups are killed: an unreaped leader keeps
            # its process group id from being reused, so killpg only reaches what the desk started.
            for _, process in reversed(self.processes):
                _signal_group(process, signal.SIGTERM)
            deadline = time.monotonic() + self.stop_timeout
            while time.monotonic() < deadline and any(exit_status(p) is None for _, p in self.processes):
                time.sleep(0.05)
            # Also reaches children that outlived their group leader.
            for _, process in self.processes:
                _signal_group(process, signal.SIGKILL)
            for _, process in self.processes:
                process.wait()
            join_deadline = time.monotonic() + 1.0
            for thread in self._log_threads.values():
                thread.join(timeout=max(0.0, join_deadline - time.monotonic()))
            self._log_threads.clear()
            self.processes.clear()
            if self.xdg != Path():
                shutil.rmtree(self.xdg, ignore_errors=True)


def _drain_log(stream: IO[bytes], log: IO[bytes], limit: int) -> None:
    """Copy `stream` to `log` up to `limit` bytes, then discard the rest until EOF."""
    notice = f"\n[forge: log truncated after {limit} bytes]\n".encode()
    written = 0
    stop_writing = False
    with contextlib.suppress(OSError), stream, log:
        while chunk := stream.read(65536):
            if stop_writing:
                continue
            try:
                remaining = limit - written
                if len(chunk) <= remaining:
                    log.write(chunk)
                    written += len(chunk)
                    continue
                log.write(chunk[:remaining])
                log.seek(max(0, limit - len(notice)))
                log.write(notice[:limit])
            except OSError:
                pass
            stop_writing = True


def exit_status(process: subprocess.Popen[bytes]) -> int | None:
    """The process's exit code (negative for a signal) without reaping it, or None while it runs."""
    if process.returncode is not None:
        return process.returncode
    info = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    if info is None or info.si_pid == 0:
        return None
    return info.si_status if info.si_code == os.CLD_EXITED else -info.si_status


def _signal_group(process: subprocess.Popen[bytes], sig: signal.Signals) -> None:
    if process.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, sig)
