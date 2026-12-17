"""Running a scenario: fixtures, setup, shots, image publishing and the CLI."""

import hashlib
import io
import os
import signal
import sys
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any, BinaryIO

import pytest
from PIL import Image

# The stand-ins for sway, swaymsg, xdotool and grim live with the desk tests.
from test_screenshots_desk import desk, fake_tools  # noqa: F401

from forge import cli
from forge.screenshots import fixtures, images, isolation
from forge.screenshots import run as shots
from forge.screenshots.desk import DeskError
from forge.screenshots.scenario import Encoding, Fixture, Shot, Threshold, parse

PNG = Encoding()


def png(path: Path, color: str | tuple[int, int, int], size: tuple[int, int] = (10, 10)) -> Path:
    Image.new("RGB", size, color).save(path)
    return path


def test_publish_writes_new_and_visibly_changed_images_only(tmp_path: Path) -> None:
    target = tmp_path / "out" / "hero.png"
    threshold = Threshold(pixel_tolerance=16, max_changed_fraction=0.05)
    assert images.publish(png(tmp_path / "a.png", (100, 100, 100)), target, threshold, PNG) == "new"
    assert images.publish(png(tmp_path / "b.png", (110, 100, 100)), target, threshold, PNG) == "unchanged"
    assert images.publish(png(tmp_path / "b.png", (110, 100, 100)), target, threshold, PNG, force=True) == "updated"
    speck = Image.new("RGB", (10, 10), (110, 100, 100))
    speck.putpixel((0, 0), (255, 0, 0))
    speck.save(tmp_path / "c.png")
    assert images.publish(tmp_path / "c.png", target, threshold, PNG) == "unchanged"
    assert images.publish(png(tmp_path / "d.png", "white"), target, threshold, PNG) == "updated"
    with Image.open(target) as written:
        assert written.getpixel((5, 5)) == (255, 255, 255)
    assert images.changed_fraction(target, png(tmp_path / "e.png", "white", (5, 5)), 0) == 1.0
    assert not list(target.parent.glob(".*tmp"))


@pytest.mark.parametrize(("encoding", "kind"), [(Encoding("webp", 80), "WEBP"), (Encoding("jpeg", 85), "JPEG")])
def test_lossy_formats_compare_encoded_images(tmp_path: Path, encoding: Encoding, kind: str) -> None:
    capture = tmp_path / "capture.png"
    noise = Image.effect_noise((64, 64), 60).convert("RGBA")
    noise.save(capture)
    target = tmp_path / f"hero.{encoding.extension}"
    threshold = Threshold(pixel_tolerance=0, max_changed_fraction=0)
    assert images.publish(capture, target, threshold, encoding) == "new"
    with Image.open(target) as written:
        assert written.format == kind
    # Re-encoding the same capture is not a change, even with zero tolerance.
    assert images.publish(capture, target, threshold, encoding) == "unchanged"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["capture.png", target.name]


class FakeResponse(io.BytesIO):
    pass


def opener_for(body: bytes, seen: list[urllib.request.Request]) -> fixtures.Opener:
    def opener(request: urllib.request.Request) -> BinaryIO:
        seen.append(request)
        return FakeResponse(body)

    return opener


def test_fixtures_download_once_verify_and_lay_out(tmp_path: Path) -> None:
    body = b"page"
    fixture = Fixture("https://example.org/p.jpg", hashlib.sha256(body).hexdigest(), "books/a/01 p.jpg")
    seen: list[urllib.request.Request] = []
    fixtures.lay_out((fixture,), tmp_path / "cache", tmp_path / "tree", opener_for(body, seen))
    fixtures.lay_out((fixture,), tmp_path / "cache", tmp_path / "tree", opener_for(body, seen))
    assert (tmp_path / "tree" / "books" / "a" / "01 p.jpg").read_bytes() == body
    assert len(seen) == 1
    assert seen[0].get_header("User-agent") == fixtures.USER_AGENT
    (tmp_path / "cache" / fixture.sha256).write_bytes(b"corrupt")
    assert fixtures.fetch(fixture, tmp_path / "cache", opener_for(body, seen)).read_bytes() == body
    assert len(seen) == 2


