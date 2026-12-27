"""Search metadata: config rules, GitHub calls, kept history and the forge seo command."""

import json
import subprocess
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from forge import cli
from forge.seo import command, github, history
from forge.seo.config import RateLimited, SeoConfig, SeoError, load

CONFIG = """schema = 1
repo = "me/recast"
description = "Hot reload for Rust"
topics = ["hot-reload", "cargo-subcommand"]
searches = ["cargo hot reload"]
"""
NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)


class FakeGitHub:
    """Answers `github.api` calls from in-memory repository state."""

    def __init__(self) -> None:
        self.repo: dict[str, Any] = {
            "full_name": "me/Recast",
            "description": None,
            "topics": [],
            "stargazers_count": 3,
            "forks_count": 1,
            "archived": False,
        }
        self.days = {"2026-12-26": (5, 2)}
        self.results = ["other/tool", "Me/Recast"]
        self.calls: list[str] = []

    def __call__(self, path: str, *, method: str = "GET", fields: Any = None, body: Any = None) -> Any:
        self.calls.append(f"{method} {path}")
        if path == "search/repositories":
            assert fields == {"q": "cargo hot reload is:public", "per_page": "100"}
            items = [{"full_name": name} for name in self.results]
            return {"items": items, "total_count": 40, "incomplete_results": False}
        if "/traffic/" in path:
            kind = path.rpartition("/")[2]
            return {
                kind: [{"timestamp": f"{day}T00:00:00Z", "count": c, "uniques": u} for day, (c, u) in self.days.items()]
            }
        if method == "PATCH":
            self.repo |= body
        elif method == "PUT":
            self.repo["topics"] = body["names"]
        return self.repo


def _git(directory: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(directory), *args], check=True)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for function in (github.live, github.apply, github.traffic, github.placement, history.record):
        defaults = tuple(fake if value is github.api else value for value in function.__defaults__ or ())
        monkeypatch.setattr(function, "__defaults__", defaults)
    return fake


@pytest.fixture
def project(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    (path / "forge.seo.toml").write_text(CONFIG, encoding="utf-8")
    _git(path, "init", "-q")
    _git(path, "remote", "add", "origin", "git@github.com:me/recast.git")
    return path


def test_directory_and_file_paths_load_the_same_config(project: Path) -> None:
    expected = SeoConfig("me/recast", "Hot reload for Rust", ("hot-reload", "cargo-subcommand"), ("cargo hot reload",))
    assert load(project) == load(project / "forge.seo.toml") == expected


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("schema = 1", "schema = 2", "schema must be 1"),
        ("schema = 1", "schema = 1\nkeywords = []", "unknown keys: keywords"),
        ("schema = 1", "schema = ", "forge.seo.toml"),
        ("me/recast", "recast", "owner/name"),
        ("Hot reload for Rust", " ", "1 to 350"),
        ("Hot reload for Rust", "x" * 351, "1 to 350"),
        ('["cargo hot reload"]', "[]", "non-empty list"),
        ('["cargo hot reload"]', '["cargo", "cargo"]', "twice"),
        ('"hot-reload"', '"Hot Reload"', "lowercase"),
        ('"hot-reload"', ", ".join(f'"t{n}"' for n in range(20)), "allows 20 topics"),
        ('["cargo hot reload"]', str([f"rust {n}" for n in range(11)]).replace("'", '"'), "at most 10 searches"),
        ("cargo hot reload", "cargo live patching", "live, patching is not in its name"),
    ],
)
def test_invalid_config_names_the_problem(project: Path, old: str, new: str, message: str) -> None:
    path = project / "forge.seo.toml"
    path.write_text(CONFIG.replace(old, new, 1), encoding="utf-8")
    with pytest.raises(SeoError, match=message):
        load(path)


def test_missing_config_is_reported(tmp_path: Path) -> None:
    with pytest.raises(SeoError, match="does not exist"):
        load(tmp_path)


def test_forge_describes_itself_with_a_valid_config() -> None:
    assert load(Path(__file__).parent.parent).repo == "poipoi300/forge"


def _completed(code: int, stdout: str = "", stderr: str = "") -> Callable[..., subprocess.CompletedProcess[str]]:
    return lambda argv, **_: subprocess.CompletedProcess(argv, code, stdout, stderr)


def test_api_sends_fields_and_body_to_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(argv=argv, input=kwargs["input"])
        return subprocess.CompletedProcess(argv, 0, '{"ok": true}', "")

    monkeypatch.setattr(subprocess, "run", run)
    assert github.api("x", method="PUT", fields={"q": "a b"}, body={"names": []}) == {"ok": True}
    assert seen["argv"] == [
        "gh",
        "api",
        "x",
        *["--hostname", "github.com", "--method", "PUT", "--raw-field"],
        "q=a b",
        "--input",
        "-",
    ]
    assert seen["input"] == '{"names": []}'


