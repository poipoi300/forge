"""The private desk: real processes against stand-ins for sway, swaymsg, xdotool and grim."""

import json
import os
import shlex
import signal
import socket
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from forge.screenshots import desk as desk_module
from forge.screenshots.desk import Desk, DeskError, free_port, port_range, sway_config, window_titles, xdotool_commands
from forge.screenshots.scenario import Click, Drag, Hold, Key, Look, Move, Ready, Type, Wait

FAKE_SWAY = r"""
import os, pathlib, re, signal, subprocess, sys, time
config = pathlib.Path(sys.argv[sys.argv.index("-c") + 1]).read_text()
if os.environ.get("FAKE_SWAY_FAIL"):
    print("sway: no GPU", flush=True)
    sys.exit(1)
runtime = pathlib.Path(os.environ["XDG_RUNTIME_DIR"])
command = re.search(r"^exec (.*)$", config, re.M).group(1)
subprocess.run(["sh", "-c", command], env=dict(os.environ, DISPLAY=":7"), check=True)
(runtime / "wayland-1").touch()
(runtime / "wayland-1.lock").touch()
(runtime / "sway-ipc.1000.1.sock").touch()
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
while True:
    time.sleep(1)
"""
FAKE_SWAYMSG = r"""
import json, os
title = os.environ.get("FAKE_TITLE", "Fake App")
print(json.dumps({"name": "root", "nodes": [{"name": "HEADLESS-1", "nodes": [{"name": title, "pid": 1}]}]}))
"""
FAKE_XDOTOOL = r"""
import os, sys
with open(os.environ["FAKE_XDO_LOG"], "a") as log:
    log.write(os.environ.get("DISPLAY", "") + " " + " ".join(sys.argv[1:]) + "\n")
"""
FAKE_GRIM = r"""
import os, sys
from PIL import Image
assert os.environ["WAYLAND_DISPLAY"] == "wayland-1"
Image.new("RGB", (8, 6), os.environ.get("FAKE_COLOR", "red")).save(sys.argv[-1])
"""


def write_tool(bin_dir: Path, name: str, body: str) -> None:
    script = bin_dir / f"{name}.py"
    script.write_text(body, encoding="utf-8")
    tool = bin_dir / name
    tool.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n', encoding="utf-8"
    )
    tool.chmod(0o755)


@pytest.fixture
def fake_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("sway", FAKE_SWAY), ("swaymsg", FAKE_SWAYMSG), ("xdotool", FAKE_XDOTOOL), ("grim", FAKE_GRIM)):
        write_tool(bin_dir, name, body)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_XDO_LOG", str(tmp_path / "xdo.log"))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-user")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("NIRI_SOCKET", "/run/user/1000/niri.sock")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/run/user/1000/ssh-agent.sock")
    # The stand-in tools read their settings from FAKE_* variables, which the desk must pass on.
    monkeypatch.setattr(desk_module, "INHERITED_PREFIXES", (*desk_module.INHERITED_PREFIXES, "FAKE_"))
    return tmp_path


@pytest.fixture
def desk(fake_tools: Path) -> Iterator[Desk]:
    with Desk(fake_tools / "run", 800, 600, sleep=lambda _: None) as d:
        yield d


def sleeper(desk: Desk, name: str, extra: dict[str, str] | None = None) -> subprocess.Popen[bytes]:
    process: subprocess.Popen[bytes] = desk.spawn(
        name, [sys.executable, "-c", "import time; time.sleep(60)"], desk.app_env(extra or {})
    )
    return process


def test_the_desk_hides_the_session_and_cleans_up(fake_tools: Path) -> None:
    with Desk(fake_tools / "run", 800, 600, renderer="pixman") as d:
        assert d.wayland == "wayland-1"
        assert d.display == ":7"
        env = d.app_env({"EXTRA": "1"})
        assert env["XDG_RUNTIME_DIR"] == str(d.xdg)
        assert "WAYLAND_DISPLAY" not in env
        assert env["DISPLAY"] == ":7"
        assert env["HOME"] == str(d.home)
        assert env["WLR_RENDERER"] == "pixman"
        assert env["SWAYSOCK"].startswith(str(d.xdg))
        for variable in ("NIRI_SOCKET", "DBUS_SESSION_BUS_ADDRESS", "SSH_AUTH_SOCK"):
            assert variable not in env
        assert env["PATH"] == desk_module.without_own_venv(os.environ)["PATH"]
        assert env["TMPDIR"] == str(d.tmp) and d.tmp.is_dir()
        assert env["EXTRA"] == "1"
        # Null playback and no control device: an app cannot touch the real mixer either.
        assert Path(env["ALSA_CONFIG_PATH"]).read_text(encoding="utf-8") == "pcm.!default { type null }\n"
        app = sleeper(d, "app")
        d.verify(app)
        runtime = d.xdg
    with Desk(fake_tools / "run2", 800, 600, display="wayland") as w:
        env = w.app_env({})
        assert (env["WAYLAND_DISPLAY"], "DISPLAY" in env) == ("wayland-1", False)
        w.verify(sleeper(w, "app"))
    assert app.poll() is not None
    assert not runtime.exists()
    assert d.processes == []


