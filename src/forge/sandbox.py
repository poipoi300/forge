"""Linux isolation for evaluated harnesses and candidate programs."""

import ctypes
import os
import select
import shutil
import stat
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import IO

from forge.requirements import ConfigError

SYSTEM_MOUNTS = tuple(map(Path, ("/usr", "/bin", "/lib", "/lib64", "/etc/ssl", "/etc/pki", "/etc/resolv.conf")))
PROMPT_PATH = "/run/forge/prompt.md"
TELEMETRY_PATH = "/run/forge/io/telemetry.json"
HARNESS_PATH = "/run/forge/harness"
_PROTECTED_PATH = "/forge-evaluation"
_PROTECTED_NAMES = ("tests.json", "gate.json", "score.json")
# inotify write, attribute, close-write, move, create and delete events.
_MUTATIONS = 0xFCE
_OUTPUT_LIMIT = 1024 * 1024


@dataclass(frozen=True)
class SandboxResult:
    returncode: int | None
    stdout: bytes
    stderr: bytes
    tampered: bool
    truncated: bool
    verified: bool = False


def require_private(path: Path, workspace_root: Path, *, label: str = "evaluation bundle") -> None:
    """Reject evaluator inputs reachable from an evaluated process."""
    path = path.resolve()
    mounts = (workspace_root.resolve(), *(mount.resolve() for mount in SYSTEM_MOUNTS))
    if any(path.is_relative_to(mount) for mount in mounts):
        raise ConfigError(f"the {label} must be outside the run directory and sandbox system mounts")


def _ignore_non_files(directory: str, names: list[str]) -> set[str]:
    ignored = {".git"}
    for name in names:
        mode = (Path(directory) / name).lstat().st_mode
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
            ignored.add(name)
    return ignored


def snapshot(source: Path, destination: Path) -> None:
    """Copy candidate source without dereferencing links or opening special files."""
    shutil.copytree(source, destination, symlinks=True, ignore=_ignore_non_files)


def _watch_writes(path: Path) -> int:
    libc = ctypes.CDLL(None, use_errno=True)
    fd: int = libc.inotify_init1(os.O_CLOEXEC)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "could not initialize evaluator write monitoring")
    if libc.inotify_add_watch(fd, os.fsencode(path), _MUTATIONS) < 0:
        os.close(fd)
        raise OSError(ctypes.get_errno(), "could not watch evaluator paths")
    return fd


def _set_environment(stream: IO[bytes], variables: dict[str, str] | None) -> None:
    environment = {
        **(variables or {}),
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": "/home/forge",
        "LANG": "C.UTF-8",
    }
    for key, value in environment.items():
        stream.write(b"--setenv\0" + os.fsencode(key) + b"\0" + os.fsencode(value) + b"\0")
    stream.seek(0)


def run_isolated(
    command: tuple[str, ...],
    workspace: Path,
    timeout: float,
    *,
    payload: bytes | None = None,
    prompt: Path | None = None,
    telemetry: Path | None = None,
    harness_executable: Path | None = None,
    agent_mounts: tuple[tuple[Path, str], ...] = (),
    agent_launcher: tuple[str, ...] = (),
    variables: dict[str, str] | None = None,
    observe: Callable[[], bool] | None = None,
) -> SandboxResult:
    """Run with fresh namespaces and no mounts for any real evaluator files."""
    bwrap = shutil.which("bwrap")
    prlimit = shutil.which("prlimit")
    if bwrap is None or prlimit is None:
        raise ConfigError("evaluated runs require Linux Bubblewrap (bwrap) and prlimit")

    args = [
        bwrap,
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--new-session",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--size",
        "268435456",
        "--tmpfs",
        "/tmp",
        "--size",
        "268435456",
        "--tmpfs",
        "/home",
        "--dir",
        "/home/forge",
    ]
    for mount in SYSTEM_MOUNTS:
        args.extend(("--ro-bind-try", str(mount), str(mount)))
    if prompt is not None:
        args.extend(("--ro-bind", str(prompt), PROMPT_PATH))
    if telemetry is not None:
        args.extend(("--bind", str(telemetry), str(Path(TELEMETRY_PATH).parent)))
    if harness_executable is not None:
        args.extend(("--ro-bind", str(harness_executable), HARNESS_PATH))
        if not agent_launcher:
            args.extend(("--argv0", command[0]))
        command = (*agent_launcher, HARNESS_PATH, *command[1:])
    for source, target in agent_mounts:
        args.extend(("--ro-bind", str(source), target))
    with (
        TemporaryDirectory(prefix="forge-watch-") as directory,
        TemporaryFile() as stdout,
        TemporaryFile() as stderr,
        TemporaryFile() as environment,
    ):
        _set_environment(environment, variables)
        watch = Path(directory)
        # Decoys let the host observe writes, including create-then-delete.
        # They contain no evaluator data and are discarded after each invocation.
        for name in _PROTECTED_NAMES:
            (watch / name).touch()
        fd = _watch_writes(watch)
        try:
            args.extend(("--bind", directory, _PROTECTED_PATH, "--bind", str(workspace), "/workspace"))
            args.extend(
                ("--args", str(environment.fileno()), "--remount-ro", "/", "--chdir", "/workspace", "--", *command)
            )
            returncode = None
            verified = False
            try:
                with subprocess.Popen(
                    [prlimit, "--fsize=67108864", "--", *args],
                    cwd="/",
                    env={},
                    pass_fds=(environment.fileno(),),
                    stdin=subprocess.DEVNULL if payload is None else subprocess.PIPE,
                    stdout=stdout,
                    stderr=stderr,
                ) as process:
                    try:
                        if observe is None:
                            process.communicate(input=payload, timeout=timeout)
                            returncode = process.returncode
                        else:
                            verified = observe()
                    finally:
                        if process.poll() is None:
                            process.kill()
            except subprocess.TimeoutExpired:
                pass
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            tampered = bool(poller.poll(0))
        finally:
            os.close(fd)

        stdout.seek(0)
        stderr.seek(0)
        output = stdout.read(_OUTPUT_LIMIT + 1)
        errors = stderr.read(_OUTPUT_LIMIT)
    return SandboxResult(returncode, output[:_OUTPUT_LIMIT], errors, tampered, len(output) > _OUTPUT_LIMIT, verified)


def verify_sandbox(workspace_root: Path) -> None:
    """Fail before any harness runs if the isolation cannot start."""
    workspace_root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=workspace_root) as directory:
        result = run_isolated(("/bin/true",), Path(directory), 10)
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()
        raise ConfigError(f"could not start the evaluation sandbox: {detail}")
