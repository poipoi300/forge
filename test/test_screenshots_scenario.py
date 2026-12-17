"""Screenshot scenarios parse strictly and expand templates exactly."""

import re
from pathlib import Path
from typing import Any

import pytest

from forge.screenshots.scenario import (
    Click,
    Drag,
    Hold,
    Key,
    Look,
    Move,
    Ready,
    ScenarioError,
    Type,
    Wait,
    expand,
    load,
    parse,
    select,
    template_keys,
)

SHA = "a" * 64


def scenario(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "desk": {"width": 800, "height": 600, "scale": 2},
        "shots": [{"name": "hero", "app": {"argv": ["{repo}/app", "--scale", "{scale}"], "window": "App"}}],
    }
    data.update(overrides)
    return data


def test_a_full_scenario_parses(tmp_path: Path) -> None:
    data = scenario(
        output_dir="images",
        format="webp",
        quality=85,
        network="host",
        threshold={"pixel_tolerance": 8, "max_changed_fraction": 0.01},
        fixtures=[{"url": "https://example.org/a.jpg", "sha256": SHA, "dest": "books/a/01.jpg"}],
        setup=[{"argv": ["cargo", "build"], "env": {"CARGO_TARGET_DIR": "{cache}/target"}, "cwd": "{repo}"}],
        shots=[
            {
                "name": "hero",
                "height": 700,
                "files": [{"path": "{home}/.config/app/state.json", "content": '{{"port": {port}}}'}],
                "services": [
                    {"name": "host", "argv": ["{repo}/host", "--port", "{port}"], "ready": {"port": 8080}},
                    {"name": "daemon", "argv": ["daemon"], "ready": {"path": "{xdg}/daemon.sock", "timeout": 5}},
                    {"name": "logger", "argv": ["logger"], "ready": {"log": "listening on \\d+"}},
                    {"name": "plain", "argv": ["plain"]},
                    {"name": "templated", "argv": ["t"], "ready": {"port": "{port}"}},
                ],
                "app": {"argv": ["{repo}/app"], "env": {"SCALE": "{scale}"}, "window": "App", "timeout": 30},
                "steps": [
                    {"key": "ctrl+2"},
                    {"keys": ["f", "f"], "gap": 0.08},
                    {"type": "filmstrip"},
                    {"wait": 0.5},
                    {"move": [1, 2]},
                    {"click": [3, 4], "button": 3},
                    {"drag": [1, 2, 3, 4]},
                    {"look": [-300, 0]},
                    {"look": [10, 20], "at": [5, 6]},
                    {"hold": "s", "seconds": 0.2},
                ],
                "settle": 2,
            },
            {"name": "second", "app": {"argv": ["app"]}},
        ],
    )
    parsed = parse(data, tmp_path)
    assert parsed.output_dir == tmp_path / "images"
    assert parsed.network == "host"
    assert (parsed.encoding.format, parsed.encoding.quality, parsed.encoding.extension) == ("webp", 85, "webp")
    assert parsed.threshold.pixel_tolerance == 8
    assert parsed.fixtures[0].dest == "books/a/01.jpg"
    assert parsed.setup[0].env == {"CARGO_TARGET_DIR": "{cache}/target"}
    hero, second = parsed.shots
    assert (hero.desk.width, hero.desk.height, hero.desk.scale) == (800, 700, 2.0)
    assert second.desk.height == 600
    assert [service.ready for service in hero.services] == [
        Ready("port", "8080"),
        Ready("path", "{xdg}/daemon.sock", 5.0),
        Ready("log", "listening on \\d+"),
        None,
        Ready("port", "{port}"),
    ]
    assert hero.app.timeout == 30.0
    assert second.app.window is None
    assert hero.steps == (
        Key(("ctrl+2",)),
        Key(("f", "f"), 0.08),
        Type("filmstrip"),
        Wait(0.5),
        Move(1, 2),
        Click(3, 4, 3),
        Drag((1, 2), (3, 4)),
        Look(-300, 0),
        Look(10, 20, (5, 6)),
        Hold("s", 0.2),
    )
    assert hero.settle == 2.0


