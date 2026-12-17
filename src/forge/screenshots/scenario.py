"""Screenshot scenarios: the TOML a project keeps beside the images it publishes.

A scenario names fixtures to download, setup commands to build the app, and shots.
Each shot starts its services and app on a fresh private desk, replays input steps,
and captures the output. Strings may use templates such as ``{repo}`` and ``{port}``;
``{{`` and ``}}`` stand for literal braces, and a lone brace is an error.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast

DEFAULT_CONFIG = Path("docs/screenshots/screenshots.toml")

# Known before any shot starts, so setup commands and fixture paths may use them.
SETUP_KEYS = frozenset({"repo", "fixtures", "cache"})
# Known once a shot's desk is up.
SHOT_KEYS = SETUP_KEYS | {"run", "home", "xdg", "port", "scale", "width", "height"}

_TEMPLATE = re.compile(r"\{\{|\}\}|\{([a-z_]*)\}|[{}]")
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")


class ScenarioError(ValueError):
    """The scenario file is malformed; the message names the offending entry."""


# Services may not take the names of the processes every desk starts itself.
RESERVED_SERVICE_NAMES = frozenset({"app", "sway"})


def _lone_brace(token: str, text: str) -> ScenarioError:
    return ScenarioError(f"lone {token!r} in {text!r}; write {token * 2!r} for a literal brace")


def template_keys(text: str) -> set[str]:
    keys = set()
    for match in _TEMPLATE.finditer(text):
        token = match.group(0)
        if token in ("{", "}"):
            raise _lone_brace(token, text)
        if token not in ("{{", "}}"):
            keys.add(match.group(1))
    return keys


def expand(text: str, values: Mapping[str, str], quote: Callable[[str], str] = str) -> str:
    """Fill in `text`'s templates; `quote` escapes each value (re.escape for a regex)."""

    def substitute(match: re.Match[str]) -> str:
        token = match.group(0)
        if token in ("{{", "}}"):
            return token[0]
        if token in ("{", "}"):
            raise _lone_brace(token, text)
        key = match.group(1)
        if key not in values:
            raise ScenarioError(f"unknown template {token} in {text!r}")
        return quote(values[key])

    return _TEMPLATE.sub(substitute, text)


@dataclass(frozen=True)
class Threshold:
    """A capture replaces the committed image only when it differs beyond this."""

    pixel_tolerance: int = 16
    max_changed_fraction: float = 0.002


ImageFormat = Literal["png", "webp", "jpeg"]
EXTENSIONS: dict[str, str] = {"png": "png", "webp": "webp", "jpeg": "jpg"}


@dataclass(frozen=True)
class Encoding:
    """How published images are written: lossless PNG, or lossy WebP/JPEG at `quality` to keep photos small."""

    format: ImageFormat = "png"
    quality: int = 90

    @property
    def extension(self) -> str:
        return EXTENSIONS[self.format]


@dataclass(frozen=True)
class DeskSpec:
    width: int
    height: int
    scale: float = 1.0
    display: Literal["x11", "wayland"] = "x11"
    renderer: str = "gles2"


@dataclass(frozen=True)
class Fixture:
    url: str
    sha256: str
    dest: str


@dataclass(frozen=True)
class Command:
    argv: tuple[str, ...]
    env: Mapping[str, str]
    cwd: str | None = None


@dataclass(frozen=True)
class Ready:
    kind: Literal["path", "port", "log"]
    value: str
    timeout: float = 60.0


@dataclass(frozen=True)
class Service:
    name: str
    command: Command
    ready: Ready | None


@dataclass(frozen=True)
class App:
    command: Command
    window: str | None
    timeout: float = 90.0
    # Toolkits map the window before they handle input; steps start after this pause.
    startup: float = 3.0


@dataclass(frozen=True)
class SeedFile:
    path: str
    content: str


@dataclass(frozen=True)
class Key:
    keys: tuple[str, ...]
    gap: float = 0.35


@dataclass(frozen=True)
class Type:
    text: str


@dataclass(frozen=True)
class Wait:
    seconds: float


@dataclass(frozen=True)
class Move:
    x: int
    y: int


@dataclass(frozen=True)
class Click:
    x: int
    y: int
    button: int = 1


@dataclass(frozen=True)
class Drag:
    start: tuple[int, int]
    end: tuple[int, int]
    button: int = 1