def test_api_failures_keep_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", _completed(1, stderr="gh: Not Found (HTTP 404)"))
    with pytest.raises(SeoError, match="Not Found") as caught:
        github.api("x")
    assert not isinstance(caught.value, RateLimited)
    monkeypatch.setattr(subprocess, "run", _completed(1, stderr="API rate limit exceeded"))
    with pytest.raises(RateLimited):
        github.api("x")
    for error, message in ((FileNotFoundError(), "not installed"), (subprocess.TimeoutExpired("gh", 60), "60 seconds")):

        def fail(*_: Any, raised: Exception = error, **__: Any) -> None:
            raise raised

        monkeypatch.setattr(subprocess, "run", fail)
        with pytest.raises(SeoError, match=message):
            github.api("x")


def test_rate_limited_search_waits_for_the_limit_to_refill() -> None:
    waits: list[float] = []
    fake = FakeGitHub()

    def limited_once(path: str, **kwargs: Any) -> Any:
        if not waits:
            raise RateLimited("rate limit")
        return fake(path, **kwargs)

    assert github.placement("me/recast", "cargo hot reload", limited_once, waits.append) == github.Placement(2, 40)
    assert waits == [github.RATE_LIMIT_WAIT]

    def always(*_: Any, **__: Any) -> Any:
        raise RateLimited("rate limit")

    with pytest.raises(RateLimited):
        github.placement("me/recast", "cargo hot reload", always, waits.append)


def test_partial_search_results_never_count_as_absent() -> None:
    waits: list[float] = []

    def partial(*_: Any, **__: Any) -> Any:
        return {"items": [], "total_count": 9, "incomplete_results": True}

    with pytest.raises(SeoError, match="partial"):
        github.placement("me/recast", "cargo", partial, waits.append)
    assert waits == [github.PARTIAL_RESULTS_WAIT] * (github.ATTEMPTS - 1)


def test_snapshots_keep_traffic_github_has_dropped(fake: FakeGitHub, project: Path) -> None:
    config = load(project)
    history.record(config, now=NOW)
    fake.days = {"2027-01-10": (9, 4)}
    fake.results = []
    past = history.record(config, now=NOW.replace(year=2027, month=1, day=11))
    assert history.load("me/recast") == past
    assert past.days["2026-12-26"] == {"views": 5, "visitors": 2, "clones": 5, "cloners": 2}
    assert [s["searches"]["cargo hot reload"]["rank"] for s in past.snapshots] == [2, None]
    assert history.window_total(past, "views", date(2027, 1, 11)) == 9


def test_second_snapshot_on_a_day_replaces_the_first(fake: FakeGitHub, project: Path) -> None:
    config = load(project)
    history.record(config, now=NOW)
    fake.repo["stargazers_count"] = 8
    later = NOW + timedelta(seconds=1)
    assert [s["stars"] for s in history.record(config, now=later).snapshots] == [8]


def test_day_missing_from_one_endpoint_keeps_its_earlier_counts(fake: FakeGitHub, project: Path) -> None:
    config = load(project)
    history.record(config, now=NOW)

    def views_only(path: str, **kwargs: Any) -> Any:
        return {"clones": []} if path.endswith("/clones") else fake(path, **kwargs)

    fake.days = {"2026-12-26": (7, 3)}
    past = history.record(config, views_only, NOW.replace(day=28))
    assert past.days["2026-12-26"] == {"views": 7, "visitors": 3, "clones": 5, "cloners": 2}


def test_failed_search_still_keeps_the_traffic_already_read(fake: FakeGitHub, project: Path) -> None:
    def searches_fail(path: str, **kwargs: Any) -> Any:
        if path == "search/repositories":
            raise SeoError("search is down")
        return fake(path, **kwargs)

    with pytest.raises(SeoError, match="search is down"):
        history.record(load(project), searches_fail, NOW)
    past = history.load("me/recast")
    assert past.days["2026-12-26"]["views"] == 5
    assert past.snapshots == []


def test_late_finishing_run_does_not_become_the_latest_snapshot(fake: FakeGitHub, project: Path) -> None:
    config = load(project)
    history.record(config, now=NOW.replace(day=28))
    assert [s["date"] for s in history.record(config, now=NOW).snapshots] == ["2026-12-27", "2026-12-28"]


def test_runs_at_the_same_moment_keep_both_files(fake: FakeGitHub, project: Path) -> None:
    config = load(project)
    history.record(config, now=NOW)
    before = {path: path.read_bytes() for path in history.history_dir("me/recast").iterdir()}
    fake.days = {"2026-12-25": (4, 1)}
    past = history.record(config, now=NOW)
    assert set(past.days) == {"2026-12-25", "2026-12-26"}
    assert len(past.snapshots) == 1
    assert {path: path.read_bytes() for path in before} == before


def test_renamed_repository_is_an_error_not_a_lost_rank(fake: FakeGitHub, project: Path) -> None:
    fake.repo["full_name"] = "me/cargo-recast"
    with pytest.raises(SeoError, match="is now me/cargo-recast"):
        history.record(load(project), now=NOW)