def test_templates_expand_and_escape_braces() -> None:
    assert expand("{repo}/x {{literal}} }}", {"repo": "/r"}) == "/r/x {literal} }"
    assert template_keys("{a} {{b}} {c}") == {"a", "c"}
    with pytest.raises(ScenarioError, match=r"unknown template \{nope\}"):
        expand("{nope}", {})
    # A lone brace used to pass through unchanged while '}}' collapsed, silently breaking JSON.
    with pytest.raises(ScenarioError, match=r"lone '\}'"):
        expand('{{"a": {{"b": 1}}}', {})
    assert expand("^up in {run}$", {"run": "/t/shot+1"}, re.escape) == "^up in /t/shot\\+1$"


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"shots": []}, "missing \\[desk\\]"),
        (scenario(shots=[]), "no \\[\\[shots\\]\\]"),
        (scenario(extra=1), "unknown key\\(s\\) extra"),
        (scenario(output_dir="/abs"), "output_dir: must name a directory inside the repository"),
        (scenario(output_dir="../up"), "output_dir: must name a directory inside the repository"),
        # The workflow commits what lands in output_dir: never the whole checkout.
        (scenario(output_dir="."), "output_dir: must name a directory inside the repository, not its root"),
        (scenario(output_dir=""), "output_dir: must name a directory inside the repository, not its root"),
        (scenario(shots=[{"name": "a", "app": {"argv": ["{"]}}]), "lone '\\{' in '\\{'; write '\\{\\{'"),
        (
            scenario(shots=[{"name": "a", "app": {"argv": ["a"]}, "files": [{"path": "p", "content": '{"a": 1}}'}]}]),
            "lone '\\{'",
        ),
        (
            scenario(shots=[{"name": "a", "app": {"argv": ["a"]}, "services": [{"name": "app", "argv": ["s"]}]}]),
            "other than 'app' and 'sway'",
        ),
        (
            scenario(shots=[{"name": "a", "app": {"argv": ["a"]}, "services": [{"name": "../x", "argv": ["s"]}]}]),
            "services\\[0\\].name: use lowercase",
        ),
        (
            scenario(
                shots=[
                    {
                        "name": "a",
                        "app": {"argv": ["a"]},
                        "services": [{"name": "s", "argv": ["s"]}, {"name": "s", "argv": ["t"]}],
                    }
                ]
            ),
            "another service is already named 's'",
        ),
        (scenario(network="none"), "network: expected"),
        (scenario(format="gif"), "format: expected"),
        (scenario(quality=0), "quality: expected 1-100"),
        (scenario(desk={"width": 1}), "missing 'height'"),
        (scenario(desk={"width": 0, "height": 1}), "must be positive"),
        (scenario(desk={"width": 1, "height": 1, "display": "x12"}), "display: expected"),
        (scenario(desk={"width": True, "height": 1}), "width: expected int"),
        (scenario(desk=[1]), "expected a table"),
        (scenario(threshold={"pixel_tolerance": 300}), "pixel_tolerance is 0-255"),
        (scenario(fixtures=[{"url": "http://x", "sha256": SHA, "dest": "a"}]), "url: must be https"),
        (scenario(fixtures=[{"url": "https://x", "sha256": "abc", "dest": "a"}]), "sha256: expected 64"),
        (scenario(fixtures=[{"url": "https://x", "sha256": SHA, "dest": "../a"}]), "dest: must be a relative"),
        (scenario(fixtures={"url": 1}), "expected an array of tables"),
        (scenario(setup=[{"argv": ["build", "{home}"]}]), "unknown template\\(s\\) home"),
        (scenario(setup=[{"argv": []}]), "argv: must not be empty"),
        (scenario(setup=[{"argv": "build"}]), "argv: expected list"),
        (scenario(setup=[{"argv": [1]}]), "argv: expected an array of strings"),
        (scenario(setup=[{"argv": ["a"], "env": {"A": 1}}]), "values must be strings"),
        (scenario(shots=[{"name": "Hero!", "app": {"argv": ["a"]}}]), "name: use lowercase"),
        (scenario(shots=[{"name": "a"}]), "missing 'app'"),
        (scenario(shots=[{"name": "a", "app": {"argv": ["a"]}}, {"name": "a", "app": {"argv": ["b"]}}]), "duplicate"),
        (
            scenario(shots=[{"name": "a", "display": "wayland", "app": {"argv": ["a"]}, "steps": [{"key": "a"}]}]),
            "input steps need display = 'x11'",
        ),
        (scenario(shots=[{"name": "a", "app": {"argv": ["a"]}, "steps": [{"jump": 1}]}]), "unknown step"),
        (scenario(shots=[{"name": "a", "app": {"argv": ["a"]}, "steps": [{"keys": []}]}]), "keys: must not be empty"),
        (scenario(shots=[{"name": "a", "app": {"argv": ["a"]}, "steps": [{"click": [1]}]}]), "expected 2 integers"),
        (scenario(shots=[{"name": "a", "app": {"argv": ["a"]}, "steps": [{"hold": "s"}]}]), "missing 'seconds'"),
        (scenario(shots=[{"name": "a", "app": {"argv": ["a"]}, "steps": [{"key": "a", "x": 1}]}]), "unknown key"),
        (
            scenario(
                shots=[{"name": "a", "app": {"argv": ["a"]}, "services": [{"name": "s", "argv": ["s"], "ready": {}}]}]
            ),
            "exactly one of path, port or log",
        ),
        (
            scenario(
                shots=[
                    {
                        "name": "a",
                        "app": {"argv": ["a"]},
                        "services": [{"name": "s", "argv": ["s"], "ready": {"log": "("}}],
                    }
                ]
            ),
            "log: missing",
        ),
        (
            scenario(shots=[{"name": "a", "app": {"argv": ["a"]}, "files": [{"path": "{nope}/x"}]}]),
            "unknown template\\(s\\) nope",
        ),
    ],
)
def test_malformed_scenarios_name_the_problem(tmp_path: Path, data: dict[str, Any], message: str) -> None:
    with pytest.raises(ScenarioError, match=message):
        parse(data, tmp_path)


def test_load_reports_unreadable_and_invalid_files(tmp_path: Path) -> None:
    with pytest.raises(ScenarioError, match="cannot read"):
        load(tmp_path / "missing.toml", tmp_path)
    bad = tmp_path / "bad.toml"
    bad.write_text("[desk\n", encoding="utf-8")
    with pytest.raises(ScenarioError, match=r"bad.toml"):
        load(bad, tmp_path)
    good = tmp_path / "good.toml"
    good.write_text('[desk]\nwidth = 1\nheight = 1\n[[shots]]\nname = "a"\napp = { argv = ["a"] }\n', encoding="utf-8")
    assert load(good, tmp_path).shots[0].name == "a"


def test_select_keeps_named_shots_in_order(tmp_path: Path) -> None:
    parsed = parse(
        scenario(shots=[{"name": n, "app": {"argv": ["a"]}} for n in ("one", "two", "three")]),
        tmp_path,
    )
    assert select(parsed, []) is parsed
    assert [shot.name for shot in select(parsed, ["three", "one"]).shots] == ["one", "three"]
    with pytest.raises(ScenarioError, match="unknown shot\\(s\\) four; known: one, three, two"):
        select(parsed, ["four"])