@dataclass(frozen=True)
class Look:
    """Drag with the right button in small relative moves, for mouse-look cameras."""

    dx: int
    dy: int
    at: tuple[int, int] | None = None


@dataclass(frozen=True)
class Hold:
    key: str
    seconds: float


Step = Key | Type | Wait | Move | Click | Drag | Look | Hold


@dataclass(frozen=True)
class Shot:
    name: str
    desk: DeskSpec
    app: App
    files: tuple[SeedFile, ...] = ()
    services: tuple[Service, ...] = ()
    steps: tuple[Step, ...] = ()
    settle: float = 1.0


@dataclass(frozen=True)
class Scenario:
    root: Path
    output_dir: Path
    network: Literal["isolated", "host"]
    encoding: Encoding
    threshold: Threshold
    fixtures: tuple[Fixture, ...]
    setup: tuple[Command, ...]
    shots: tuple[Shot, ...]


class _Table:
    """One TOML table read key by key; leftover keys are reported as unknown."""

    def __init__(self, raw: object, where: str) -> None:
        if not isinstance(raw, dict):
            raise ScenarioError(f"{where}: expected a table")
        self.raw: dict[str, Any] = dict(raw)
        self.where = where

    def _get(self, key: str, kinds: tuple[type, ...], default: Any) -> Any:
        if key not in self.raw:
            if default is _REQUIRED:
                raise ScenarioError(f"{self.where}: missing {key!r}")
            return default
        value = self.raw.pop(key)
        if isinstance(value, bool) or not isinstance(value, kinds):
            raise ScenarioError(f"{self.where}.{key}: expected {' or '.join(k.__name__ for k in kinds)}")
        return value

    def text(self, key: str, default: Any = None) -> Any:
        return self._get(key, (str,), default)

    def integer(self, key: str, default: Any = None) -> Any:
        return self._get(key, (int,), default)

    def number(self, key: str, default: Any = None) -> Any:
        value = self._get(key, (int, float), default)
        return float(value) if value is not None else None

    def table(self, key: str) -> _Table | None:
        return _Table(self.raw.pop(key), f"{self.where}.{key}") if key in self.raw else None

    def tables(self, key: str) -> list[_Table]:
        items = self.raw.pop(key, [])
        if not isinstance(items, list):
            raise ScenarioError(f"{self.where}.{key}: expected an array of tables")
        return [_Table(item, f"{self.where}.{key}[{i}]") for i, item in enumerate(items)]

    def strings(self, key: str, default: Any = None) -> Any:
        value = self._get(key, (list,), default)
        if value is not None and not all(isinstance(v, str) for v in value):
            raise ScenarioError(f"{self.where}.{key}: expected an array of strings")
        return value

    def integers(self, key: str, count: int) -> tuple[int, ...] | None:
        value = self._get(key, (list,), None)
        if value is None:
            return None
        if len(value) != count or not all(isinstance(v, int) and not isinstance(v, bool) for v in value):
            raise ScenarioError(f"{self.where}.{key}: expected {count} integers")
        return tuple(value)

    def env(self) -> dict[str, str]:
        env = self.table("env")
        if env is None:
            return {}
        if not all(isinstance(v, str) for v in env.raw.values()):
            raise ScenarioError(f"{env.where}: values must be strings")
        values: dict[str, str] = env.raw
        return dict(values)

    def done(self) -> None:
        if self.raw:
            raise ScenarioError(f"{self.where}: unknown key(s) {', '.join(sorted(self.raw))}")


_REQUIRED: Any = object()


def _check_templates(where: str, texts: list[str], allowed: frozenset[str]) -> None:
    for text in texts:
        unknown = template_keys(text) - allowed
        if unknown:
            raise ScenarioError(f"{where}: unknown template(s) {', '.join(sorted(unknown))} in {text!r}")


def _command(table: _Table, allowed: frozenset[str]) -> Command:
    argv = table.strings("argv", _REQUIRED)
    if not argv:
        raise ScenarioError(f"{table.where}.argv: must not be empty")
    command = Command(tuple(argv), table.env(), table.text("cwd"))
    texts = [*command.argv, *command.env.values(), *([command.cwd] if command.cwd else [])]
    _check_templates(table.where, texts, allowed)
    return command


