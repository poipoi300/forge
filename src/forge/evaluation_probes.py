"""Evaluator-owned probes of CLI commands and HTTP endpoints."""

import http.client
import json
import os
import signal
import socket
import stat
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from string import Formatter
from urllib.parse import quote

from forge.requirements import ConfigError
from forge.sandbox import run_isolated

ENTRYPOINT = "forge-app"
_CASE_TIMEOUT = 30
_MAX_RESPONSE = 1024 * 1024
_SOCKET = ".forge-probe.sock"


def strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or not all(isinstance(item, str) and item for item in value):
        raise ConfigError("expected a non-empty array of non-empty strings")
    return tuple(value)


def paths(value: object) -> tuple[str, ...]:
    names = strings(value)
    for name in names:
        parsed = PurePosixPath(name)
        if parsed.is_absolute() or ".." in parsed.parts or parsed.as_posix() != name or name == "." or "\0" in name:
            raise ConfigError(f"expected a normalized workspace-relative file path, got {name!r}")
    return names


def candidate_file(workspace: Path, name: str) -> Path | None:
    path = workspace / name
    try:
        if path.resolve() == path and stat.S_ISREG(path.lstat().st_mode):
            return path
    except (OSError, RuntimeError):
        pass
    return None


def _mapping(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or any(
        not isinstance(key, str) or not isinstance(val, str) for key, val in value.items()
    ):
        raise ConfigError("expected a JSON object with string values")
    return value


def encode(value: object) -> str:
    return json.dumps(value, sort_keys=True, allow_nan=False)


def invalid_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant {value}")


def _matches(data: bytes, expected: object) -> bool:
    if len(data) > _MAX_RESPONSE:
        return False
    try:
        return encode(json.loads(data, parse_constant=invalid_constant)) == encode(expected)
    except (ValueError, RecursionError):
        return False


@dataclass(frozen=True)
class Command:
    args: tuple[str, ...]
    json: object = None
    check_json: bool = False
    contains: dict[str, str] = field(default_factory=dict)
    excludes: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    status: int
    body: object = None
    json: object = None
    check_json: bool = False
    headers: dict[str, str] = field(default_factory=dict)
    response_headers: dict[str, str] = field(default_factory=dict)
    capture: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Case:
    commands: tuple[Command, ...] = ()
    sessions: tuple[tuple[Request, ...], ...] = ()
    files: dict[str, str] = field(default_factory=dict)


def _command(raw: object) -> Command:
    if not isinstance(raw, dict) or "args" not in raw or set(raw) - {"args", "json", "contains", "excludes"}:
        raise ConfigError("commands need args and may specify expected json and file contents")
    contains = _mapping(raw.get("contains", {}))
    excludes = _mapping(raw.get("excludes", {}))
    if contains or excludes:
        paths([*contains, *excludes])
    return Command(strings(raw["args"]), raw.get("json"), "json" in raw, contains, excludes)


def _request(raw: object) -> Request:
    if not isinstance(raw, dict) or set(raw) - {
        "method",
        "path",
        "status",
        "body",
        "json",
        "headers",
        "response_headers",
        "capture",
    }:
        raise ConfigError("invalid HTTP request probe")
    method, path, status = raw.get("method"), raw.get("path"), raw.get("status")
    if not isinstance(method, str) or not method or not isinstance(path, str) or not path.startswith("/"):
        raise ConfigError("HTTP request probes need a method and absolute URL path")
    if type(status) is not int or not 100 <= status <= 599:
        raise ConfigError("HTTP request probes need an expected status in 100..599")
    return Request(
        method,
        path,
        status,
        raw.get("body"),
        raw.get("json"),
        "json" in raw,
        _mapping(raw.get("headers", {})),
        _mapping(raw.get("response_headers", {})),
        _mapping(raw.get("capture", {})),
    )


def _sessions(raw: list[list[object]]) -> tuple[tuple[Request, ...], ...]:
    sessions = tuple(tuple(_request(step) for step in session) for session in raw)
    captured: set[str] = set()
    for session in sessions:
        for step in session:
            try:
                fields = tuple(Formatter().parse(step.path))
            except ValueError as e:
                raise ConfigError(f"invalid HTTP path template {step.path!r}") from e
            for _, name, spec, conversion in fields:
                if name is not None and (name not in captured or spec or conversion):
                    raise ConfigError(f"invalid or uncaptured field {name!r} in HTTP path {step.path!r}")
            if any(not alias.isidentifier() for alias in step.capture):
                raise ConfigError("HTTP capture aliases must be identifiers")
            captured.update(step.capture)
    return sessions


def parse_case(raw: object) -> Case:
    if not isinstance(raw, dict) or set(raw) - {"commands", "sessions", "files"}:
        raise ConfigError("a case needs command probes or HTTP sessions")
    files = _mapping(raw.get("files", {}))
    if files:
        paths(list(files))
    if "commands" in raw and "sessions" not in raw:
        commands = raw["commands"]
        if isinstance(commands, list) and commands:
            return Case(commands=tuple(_command(command) for command in commands), files=files)
    if "sessions" in raw and "commands" not in raw:
        sessions = raw["sessions"]
        if (
            isinstance(sessions, list)
            and sessions
            and all(isinstance(session, list) and session for session in sessions)
        ):
            return Case(sessions=_sessions(sessions), files=files)
    raise ConfigError("a case needs a non-empty commands or sessions array")


class _UnixHTTP(http.client.HTTPConnection):
    def __init__(self, target: Path, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self.target = target

    def connect(self) -> None:
        # Pin the socket inode before connect. Candidate code may replace its
        # workspace pathname with a link to an unrelated host service.
        fd = os.open(self.target, os.O_PATH | os.O_NOFOLLOW)
        try:
            if not stat.S_ISSOCK(os.fstat(fd).st_mode):
                raise OSError("candidate service did not create a Unix socket")
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(self.timeout)
                connection.connect(f"/proc/self/fd/{fd}")
                self.sock = connection.dup()
        finally:
            os.close(fd)


def _wait_for_server(target: Path, deadline: float) -> bool:
    while time.monotonic() < deadline:
        client = _UnixHTTP(target, max(0.01, deadline - time.monotonic()))
        try:
            client.connect()
        except (FileNotFoundError, ConnectionRefusedError):
            time.sleep(0.02)
        except OSError:
            return False
        else:
            return True
        finally:
            client.close()
    return False


def _check_http(target: Path, session: tuple[Request, ...], captured: dict[str, str], deadline: float) -> bool:
    if not _wait_for_server(target, deadline):
        return False
    for request in session:
        client = _UnixHTTP(target, max(0.01, deadline - time.monotonic()))
        path = request.path.format_map(captured)
        headers = request.headers
        body = None
        if request.body is not None:
            headers = {"Content-Type": "application/json", **headers}
            body = encode(request.body).encode()
        try:
            client.request(request.method, path, body=body, headers=headers)
            with client.getresponse() as response:
                if response.status != request.status or any(
                    response.getheader(name) != expected for name, expected in request.response_headers.items()
                ):
                    return False
                if request.check_json or request.capture:
                    data = response.read(_MAX_RESPONSE + 1)
                    if request.check_json and not _matches(data, request.json):
                        return False
                    if request.capture:
                        if len(data) > _MAX_RESPONSE:
                            return False
                        value = json.loads(data, parse_constant=invalid_constant)
                        if not isinstance(value, dict):
                            return False
                        for alias, member in request.capture.items():
                            part = value.get(member)
                            if not isinstance(part, str) or not part:
                                return False
                            captured[alias] = quote(part, safe="")
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            return False
        finally:
            client.close()
    return True


def _alarm(_number: int, _frame: object) -> None:
    raise subprocess.TimeoutExpired("candidate HTTP session", _CASE_TIMEOUT)


def _http_observer(target: Path, session: tuple[Request, ...], captured: dict[str, str]) -> Callable[[], bool]:
    def observe() -> bool:
        original = signal.signal(signal.SIGALRM, _alarm)
        signal.setitimer(signal.ITIMER_REAL, _CASE_TIMEOUT)
        try:
            return _check_http(target, session, captured, time.monotonic() + _CASE_TIMEOUT)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, original)

    return observe


def _matches_files(candidate: Path, files: dict[str, str], *, contains: bool) -> bool:
    for name, text in files.items():
        path = candidate_file(candidate, name)
        if path is None or path.stat().st_size > _MAX_RESPONSE or (text.encode() in path.read_bytes()) != contains:
            return False
    return True


def run_probes(candidate: Path, case: Case) -> tuple[bool, bool]:
    """Return case success and whether the candidate touched protected paths."""
    for name, content in case.files.items():
        path = candidate / name
        if path.resolve() != path or (path.exists() and candidate_file(candidate, name) is None):
            return False, False
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    for command in case.commands:
        result = run_isolated((f"./{ENTRYPOINT}", *command.args), candidate, _CASE_TIMEOUT)
        if result.tampered:
            return False, True
        if result.returncode != 0 or result.truncated:
            return False, False
        if command.check_json and not _matches(result.stdout, command.json):
            return False, False
        if not _matches_files(candidate, command.contains, contains=True) or not _matches_files(
            candidate,
            command.excludes,
            contains=False,
        ):
            return False, False

    target = candidate / _SOCKET
    captured: dict[str, str] = {}
    for session in case.sessions:
        target.unlink(missing_ok=True)
        result = run_isolated(
            (f"./{ENTRYPOINT}", "serve", "--unix-socket", _SOCKET),
            candidate,
            _CASE_TIMEOUT,
            observe=_http_observer(target, session, captured),
        )
        if result.tampered:
            return False, True
        if not result.verified:
            return False, False
    return True, False