def test_fixture_errors_leave_no_partial_files(tmp_path: Path) -> None:
    fixture = Fixture("https://example.org/p.jpg", "0" * 64, "p.jpg")
    with pytest.raises(fixtures.FixtureError, match=r"has sha256 .* expected 0000"):
        fixtures.fetch(fixture, tmp_path, opener_for(b"other", []))

    def broken(request: urllib.request.Request) -> BinaryIO:
        raise OSError("network down")

    with pytest.raises(fixtures.FixtureError, match=r"cannot download .*network down"):
        fixtures.fetch(fixture, tmp_path, broken)
    assert list(tmp_path.iterdir()) == []


def test_fixtures_fall_back_to_copies_across_filesystems(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    body = b"x"
    fixture = Fixture("https://example.org/x", hashlib.sha256(body).hexdigest(), "x")

    def no_links(source: Path, dest: Path) -> None:
        raise OSError("cross-device link")

    monkeypatch.setattr(os, "link", no_links)
    fixtures.lay_out((fixture,), tmp_path / "cache", tmp_path / "tree", opener_for(body, []))
    assert (tmp_path / "tree" / "x").read_bytes() == body


def test_cache_dir_prefers_the_override_then_xdg(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    assert shots.cache_dir(root, {"FORGE_SCREENSHOTS_CACHE": "/c"}) == Path("/c")
    assert shots.cache_dir(root, {"XDG_CACHE_HOME": "/x"}) == Path("/x/forge-screenshots/proj")
    assert shots.cache_dir(root, {}) == Path.home() / ".cache" / "forge-screenshots" / "proj"


def two_shot_scenario(root: Path, **extra: Any) -> Any:
    data = {
        "desk": {"width": 8, "height": 6},
        "setup": [
            {
                "argv": [sys.executable, "-c", "import os; open('built', 'w').write(os.environ['FLAG'])"],
                "env": {"FLAG": "{cache}"},
            }
        ],
        "shots": [{"name": "good", "app": {"argv": ["a"]}}, {"name": "bad", "app": {"argv": ["b"]}}],
    }
    data.update(extra)
    return parse(data, root)


def test_run_publishes_good_shots_and_reports_failed_ones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORGE_SCREENSHOTS_CACHE", str(tmp_path / "cache"))
    isolated: list[bool] = []

    def capture(shot: Shot, values: Mapping[str, str], run_dir: Path, output: Path) -> None:
        assert values["repo"] == str(tmp_path)
        if shot.name == "bad":
            (run_dir / "logs").mkdir()
            (run_dir / "logs" / "app.log").write_text("app crashed\n", encoding="utf-8")
            raise DeskError("the app exited with 1")
        png(output, "blue")

    lines: list[str] = []
    code = shots.run(
        two_shot_scenario(tmp_path),
        run_root=tmp_path,
        emit=lines.append,
        isolate=lambda: isolated.append(True),
        capture=capture,
    )
    assert code == 1
    assert isolated == [True]
    assert (tmp_path / "built").read_text(encoding="utf-8") == str(tmp_path / "cache")
    assert (tmp_path / "docs" / "screenshots" / "good.png").exists()
    assert "good: new docs/screenshots/good.png" in lines
    assert "bad: failed: the app exited with 1" in lines
    assert any("app.log" in line for line in lines)
    assert any(line.startswith("run files kept in ") for line in lines)


def test_run_cleans_up_and_skips_isolation_on_host_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORGE_SCREENSHOTS_CACHE", str(tmp_path / "cache"))

    def capture(shot: Shot, values: Mapping[str, str], run_dir: Path, output: Path) -> None:
        if shot.name == "bad":
            raise OSError(5, "disk error")
        png(output, "blue")

    def refuse() -> None:
        raise AssertionError("isolation must not run with network = 'host'")

    lines: list[str] = []
    assert (
        shots.run(
            two_shot_scenario(tmp_path, network="host"),
            run_root=tmp_path,
            emit=lines.append,
            isolate=refuse,
            capture=capture,
        )
        == 1
    )
    assert any("Traceback" in line for line in lines)

    scenario = parse({"desk": {"width": 8, "height": 6}, "shots": [{"name": "good", "app": {"argv": ["a"]}}]}, tmp_path)
    lines.clear()
    assert shots.run(scenario, emit=lines.append, isolate=lambda: None, capture=capture) == 0
    assert lines == ["good: unchanged docs/screenshots/good.png"]


def test_run_lists_the_images_it_wrote_and_keeps_failed_runs_where_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FORGE_SCREENSHOTS_CACHE", str(tmp_path / "cache"))
    color = {"good": "blue", "bad": "red"}

    def capture(shot: Shot, values: Mapping[str, str], run_dir: Path, output: Path) -> None:
        png(output, color[shot.name])

    runs, changed = tmp_path / "runs", tmp_path / "changed"
    runs.mkdir()
    scenario = two_shot_scenario(tmp_path, setup=[])
    common: dict[str, Any] = {"emit": lambda _: None, "isolate": lambda: None, "capture": capture}
    assert shots.run(scenario, run_root=runs, changed_list=changed, **common) == 0
    assert changed.read_text(encoding="utf-8") == "docs/screenshots/good.png\ndocs/screenshots/bad.png\n"
    assert list(runs.iterdir()) == []

    color["bad"] = "green"
    assert shots.run(scenario, run_root=runs, changed_list=changed, **common) == 0
    assert changed.read_text(encoding="utf-8") == "docs/screenshots/bad.png\n"

    # A committed image that is not one (a Git LFS pointer, say) fails that shot alone.
    (tmp_path / "docs" / "screenshots" / "good.png").write_text("version https://git-lfs.github.com/spec/v1\n")
    color["bad"] = "yellow"
    lines: list[str] = []
    assert shots.run(scenario, run_root=runs, changed_list=changed, **dict(common, emit=lines.append)) == 1
    assert any(line.startswith("good: failed: cannot identify image file") for line in lines)
    assert "bad: updated docs/screenshots/bad.png" in lines
    assert changed.read_text(encoding="utf-8") == "docs/screenshots/bad.png\n"
    (kept,) = runs.iterdir()
    assert kept.name.startswith("forge-shots-")
    assert not list((tmp_path / "docs" / "screenshots").glob(".*.tmp"))


def test_termination_signals_still_clean_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORGE_SCREENSHOTS_CACHE", str(tmp_path / "cache"))
    runs = tmp_path / "runs"
    runs.mkdir()

    def capture(shot: Shot, values: Mapping[str, str], run_dir: Path, output: Path) -> None:
        os.kill(os.getpid(), signal.SIGTERM)

    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(SystemExit) as stopped:
        shots.run(
            two_shot_scenario(tmp_path, setup=[]),
            run_root=runs,
            emit=lambda _: None,
            isolate=lambda: None,
            capture=capture,
        )
    assert stopped.value.code == 128 + signal.SIGTERM
    assert list(runs.iterdir()) == []
    assert signal.getsignal(signal.SIGTERM) == before


def test_a_setup_program_that_cannot_start_is_a_scenario_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORGE_SCREENSHOTS_CACHE", str(tmp_path / "cache"))
    scenario = two_shot_scenario(tmp_path, setup=[{"argv": ["no-such-program-anywhere"]}])
    with pytest.raises(shots.ScenarioError, match="setup command could not start"):
        shots.run(scenario, emit=lambda _: None, isolate=lambda: None)


def test_setup_cannot_reach_the_callers_display(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    monkeypatch.setenv("KEPT", "yes")
    probe = [
        sys.executable,
        "-c",
        "import os; open('seen', 'w').write(repr(sorted(os.environ)) + open(os.environ['ALSA_CONFIG_PATH']).read())",
    ]
    shots.run_setup(
        parse(
            {
                "desk": {"width": 1, "height": 1},
                "setup": [{"argv": probe}],
                "shots": [{"name": "a", "app": {"argv": ["a"]}}],
            },
            tmp_path,
        ).setup[0],
        {"repo": str(tmp_path)},
        tmp_path,
        lambda _: None,
        alsa_config=tmp_path / "alsa.conf",
    )
    seen = (tmp_path / "seen").read_text(encoding="utf-8")
    assert "'KEPT'" in seen
    assert seen.endswith("pcm.!default { type null }\n")
    assert "'DISPLAY'" not in seen and "'WAYLAND_DISPLAY'" not in seen


def test_a_signal_left_pending_does_not_carry_into_the_next_run() -> None:
    shots.TERMINATION.pending = 15
    try:
        with shots._exit_on_termination():
            assert shots.TERMINATION.pending is None
            shots.TERMINATION.pending = 2
        assert shots.TERMINATION.pending is None
    finally:
        shots.TERMINATION.pending = None


def test_failed_setup_stops_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORGE_SCREENSHOTS_CACHE", str(tmp_path / "cache"))
    scenario = two_shot_scenario(tmp_path, setup=[{"argv": ["false"], "cwd": "{repo}"}])
    with pytest.raises(shots.ScenarioError, match="setup command failed with exit code 1: false"):
        shots.run(scenario, emit=lambda _: None, isolate=lambda: None)


def test_capture_shot_runs_services_and_the_app_on_a_desk(fake_tools: Path) -> None:  # noqa: F811
    root = fake_tools
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    writer = [sys.executable, "-c", "import sys, time; open(sys.argv[1], 'w').close(); time.sleep(60)", "{run}/ready"]
    announcer = [
        sys.executable,
        "-c",
        "import sys, time; print('up in', sys.argv[1], flush=True); time.sleep(60)",
        "{run}",
    ]
    scenario = parse(
        {
            "desk": {"width": 8, "height": 6, "scale": 2},
            "shots": [
                {
                    "name": "hero",
                    "files": [{"path": "{home}/.config/app.json", "content": '{{"scale": {scale}}}'}],
                    "services": [
                        {"name": "svc", "argv": writer, "ready": {"path": "{run}/ready", "timeout": 10}},
                        # {run} holds a '+': matched literally, not as a regex quantifier.
                        {"name": "logger", "argv": announcer, "ready": {"log": "^up in {run}$", "timeout": 10}},
                    ],
                    "app": {"argv": sleeper, "env": {"S": "{scale}"}, "window": "Fake", "startup": 0},
                    "steps": [{"key": "a"}],
                    "settle": 0,
                }
            ],
        },
        root,
    )
    run_dir = root / "shot+1"
    run_dir.mkdir()
    out = root / "hero.png"
    values = {"repo": str(root), "fixtures": str(root / "f"), "cache": str(root / "c")}
    shots.capture_shot(scenario.shots[0], values, run_dir, out)
    assert out.read_bytes().startswith(b"\x89PNG")
    assert (run_dir / "home" / ".config" / "app.json").read_text(encoding="utf-8") == '{"scale": 2}'
    assert (root / "xdo.log").read_text(encoding="utf-8").strip() == ":7 key --clearmodifiers a"

    crashing = parse(
        {
            "desk": {"width": 8, "height": 6},
            "shots": [
                {
                    "name": "x",
                    "app": {"argv": [sys.executable, "-c", "import time; time.sleep(0.3)"], "startup": 0},
                    "settle": 1,
                }
            ],
        },
        root,
    )
    (root / "shot2").mkdir()
    with pytest.raises(DeskError, match="the app exited with 0 before the capture"):
        shots.capture_shot(crashing.shots[0], values, root / "shot2", out)


def test_isolation_maps_this_user_and_brings_up_loopback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(os, "unshare", lambda flags: calls.append(("unshare", flags)), raising=False)
    monkeypatch.setattr(isolation, "loopback_up", lambda: calls.append("lo"))
    monkeypatch.setattr(isolation, "_mount", lambda *args: calls.append(("mount", args[1])))
    monkeypatch.setattr(isolation, "X11_SOCKETS", tmp_path / ".X11-unix")
    # A private /tmp (a CI job's): the directory is made here, and nothing is mounted.
    previous = os.umask(0o022)  # the usual umask, which mkdir alone would apply
    try:
        isolation.enter_private_network(tmp_path)
    finally:
        os.umask(previous)
    assert calls == [("unshare", os.CLONE_NEWUSER | os.CLONE_NEWNET), "lo"]
    assert (tmp_path / ".X11-unix").stat().st_mode & 0o7777 == 0o1777
    assert (tmp_path / "setgroups").read_text(encoding="ascii") == "deny"
    assert (tmp_path / "uid_map").read_text(encoding="ascii") == f"{os.getuid()} {os.getuid()} 1"
    assert (tmp_path / "gid_map").read_text(encoding="ascii") == f"{os.getgid()} {os.getgid()} 1"

    # Already ours (the next job): still no mount.
    calls.clear()
    isolation.enter_private_network(tmp_path)
    assert calls == [("unshare", os.CLONE_NEWUSER | os.CLONE_NEWNET), "lo"]

    # A desktop's root-owned directory: a private mount namespace puts a tmpfs over it.
    calls.clear()
    someone_else = (tmp_path / ".X11-unix").stat().st_uid + 1
    monkeypatch.setattr(os, "getuid", lambda: someone_else)
    isolation.enter_private_network(tmp_path)
    assert calls == [
        ("unshare", os.CLONE_NEWUSER | os.CLONE_NEWNET | os.CLONE_NEWNS),
        "lo",
        ("mount", Path("/")),
        ("mount", tmp_path / ".X11-unix"),
    ]


def test_isolation_failure_says_how_to_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(flags: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "unshare", refuse, raising=False)
    with pytest.raises(isolation.IsolationError, match="network = 'host'"):
        isolation.enter_private_network()


def test_mount_reports_the_kernel_error(tmp_path: Path) -> None:
    with pytest.raises(OSError, match=r"mount .*"):
        isolation._mount("tmpfs", tmp_path / "missing", "tmpfs", 0)


@pytest.mark.skipif(not hasattr(os, "unshare"), reason="needs os.unshare")
def test_isolation_really_cuts_the_network(tmp_path: Path) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import socket\n"
        "from forge.screenshots.isolation import enter_private_network\n"
        "try:\n"
        "    enter_private_network()\n"
        "except Exception as e:\n"
        "    print('unsupported', e)\n"
        "    raise SystemExit(0)\n"
        "server = socket.create_server(('127.0.0.1', 0))\n"
        "socket.create_connection(server.getsockname()).close()\n"
        "print('loopback ok')\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1', 443), timeout=2)\n"
        "    print('internet reachable')\n"
        "except OSError:\n"
        "    print('internet cut')\n",
        encoding="utf-8",
    )
    import subprocess

    src = Path(cli.__file__).resolve().parent.parent
    out = subprocess.run(
        [sys.executable, str(probe)],
        env=dict(os.environ, PYTHONPATH=str(src)),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    if out.startswith("unsupported"):
        pytest.skip(out)
    assert out.splitlines() == ["loopback ok", "internet cut"]


def test_cli_runs_the_scenario_and_reports_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["screenshots", "run", "--repo", str(tmp_path)]) == 2
    assert "cannot read" in capsys.readouterr().err
    config = tmp_path / "shots.toml"
    config.write_text(
        '[desk]\nwidth = 1\nheight = 1\n[[shots]]\nname = "a"\napp = { argv = ["a"] }\n', encoding="utf-8"
    )
    seen: list[Any] = []

    def fake_run(scenario: Any, **kw: Any) -> int:
        seen.append((scenario, kw))
        return 0

    monkeypatch.setattr(shots, "run", fake_run)
    assert (
        cli.main(["screenshots", "run", "--repo", str(tmp_path), "--config", "shots.toml", "--only", "a", "--force"])
        == 0
    )
    scenario, kwargs = seen[0]
    assert scenario.root == tmp_path.resolve()
    assert kwargs == {"force": True, "keep_run": False, "run_root": None, "changed_list": None}
    argv = ["screenshots", "run", "--repo", str(tmp_path), "--config", "shots.toml"]
    assert cli.main([*argv, "--run-dir", "runs", "--changed-list", "changed", "--keep-run"]) == 0
    assert seen[1][1] == {"force": False, "keep_run": True, "run_root": Path("runs"), "changed_list": Path("changed")}
    assert cli.main(["screenshots", "run", "--repo", str(tmp_path), "--config", "shots.toml", "--only", "b"]) == 2
    assert "unknown shot(s) b" in capsys.readouterr().err


def test_cli_explains_the_missing_extra(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import forge.screenshots

    monkeypatch.setitem(sys.modules, "PIL", None)
    for name in ("run", "images"):
        monkeypatch.delitem(sys.modules, f"forge.screenshots.{name}")
        monkeypatch.delattr(forge.screenshots, name)
    with pytest.raises(SystemExit):
        cli.main(["screenshots", "run"])
    assert "screenshots extra" in capsys.readouterr().err