def _ready(table: _Table) -> Ready:
    kinds = [kind for kind in ("path", "port", "log") if kind in table.raw]
    if len(kinds) != 1:
        raise ScenarioError(f"{table.where}: give exactly one of path, port or log")
    kind = kinds[0]
    value = str(table._get(kind, (int, str), _REQUIRED)) if kind == "port" else table.text(kind)
    ready = Ready(kind, value, table.number("timeout", 60.0))
    _check_templates(table.where, [ready.value], SHOT_KEYS)
    if kind == "log":
        try:
            # Template values are matched literally, so any stand-in shows whether the pattern compiles.
            re.compile(expand(value, dict.fromkeys(SHOT_KEYS, "x"), re.escape))
        except re.error as e:
            raise ScenarioError(f"{table.where}.log: {e}") from e
    table.done()
    return ready


def _step(table: _Table) -> Step:
    for kind in ("key", "keys", "type", "wait", "move", "click", "drag", "look", "hold"):
        if kind in table.raw:
            break
    else:
        raise ScenarioError(f"{table.where}: unknown step {sorted(table.raw)}")
    step: Step
    if kind == "key":
        step = Key((table.text("key"),), table.number("gap", 0.35))
    elif kind == "keys":
        keys = table.strings("keys")
        if not keys:
            raise ScenarioError(f"{table.where}.keys: must not be empty")
        step = Key(tuple(keys), table.number("gap", 0.35))
    elif kind == "type":
        step = Type(table.text("type"))
    elif kind == "wait":
        step = Wait(table.number("wait"))
    elif kind == "move":
        x, y = table.integers("move", 2) or ()
        step = Move(x, y)
    elif kind == "click":
        x, y = table.integers("click", 2) or ()
        step = Click(x, y, table.integer("button", 1))
    elif kind == "drag":
        x1, y1, x2, y2 = table.integers("drag", 4) or ()
        step = Drag((x1, y1), (x2, y2), table.integer("button", 1))
    elif kind == "look":
        dx, dy = table.integers("look", 2) or ()
        at = table.integers("at", 2)
        step = Look(dx, dy, (at[0], at[1]) if at else None)
    else:
        step = Hold(table.text("hold"), table.number("seconds", _REQUIRED))
    table.done()
    return step


def _desk(table: _Table | None, base: DeskSpec | None) -> DeskSpec:
    if table is None:
        if base is None:
            raise ScenarioError("missing [desk] with width and height")
        return base
    width = table.integer("width", base.width if base else _REQUIRED)
    height = table.integer("height", base.height if base else _REQUIRED)
    scale = table.number("scale", base.scale if base else 1.0)
    display = table.text("display", base.display if base else "x11")
    renderer = table.text("renderer", base.renderer if base else "gles2")
    if display not in ("x11", "wayland"):
        raise ScenarioError(f"{table.where}.display: expected 'x11' or 'wayland'")
    if width <= 0 or height <= 0 or scale <= 0:
        raise ScenarioError(f"{table.where}: width, height and scale must be positive")
    table.done()
    return DeskSpec(width, height, scale, cast(Literal["x11", "wayland"], display), renderer)


def _shot(table: _Table, desk: DeskSpec) -> Shot:
    name = table.text("name", _REQUIRED)
    if not _NAME.fullmatch(name):
        raise ScenarioError(f"{table.where}.name: use lowercase letters, digits, '-' and '_'")
    overrides = {k: table.raw.pop(k) for k in ("width", "height", "scale", "display", "renderer") if k in table.raw}
    shot_desk = _desk(_Table(overrides, table.where), desk) if overrides else desk
    files = []
    for entry in table.tables("files"):
        seed = SeedFile(entry.text("path", _REQUIRED), entry.text("content", ""))
        _check_templates(entry.where, [seed.path, seed.content], SHOT_KEYS)
        entry.done()
        files.append(seed)
    services: list[Service] = []
    for entry in table.tables("services"):
        service_name = entry.text("name", _REQUIRED)
        if not _NAME.fullmatch(service_name) or service_name in RESERVED_SERVICE_NAMES:
            raise ScenarioError(
                f"{entry.where}.name: use lowercase letters, digits, '-' and '_', other than 'app' and 'sway'"
            )
        if any(service.name == service_name for service in services):
            raise ScenarioError(f"{entry.where}.name: another service is already named {service_name!r}")
        ready_table = entry.table("ready")
        services.append(Service(service_name, _command(entry, SHOT_KEYS), _ready(ready_table) if ready_table else None))
        entry.done()
    app_table = table.table("app")
    if app_table is None:
        raise ScenarioError(f"{table.where}: missing 'app'")
    app = App(
        _command(app_table, SHOT_KEYS),
        app_table.text("window"),
        app_table.number("timeout", 90.0),
        app_table.number("startup", 3.0),
    )
    app_table.done()
    steps = tuple(_step(entry) for entry in table.tables("steps"))
    if steps and shot_desk.display != "x11":
        raise ScenarioError(f"{table.where}: input steps need display = 'x11'")
    settle = table.number("settle", 1.0)
    table.done()
    return Shot(name, shot_desk, app, tuple(files), tuple(services), steps, settle)