def test_verify_refuses_processes_outside_the_desk(desk: Desk) -> None:
    stray = desk.spawn("stray", [sys.executable, "-c", "import time; time.sleep(60)"], dict(os.environ))
    with pytest.raises(DeskError, match="XDG_RUNTIME_DIR"):
        desk.verify(stray)
    wrong_display = sleeper(desk, "x11", {"DISPLAY": ":0"})
    with pytest.raises(DeskError, match="DISPLAY=':0'"):
        desk.verify(wrong_display)
    wrong_wayland = sleeper(desk, "wl", {"WAYLAND_DISPLAY": "wayland-user"})
    with pytest.raises(DeskError, match="WAYLAND_DISPLAY='wayland-user'"):
        desk.verify(wrong_wayland)
    session_bus = sleeper(desk, "bus", {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"})
    with pytest.raises(DeskError, match="DBUS_SESSION_BUS_ADDRESS='unix:path=/run/user/1000/bus' outside the desk"):
        desk.verify(session_bus)
    desk.verify(sleeper(desk, "own-bus", {"DBUS_SESSION_BUS_ADDRESS": f"unix:path={desk.xdg}/bus"}))
    gone = subprocess.Popen(["true"])
    gone.wait()
    with pytest.raises(DeskError, match="exited with 0 before its environment was checked"):
        desk.verify(gone)


@pytest.mark.parametrize(
    "argv",
    [
        ["env", "sleep", "60"],
        ["bash", "-c", "sleep 60; true"],
        [sys.executable, "-c", "import time; time.sleep(60)"],
    ],
)
def test_verify_accepts_apps_started_through_wrappers(desk: Desk, argv: list[str]) -> None:
    # The program the process ends up running need not be the one the desk started.
    for attempt in range(20):
        desk.verify(desk.spawn(f"wrapped-{attempt}", argv, desk.app_env({})))


def test_exit_status_leaves_the_process_unreaped(desk: Desk) -> None:
    quick = desk.spawn("quick", ["no-such-program-anywhere"], desk.app_env({}))
    while desk_module.exit_status(quick) is None:
        pass
    assert desk_module.exit_status(quick) == 127
    # Still a zombie: its pid and process group id cannot be reused until close() reaps it.
    assert quick.returncode is None
    assert Path(f"/proc/{quick.pid}").exists()
    killed = sleeper(desk, "killed")
    os.kill(killed.pid, 9)
    while desk_module.exit_status(killed) is None:
        pass
    assert desk_module.exit_status(killed) == -9


def test_spawned_processes_can_size_large_memfd_without_sigxfsz(desk: Desk) -> None:
    # Mesa lavapipe backs Vulkan device memory with memfd_create + ftruncate; a process-wide
    # RLIMIT_FSIZE kills such allocations with SIGXFSZ (-25) even when logs are tiny.
    script = (
        "import os, signal; signal.signal(signal.SIGXFSZ, signal.SIG_DFL); "
        "fd = os.memfd_create('lavapipe'); "
        "os.ftruncate(fd, 1200 * 1024 * 1024); os.close(fd); print('ok')"
    )
    proc = desk.spawn("memfd", [sys.executable, "-c", script], desk.app_env({}))
    while desk_module.exit_status(proc) is None:
        pass
    assert desk_module.exit_status(proc) == 0
    assert "ok" in desk.log_tail("memfd")
    # log_tail also reads live logs without waiting for a still-running process.
    live = sleeper(desk, "live")
    assert desk.log_tail("live") == ""
    assert desk_module.exit_status(live) is None


def test_desk_caps_runaway_process_logs_without_blocking_the_child(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(desk_module, "LOG_SIZE_LIMIT_BYTES", 2048)
    script = (
        "import sys\n"
        "chunk = b'x' * 8192\n"
        "for _ in range(32):\n"
        "    sys.stdout.buffer.write(chunk)\n"
        "sys.stdout.buffer.flush()\n"
    )
    noisy = desk.spawn("noisy", [sys.executable, "-c", script], desk.app_env({}))
    while desk_module.exit_status(noisy) is None:
        pass
    assert desk_module.exit_status(noisy) == 0
    tail = desk.log_tail("noisy")
    assert "[forge: log truncated after 2048 bytes]" in tail
    assert (desk.logs / "noisy.log").stat().st_size == 2048


def test_log_write_failure_keeps_draining_so_child_does_not_get_sigpipe(desk: Desk) -> None:
    # A full tmpfs must stop writing to the log file without closing the pipe read end,
    # otherwise the child dies from SIGPIPE on its next stdout/stderr write.
    (desk.logs / "full.log").symlink_to("/dev/full")
    script = (
        "import sys\n"
        "chunk = b'y' * 8192\n"
        "for _ in range(32):\n"
        "    sys.stdout.buffer.write(chunk)\n"
        "    sys.stdout.buffer.flush()\n"
    )
    proc = desk.spawn("full", [sys.executable, "-c", script], desk.app_env({}))
    while desk_module.exit_status(proc) is None:
        pass
    assert desk_module.exit_status(proc) == 0


def test_spawn_failure_paths_never_orphan_processes_or_leak_handles(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom_popen(*_args: object, **_kwargs: object) -> object:
        raise OSError("spawn failed")

    monkeypatch.setattr(subprocess, "Popen", boom_popen)
    with pytest.raises(OSError, match="spawn failed"):
        desk.spawn("never", ["true"], desk.app_env({}))
    assert all(name != "never" for name, _ in desk.processes)
    monkeypatch.undo()

    def boom_start(self: object) -> None:
        raise RuntimeError("thread limit")

    monkeypatch.setattr(desk_module.threading.Thread, "start", boom_start)
    with pytest.raises(RuntimeError, match="thread limit"):
        sleeper(desk, "recorded")
    monkeypatch.undo()
    # The process was already registered, so close() will still reap it cleanly.
    assert any(name == "recorded" for name, _ in desk.processes)
    assert "recorded" not in desk._log_threads


def test_wait_ready_log_flushes_output_when_process_exits_immediately(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    fast = desk.spawn("fast", ["sh", "-c", "exit 0"], desk.app_env({}))
    while desk_module.exit_status(fast) is None:
        pass
    desk._join_log("fast")
    # Simulate the log drain thread flushing the ready line only when joined after exit.
    log_path = desk.logs / "fast.log"
    monkeypatch.setattr(
        desk, "_join_log", lambda _name, timeout=1.0: log_path.write_text("ready-now\n", encoding="utf-8")
    )
    desk.wait_ready("fast", fast, Ready("log", "ready-now", 5), "ready-now")
    monkeypatch.undo()
    with pytest.raises(DeskError, match="fast exited with 0 before it was ready"):
        desk.wait_ready("fast", fast, Ready("log", "never-printed", 5), "never-printed")


@pytest.mark.parametrize(
    ("address", "outside"),
    [
        ("unix:path=/x/desk/bus", False),
        ("unix:path=/x/desk/sub/bus;unix:path=/x/desk/bus", False),
        ("unix:path=/run/user/1000/bus", True),
        ("unix:path=/x/desk/bus;unix:path=/run/user/1000/bus", True),
        ("unix:path=/x/desk/../../run/user/1000/bus", True),
        ("unix:abstract=/tmp/dbus-x", True),
        ("unix:path=/x/desk/bus,guid=1", False),
        ("unix:guid=1", True),
        ("unix:path=/x/desk/%2e%2e/%2e%2e/run/user/1000/bus", True),
        ("unix:path=/x/desk/%62us", False),
        ("tcp:host=localhost,port=1", True),
        ("unix:path=/x/desktop/bus", True),
    ],
)
def test_bus_addresses_must_stay_in_the_desk(address: str, outside: bool) -> None:
    assert desk_module.bus_outside(address, Path("/x/desk")) is outside


def test_setup_gets_no_session_variables_and_no_forge_venv(monkeypatch: pytest.MonkeyPatch) -> None:
    venv = Path(sys.prefix) / "bin"
    monkeypatch.setattr(sys, "base_prefix", "/somewhere/else")
    environ = {
        "HOME": "/h",
        "PATH": f"{venv}{os.pathsep}/usr/bin",
        "VIRTUAL_ENV": sys.prefix,
        "DISPLAY": ":0",
        "WAYLAND_DISPLAY": "wayland-1",
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        "PULSE_SERVER": "unix:/run/user/1000/pulse/native",
        "CARGO_HOME": "/h/.cargo",
    }
    assert desk_module.setup_environment(environ) == {"HOME": "/h", "PATH": "/usr/bin", "CARGO_HOME": "/h/.cargo"}
    assert desk_module.inherited_environment(environ) == {"PATH": "/usr/bin"}


def test_termination_waits_for_a_held_block() -> None:
    termination = desk_module.Termination()
    with pytest.raises(SystemExit) as stopped, termination.hold():
        with termination.hold():
            termination.request(15)
        ran_on = True
    assert ran_on
    assert stopped.value.code == 143
    with pytest.raises(SystemExit):
        termination.request(1)
    assert termination.pending is None


def test_a_signal_held_while_an_error_leaves_still_stops() -> None:
    termination = desk_module.Termination()
    with pytest.raises(SystemExit) as stopped, termination.hold():
        termination.request(15)
        raise ValueError("spawn failed")
    assert stopped.value.code == 143
    assert isinstance(stopped.value.__context__, ValueError)
    assert termination.pending is None


def test_a_signal_during_close_still_stops_every_process(fake_tools: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from forge.screenshots import run as shots

    stubborn = [
        sys.executable,
        "-c",
        (
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ignoring', flush=True); "
            "time.sleep(60)"
        ),
    ]
    real_exit_status: Callable[[subprocess.Popen[bytes]], int | None] = desk_module.exit_status
    sent: list[int] = []

    def exit_status_then_signal(process: subprocess.Popen[bytes]) -> int | None:
        # The second termination signal arrives while close() waits for its processes.
        if not sent:
            sent.append(signal.SIGTERM)
            os.kill(os.getpid(), signal.SIGTERM)
        return real_exit_status(process)

    with shots._exit_on_termination():
        d = Desk(fake_tools / "run", 8, 6, sleep=lambda _: None, stop_timeout=0.5).__enter__()
        service = d.spawn("stubborn", stubborn, d.app_env({}))
        d.wait_ready("stubborn", service, Ready("log", "ignoring", 10), "ignoring")
        monkeypatch.setattr(desk_module, "exit_status", exit_status_then_signal)
        with pytest.raises(SystemExit) as stopped:
            d.close()
    assert sent == [signal.SIGTERM]
    assert stopped.value.code == 128 + signal.SIGTERM
    assert service.returncode == -signal.SIGKILL
    assert d.processes == []


def test_run_directories_sway_cannot_take_are_refused(fake_tools: Path) -> None:
    with pytest.raises(DeskError, match="set TMPDIR=/tmp"), Desk(fake_tools / "my run", 8, 6):
        pass


def test_sway_failure_reports_its_log(fake_tools: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_SWAY_FAIL", "1")
    with pytest.raises(DeskError, match="sway did not start:\nsway: no GPU"):
        Desk(fake_tools / "run", 800, 600, sleep=lambda _: None).__enter__()


def test_a_runtime_dir_too_long_for_sockets_is_refused(fake_tools: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(desk_module, "MAX_RUNTIME_DIR", 3)
    with pytest.raises(DeskError, match="too long for Wayland sockets"):
        Desk(fake_tools / "run", 800, 600).__enter__()


def test_readiness_by_path_port_and_log(desk: Desk, tmp_path: Path) -> None:
    process = sleeper(desk, "svc")
    marker = tmp_path / "ready"
    marker.touch()
    desk.wait_ready("svc", process, Ready("path", "unused"), str(marker))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        desk.wait_ready("svc", process, Ready("port", str(port)), str(port))
    (desk.logs / "svc.log").write_text("server listening on 4000\n", encoding="utf-8")
    desk.wait_ready("svc", process, Ready("log", "listening on \\d+"), "listening on \\d+")


def test_readiness_fails_on_exit_or_timeout(desk: Desk, tmp_path: Path) -> None:
    quitter = desk.spawn("quitter", ["sh", "-c", "echo boom; exit 3"], desk.app_env({}))
    quitter.wait()
    with pytest.raises(DeskError, match="quitter exited with 3 before it was ready:\nboom"):
        desk.wait_ready("quitter", quitter, Ready("path", "x"), str(tmp_path / "never"))
    waiter = sleeper(desk, "waiter")
    with pytest.raises(DeskError, match="ready port 'http' is not a number"):
        desk.wait_ready("waiter", waiter, Ready("port", "{x}"), "http")
    with pytest.raises(DeskError, match=r"was not ready \(path .*\) after 0s"):
        desk.wait_ready("waiter", waiter, Ready("path", "x", 0), str(tmp_path / "never"))


def test_wait_window_matches_titles(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    app = sleeper(desk, "app")
    desk.wait_window("Fake", app, 5)
    with pytest.raises(DeskError, match="no window titled 'Other' after 0s"):
        desk.wait_window("Other", app, 0)
    app.kill()
    app.wait()
    with pytest.raises(DeskError, match="the app exited"):
        desk.wait_window("Other", app, 5)


def test_steps_drive_xdotool_on_the_desk_display_and_capture_the_output(desk: Desk, fake_tools: Path) -> None:
    desk.play(Key(("ctrl+2",)))
    desk.play(Wait(0.1))
    desk.play(Click(10, 20))
    lines = (fake_tools / "xdo.log").read_text(encoding="utf-8").splitlines()
    assert lines == [
        ":7 key --clearmodifiers ctrl+2",
        ":7 mousemove 6 16",
        ":7 mousemove 10 20",
        ":7 mousedown 1",
        ":7 mouseup 1",
    ]
    shot = fake_tools / "shot.png"
    desk.capture(shot)
    assert shot.read_bytes().startswith(b"\x89PNG")
    assert desk.log_tail("missing") == "(no log)"


def test_xdotool_commands_for_every_step() -> None:
    def args(step: object) -> list[list[str]]:
        return [a for a, _ in xdotool_commands(step, 800, 600)]

    assert args(Key(("a", "b"), 0.1)) == [["key", "--clearmodifiers", "a"], ["key", "--clearmodifiers", "b"]]
    assert args(Type("hi")) == [["type", "--delay", "30", "hi"]]
    assert list(xdotool_commands(Wait(2), 800, 600)) == [([], 2)]
    assert args(Move(1, 2)) == [["mousemove", "1", "2"]]
    drag = args(Drag((0, 0), (20, 40), 2))
    assert drag[:2] == [["mousemove", "0", "0"], ["mousedown", "2"]]
    assert drag[-2:] == [["mousemove", "20", "40"], ["mouseup", "2"]]
    look = args(Look(-10, 5))
    assert look[:2] == [["mousemove", "400", "300"], ["mousedown", "3"]]
    moves = [a for a in look if a[0] == "mousemove_relative"]
    assert len(moves) == 2
    assert sum(int(a[2]) for a in moves) == -10
    assert sum(int(a[3]) for a in moves) == 5
    assert args(Look(1, 0, (5, 6)))[0] == ["mousemove", "5", "6"]
    assert args(Hold("s", 0.2)) == [["keydown", "s"], ["keyup", "s"]]


def test_window_titles_walk_the_tree() -> None:
    tree = {
        "name": "root",
        "nodes": [
            {"name": "ws", "nodes": [{"name": "X App", "window": 3}], "floating_nodes": [{"name": "F", "pid": 2}]}
        ],
    }
    assert sorted(window_titles(tree)) == ["F", "X App"]
    assert json.loads(json.dumps(list(window_titles({"name": "only"})))) == []


def test_sway_config_writes_the_display() -> None:
    config = sway_config(10, 20, Path("/run/display"))
    assert "output HEADLESS-1 mode 10x20 scale 1" in config
    assert "xwayland enable" in config
    assert "> /run/display'" in config


def test_ports_come_from_the_host_range() -> None:
    assert free_port({}) > 0
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        busy = taken.getsockname()[1]
        with pytest.raises(DeskError, match="no free port"):
            free_port({"FORGE_SCREENSHOTS_PORTS": str(busy)})
    assert port_range("5-7") == range(5, 8)
    with pytest.raises(DeskError, match="expected PORT or FIRST-LAST"):
        port_range("a-b")
    with pytest.raises(DeskError, match="ports must be 1-65535"):
        port_range("9-3")