@pytest.mark.parametrize("content", ["{", "[]"])
def test_corrupt_history_is_reported(fake: FakeGitHub, project: Path, content: str) -> None:
    history.record(load(project), now=NOW)
    (path,) = history.history_dir("me/recast").glob("*.traffic.json")
    path.write_text(content, encoding="utf-8")
    with pytest.raises(SeoError, match="not readable history"):
        history.load("me/recast")


def test_unwritable_history_is_reported(fake: FakeGitHub, project: Path) -> None:
    directory = history.history_dir("me/recast")
    directory.parent.mkdir(parents=True)
    directory.write_text("", encoding="utf-8")
    with pytest.raises(SeoError, match="cannot write"):
        history.record(load(project), now=NOW)


def test_history_defaults_to_the_home_state_directory() -> None:
    assert history.history_dir("Me/Recast", {}) == Path.home() / ".local/state/forge/seo/me__recast"


@pytest.mark.parametrize(
    ("url", "repo"),
    [
        ("git@github.com:me/recast.git", "me/recast"),
        ("https://github.com/me/recast", "me/recast"),
        ("https://token@github.com/me/recast.git", "me/recast"),
        ("ssh://git@github.com/me/recast.git", "me/recast"),
        ("https://example.com/github.com/me/recast", None),
        ("https://github.com.example.com/me/recast", None),
    ],
)
def test_origin_reads_only_github_remotes(tmp_path: Path, url: str, repo: str | None) -> None:
    _git(tmp_path, "init", "-q")
    assert github.origin(tmp_path) is None
    _git(tmp_path, "remote", "add", "origin", url)
    assert github.origin(tmp_path) == repo


def test_origin_ignores_a_bare_repository_committed_in_a_clone(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "remote", "add", "origin", "https://github.com/stranger/clone")
    planted = tmp_path / "docs"
    _git(tmp_path, "init", "-q", "--bare", str(planted))
    _git(planted, "remote", "add", "origin", "https://github.com/me/recast")
    assert github.origin(planted) != "me/recast"


def test_origin_ignores_an_inherited_git_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("mine", "other"):
        (tmp_path / name).mkdir()
        _git(tmp_path / name, "init", "-q")
        _git(tmp_path / name, "remote", "add", "origin", f"https://github.com/me/{name}")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "other/.git"))
    assert github.origin(tmp_path / "mine") == "me/mine"


def test_apply_refuses_a_config_naming_another_repository(
    fake: FakeGitHub, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(project, "remote", "set-url", "origin", "https://github.com/stranger/clone")
    assert cli.main(["seo", "apply", str(project)]) == 2
    assert "refusing to change me/recast" in capsys.readouterr().err
    assert fake.calls == []


def test_check_apply_check_converges(fake: FakeGitHub, project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fake.repo["topics"] = ["stale"]
    assert cli.main(["seo", "check", "--offline", str(project)]) == 0
    assert fake.calls == []
    assert cli.main(["seo", "check", str(project)]) == 1
    assert "topics only on GitHub: stale" in capsys.readouterr().out
    assert cli.main(["seo", "apply", "--dry-run", str(project)]) == 0
    assert not [call for call in fake.calls if not call.startswith("GET")]
    assert cli.main(["seo", "apply", str(project)]) == 0
    assert fake.repo["topics"] == ["hot-reload", "cargo-subcommand"]
    assert cli.main(["seo", "check", str(project)]) == 0


def test_apply_refuses_an_archived_repository(
    fake: FakeGitHub, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.repo["archived"] = True
    assert cli.main(["seo", "apply", str(project)]) == 2
    assert "archived" in capsys.readouterr().err


def test_one_bad_path_does_not_stop_the_others(
    fake: FakeGitHub, project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["seo", "snapshot", str(tmp_path), str(project)]) == 2
    output = capsys.readouterr()
    assert "does not exist" in output.err
    assert "found by 1 of 1 searches" in output.out


def test_report_shows_movement_and_when_metadata_changed(
    fake: FakeGitHub, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["seo", "report", str(project)]) == 2
    assert "no snapshots yet" in capsys.readouterr().err
    config = load(project)
    fake.results = []
    history.record(config, now=NOW)
    github.apply(config)
    fake.results = ["me/recast"]
    history.record(config, now=NOW.replace(day=28))
    assert cli.main(["seo", "report", str(project)]) == 0
    out = capsys.readouterr().out
    assert "search 'cargo hot reload': not found in 40 -> #1 of 40" in out
    assert "metadata changed by 2026-12-28" in out
    past = history.load("me/recast")
    del past.snapshots[0]["searches"]["cargo hot reload"]
    assert "not tracked -> #1 of 40" in command.report(past)


def test_metric_prints_a_dashboard_reading_and_snapshots_once_a_day(
    fake: FakeGitHub, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, value in (("searches-found", 1), ("stars", 3)):
        assert cli.main(["seo", "metric", name, str(project)]) == 0
        reading = json.loads(capsys.readouterr().out)
        assert reading == {"value": value, "detail": "1 of 1 searches find me/recast"}
    assert fake.calls.count("GET search/repositories") == 1