def _fixture(table: _Table) -> Fixture:
    fixture = Fixture(table.text("url", _REQUIRED), table.text("sha256", _REQUIRED), table.text("dest", _REQUIRED))
    table.done()
    if not fixture.url.startswith("https://"):
        raise ScenarioError(f"{table.where}.url: must be https")
    if not _SHA256.fullmatch(fixture.sha256):
        raise ScenarioError(f"{table.where}.sha256: expected 64 lowercase hex digits")
    dest = PurePosixPath(fixture.dest)
    if dest.is_absolute() or ".." in dest.parts or not dest.parts:
        raise ScenarioError(f"{table.where}.dest: must be a relative path inside the fixtures directory")
    return fixture


def parse(data: Mapping[str, Any], root: Path) -> Scenario:
    top = _Table(dict(data), "scenario")
    output = Path(top.text("output_dir", "docs/screenshots"))
    if output.is_absolute() or ".." in output.parts or not output.parts:
        raise ScenarioError("scenario.output_dir: must name a directory inside the repository, not its root")
    network = top.text("network", "isolated")
    if network not in ("isolated", "host"):
        raise ScenarioError("scenario.network: expected 'isolated' or 'host'")
    image_format = top.text("format", "png")
    if image_format not in EXTENSIONS:
        raise ScenarioError("scenario.format: expected 'png', 'webp' or 'jpeg'")
    encoding = Encoding(cast(ImageFormat, image_format), top.integer("quality", 90))
    if not 1 <= encoding.quality <= 100:
        raise ScenarioError("scenario.quality: expected 1-100")
    desk = _desk(top.table("desk"), None)
    threshold_table = top.table("threshold")
    threshold = Threshold()
    if threshold_table:
        threshold = Threshold(
            threshold_table.integer("pixel_tolerance", threshold.pixel_tolerance),
            threshold_table.number("max_changed_fraction", threshold.max_changed_fraction),
        )
        threshold_table.done()
        if not 0 <= threshold.pixel_tolerance <= 255 or not 0 <= threshold.max_changed_fraction <= 1:
            raise ScenarioError("scenario.threshold: pixel_tolerance is 0-255, max_changed_fraction is 0-1")
    fixtures = tuple(_fixture(entry) for entry in top.tables("fixtures"))
    setup = []
    for entry in top.tables("setup"):
        setup.append(_command(entry, SETUP_KEYS))
        entry.done()
    shots = tuple(_shot(entry, desk) for entry in top.tables("shots"))
    top.done()
    if not shots:
        raise ScenarioError("scenario: no [[shots]]")
    names = [shot.name for shot in shots]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ScenarioError(f"scenario: duplicate shot name(s) {', '.join(duplicates)}")
    return Scenario(
        root,
        root / output,
        cast(Literal["isolated", "host"], network),
        encoding,
        threshold,
        fixtures,
        tuple(setup),
        shots,
    )


def load(path: Path, root: Path) -> Scenario:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise ScenarioError(f"cannot read {path}: {e.strerror}") from e
    except tomllib.TOMLDecodeError as e:
        raise ScenarioError(f"{path}: {e}") from e
    return parse(data, root)


def select(scenario: Scenario, names: list[str]) -> Scenario:
    if not names:
        return scenario
    known = {shot.name for shot in scenario.shots}
    unknown = sorted(set(names) - known)
    if unknown:
        raise ScenarioError(f"unknown shot(s) {', '.join(unknown)}; known: {', '.join(sorted(known))}")
    return replace(scenario, shots=tuple(shot for shot in scenario.shots if shot.name in names))
