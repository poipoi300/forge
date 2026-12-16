"""Prove split isolation and one-shot confirmations through the CLI."""

import json
import shutil
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from importlib.abc import MetaPathFinder
from pathlib import Path
from typing import Any

import pytest

from forge import cli, sandbox
from forge.comparison import corpus_power
from forge.comparison_inputs import FAMILY_SEARCH_LIMIT, PilotSizing
from forge.config import ConfigError, load_config
from forge.confirmation import reserve_holdout
from forge.evaluator import load_evaluation
from forge.prompts import discover_projects
from forge.splits import load_splits

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = "Generate a static catalog of historical bridge photographs."
PRIVATE = "Compute measures of central tendency for edited sensor streams without losing missing observations."
NEW_PRIVATE = "Generate three watercolor palette suggestions with six hexadecimal colors each."
RULE = "Accept the candidate if its mean trajectory score reaches 1.0.\n"


def _assignment(name: str, split: str = "development", **fields: object) -> str:
    values: dict[str, object] = {"split": split, "family": name, "trajectory": name, "history": []}
    if split != "development":
        values.update(accessible_solution=False, screening="Private fixture built for this check.")
    values.update(fields)
    return f"[projects.{name}]\n" + "".join(f"{key} = {json.dumps(value)}\n" for key, value in values.items())


def _file(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _assignments(path: Path, *sections: str) -> Path:
    return _file(path, "\n".join(("schema_version = 1\n\n[projects]\n", *sections)))


def test_public_corpus_assigns_every_trajectory_to_development(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    projects = discover_projects(ROOT / "prompts")
    splits = load_splits(ROOT / "evaluation" / "splits.toml", projects)
    assert set(splits.tasks) == set(projects)
    assert {task.split for task in splits.tasks.values()} == {"development"}
    assert cli.main(["check-splits"]) == 0
    assert f"Checked {len(projects)} split assignments" in capsys.readouterr().out


@pytest.mark.parametrize("text", ["schema_version = [", "schema_version = true\n[projects]"])
def test_rejects_bad_manifest_schema(tmp_path: Path, text: str) -> None:
    path = _file(tmp_path / "splits.toml", text)
    with pytest.raises(ConfigError, match="split file"):
        load_splits(path, {})


@pytest.mark.parametrize("key", ["family", "trajectory", "history"])
def test_related_trajectories_cannot_cross_splits(tmp_path: Path, key: str) -> None:
    _file(tmp_path / "catalog.md", PUBLIC)
    _file(tmp_path / "stats.md", PRIVATE)
    shared = ["common-origin"] if key == "history" else "common-origin"
    path = _assignments(
        tmp_path / "splits.toml",
        _assignment("catalog", "development", **{key: shared}),
        _assignment("stats", "test", **{key: shared}),
    )
    with pytest.raises(ConfigError, match=f"share {key}"):
        load_splits(path, discover_projects(tmp_path))


def test_check_flags_a_near_duplicate_follow_up_in_another_trajectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
    _file(tmp_path / "prompts/catalog.md", PUBLIC)
    _file(tmp_path / "prompts/catalog_follow-up_1.md", PRIVATE)
    _file(tmp_path / "private/stats.md", PRIVATE.replace("edited", "calibrated").upper())
    path = _assignments(tmp_path / "splits.toml", _assignment("catalog"), _assignment("stats", "validation"))
    assert cli.main(["check-splits", "--splits", str(path), "--prompts", str(tmp_path / "private")]) == 2
    assert "near-duplicate prompts across splits: catalog step 1, stats step 0" in capsys.readouterr().err


@pytest.mark.parametrize("merge_steps", [False, True])
def test_check_flags_verbatim_reuse_after_reordering_or_merging(tmp_path: Path, merge_steps: bool) -> None:
    first = (ROOT / "prompts/habit-tracker.md").read_text(encoding="utf-8")
    follow_up = (ROOT / "prompts/habit-tracker_follow-up_1.md").read_text(encoding="utf-8")
    _file(tmp_path / "catalog.md", first)
    _file(tmp_path / "catalog_follow-up_1.md", follow_up)
    paragraphs = first.strip().split("\n\n")
    variant = first + follow_up if merge_steps else "\n\n".join([paragraphs[0], *reversed(paragraphs[1:])])
    _file(tmp_path / "new.md", variant)
    path = _assignments(tmp_path / "splits.toml", _assignment("catalog"), _assignment("new", "test"))
    with pytest.raises(ConfigError, match="near-duplicate prompts across splits"):
        load_splits(path, discover_projects(tmp_path))


@pytest.mark.parametrize(
    ("sections", "message"),
    [
        ((), "must cover the prompt catalog"),
        ((_assignment("app", "test", accessible_solution=True),), "held-out assignments need screening"),
        ((_assignment("app", "validation", screening=""),), "held-out assignments need screening"),
        ((_assignment("app", "unknown"),), "split must be"),
        ((_assignment("app", family=[]),), "needs family and trajectory"),
        ((_assignment("app", typo=True),), "invalid split assignment fields"),
    ],
)
def test_rejects_invalid_split_assignments(tmp_path: Path, sections: tuple[str, ...], message: str) -> None:
    _file(tmp_path / "app.md", PUBLIC)
    path = _assignments(tmp_path / "splits.toml", *sections)
    with pytest.raises(ConfigError, match=message):
        load_splits(path, discover_projects(tmp_path))


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _file(tmp_path / "prompts/catalog.md", PUBLIC)
    _assignments(tmp_path / "evaluation/splits.toml", _assignment("catalog"))
    harness = _file(
        tmp_path / "harness", "#!/bin/sh\nprintf '#!/bin/sh\\necho 42\\n' > forge-app\nchmod +x forge-app\n"
    )
    harness.chmod(0o755)
    _file(
        tmp_path / "forge.toml",
        f'[runner]\ndefault_harness = "offline"\n[harness.offline]\ncommand = [{json.dumps(str(harness))}]\n',
    )
    _file(tmp_path / "rule.txt", RULE)
    return tmp_path


def _bundle(path: Path, name: str, expected: int = 42) -> Path:
    step = {
        "cases": [{"commands": [{"args": ["answer"], "json": expected}]}],
        "interface": "Print the requested answer.",
        "gate_files": ["forge-app"],
    }
    return _file(path, json.dumps({"projects": {name: [step]}}))


@pytest.fixture
def corpus_args(repo: Path) -> list[str]:
    extra = repo / "private"
    sections = [_assignment("catalog")]
    projects = json.loads(_bundle(repo / "bundle.json", "catalog").read_text())["projects"]
    verifiable = projects["catalog"]
    judgment = [{"artifacts": ["review.md"], "rubric": ["Names a measurable rollback condition."]}]
    for split in ("development", "validation", "test"):
        for kind in ("verifiable", "judgment"):
            label = f"{split}-{kind}"
            _file(
                repo / "targets" / f"{label}.json",
                json.dumps(
                    {
                        "schema_version": 1,
                        "mode": "pilot",
                        "split": label,
                        "family_count": 2,
                        "observed_paired_sd": 0.01,
                        "unverified_projects": [],
                        "sizing": {
                            "target_effect": 0.95,
                            "minimum_effect": 0.05,
                            "alpha": 0.05,
                            "target_power": 0.8,
                            "paired_sd": 0.01,
                            "families_required": 2,
                        },
                    }
                ),
            )
    entries: tuple[tuple[str, str, str, list[dict[str, Any]], dict[str, object]], ...] = (
        ("catalog-variant", PUBLIC, "development", verifiable, {"family": "catalog"}),
        ("stats", PRIVATE, "validation", verifiable, {}),
        ("palette", NEW_PRIVATE, "test", judgment, {}),
        ("music", "Explain the sonata's contrasting motifs with references to the score.", "test", judgment, {}),
    )
    for name, prompt, split, plans, fields in entries:
        _file(extra / f"{name}.md", prompt)
        sections.append(_assignment(name, split, **fields))
        projects[name] = plans
    splits = _assignments(repo / "extended.toml", *sections)
    bundle = _file(repo / "bundle.json", json.dumps({"projects": projects, "judge": ["judge"]}))
    return [
        "check-splits",
        "--splits",
        str(splits),
        "--prompts",
        str(extra),
        "--evaluation",
        str(bundle),
        "--targets",
        str(repo / "targets"),
    ]


def test_corpus_targets_are_checked_per_split_and_scorer(
    corpus_args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(corpus_args) == 1
    out = capsys.readouterr().out
    interval = "2 to 4 families across the 95% paired SD interval"
    assert (
        f"development verifiable: 1/2 independent families, power 0.00 of 0.80, underpowered by 1 family; {interval}"
        in out
    )
    assert "validation verifiable: 1/2 independent families, power 0.00 of 0.80, underpowered by 1 family" in out
    assert "test verifiable: 0/2 independent families, power 0.00 of 0.80, underpowered by 2 families" in out
    assert f"test judgment: 2/2 independent families, power 1.00 of 0.80; {interval}" in out


def test_spread_interval_names_its_exact_confidence_level(
    repo: Path, corpus_args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    path = repo / "targets" / "development-verifiable.json"
    report = json.loads(path.read_text())
    report["sizing"]["alpha"] = 0.025
    path.write_text(json.dumps(report))
    assert cli.main(corpus_args) == 1
    assert (
        "development verifiable: 1/2 independent families, power 0.00 of 0.80, underpowered by 1 family; "
        "2 to 8 families across the 97.5% paired SD interval" in capsys.readouterr().out
    )


def test_published_corpus_sizing_is_reproduced_with_its_spread_sensitivity() -> None:
    verifiable = PilotSizing(0.40, 0.05, 0.05, 0.80, 0.163, 5, 4)
    judgment = PilotSizing(0.40, 0.05, 0.05, 0.80, 0.294, 5, 8)
    assert corpus_power(verifiable, 4).families_at_sd_bounds == (3, 17)
    assert corpus_power(judgment, 8).families_at_sd_bounds == (5, 48)
    assert corpus_power(verifiable, 4).power == pytest.approx(0.806, abs=5e-4)
    assert corpus_power(judgment, 8).power == pytest.approx(0.822, abs=5e-4)
    retired = corpus_power(judgment, 7)
    assert retired.families_short == 1
    assert retired.power == pytest.approx(0.747, abs=5e-4)


def test_sizing_report_must_reproduce_its_family_target(
    repo: Path, corpus_args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    path = repo / "targets" / "test-judgment.json"
    report = json.loads(path.read_text())
    report["sizing"]["families_required"] = 3
    path.write_text(json.dumps(report))
    assert cli.main(corpus_args) == 2
    assert "the pilot's family target does not match its sizing inputs" in capsys.readouterr().err


def test_frozen_corpus_targets_can_all_be_met(
    repo: Path, corpus_args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    additions = (
        ("orbit", "Find the orbital period of a satellite given its altitude.", "development", "catalog"),
        ("proof", "Review a proposed proof that every planar graph has a particular coloring.", "development", "music"),
        ("index", "Assess the structure of an encyclopedia index for a young reader.", "development", "music"),
        ("weigh", "Convert calibrated weights into user-selected SI units.", "validation", "stats"),
        ("cook", "Design a lesson introducing knife skills to adult cooking students.", "validation", "music"),
        ("flood", "Evaluate the tradeoffs in a proposal to relocate homes after flooding.", "validation", "music"),
        ("hourly", "Compute payroll for employees with irregular work schedules.", "test", "stats"),
        ("patrol", "Route park staff to cover a sequence of ordered checkpoints.", "test", "stats"),
    )
    splits = repo / "extended.toml"
    bundle = repo / "bundle.json"
    evaluation = json.loads(bundle.read_text())
    with splits.open("a") as stream:
        for name, prompt, split, plan_source in additions:
            _file(repo / "private" / f"{name}.md", prompt)
            stream.write("\n" + _assignment(name, split))
            evaluation["projects"][name] = evaluation["projects"][plan_source]
    bundle.write_text(json.dumps(evaluation))
    assert cli.main(corpus_args) == 0
    out = capsys.readouterr().out
    assert out.count("2/2 independent families") == 6


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "wrong split",
        "unknown target",
        "over limit",
        "confirmation",
        "bad schema",
        "assumed spread",
        "no effect",
        "margin above effect",
    ],
)
def test_unusable_sizing_reports_fail_the_corpus_check(
    repo: Path, corpus_args: list[str], capsys: pytest.CaptureFixture[str], change: str
) -> None:
    path = repo / "targets" / "development-verifiable.json"
    report = json.loads(path.read_text())
    if change == "missing":
        path.unlink()
    else:
        match change:
            case "wrong split":
                report["split"] = "test-verifiable"
            case "unknown target":
                report["sizing"]["families_required"] = None
            case "over limit":
                report["sizing"]["families_required"] = FAMILY_SEARCH_LIMIT + 1
            case "confirmation":
                report["mode"] = "confirmation"
            case "bad schema":
                report["schema_version"] = True
            case "assumed spread":
                report["observed_paired_sd"] = 0
            case "no effect":
                del report["sizing"]["target_effect"]
            case "margin above effect":
                report["sizing"]["minimum_effect"] = 0.96
        path.write_text(json.dumps(report))
    assert cli.main(corpus_args) == 2
    assert "need a development-verifiable pilot report with a usable family target" in capsys.readouterr().err


def test_corpus_targets_reject_duplicate_sizing_fields(
    repo: Path, corpus_args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    path = repo / "targets" / "development-verifiable.json"
    path.write_text(path.read_text().replace('"families_required":', '"families_required": 3, "families_required":'))
    assert cli.main(corpus_args) == 2
    assert "duplicate JSON object key" in capsys.readouterr().err


@pytest.mark.parametrize("change", ["unregistered", "missing", "mixed"])
def test_corpus_targets_require_complete_evaluators_for_heldout_trajectories(
    repo: Path, corpus_args: list[str], capsys: pytest.CaptureFixture[str], change: str
) -> None:
    bundle = repo / "bundle.json"
    evaluation = json.loads(bundle.read_text())
    projects = evaluation["projects"]
    match change:
        case "unregistered":
            projects["unknown"] = projects["stats"]
            expected = "evaluation bundle contains unregistered projects: unknown"
        case "missing":
            del projects["stats"]
            expected = "stats: evaluation bundle needs one plan for each planned step"
        case other:
            assert other == "mixed"
            _file(repo / "private/stats_follow-up_1.md", "Summarize method choices for the instrumentation review.")
            projects["stats"].extend(projects["music"])
            expected = "stats: a corpus trajectory must use one scoring kind throughout"
    bundle.write_text(json.dumps(evaluation))
    assert cli.main(corpus_args) == 2
    assert expected in capsys.readouterr().err


def test_corpus_targets_exclude_used_test_families(
    repo: Path, corpus_args: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "check_corpus_exposure", lambda *_: ["music"])
    assert cli.main(corpus_args) == 1
    out = capsys.readouterr().out
    assert "Used test projects: music" in out
    assert "test judgment: 1/2 independent families" in out


def test_a_test_family_cannot_count_toward_both_scoring_targets(
    repo: Path, corpus_args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    _file(repo / "private/related.md", "Distribute additional paint samples evenly among a fixed number of trays.")
    with (repo / "extended.toml").open("a") as stream:
        stream.write("\n" + _assignment("related", "test", family="palette"))
    bundle = repo / "bundle.json"
    evaluation = json.loads(bundle.read_text())
    evaluation["projects"]["related"] = evaluation["projects"]["stats"]
    bundle.write_text(json.dumps(evaluation))
    assert cli.main(corpus_args) == 2
    assert "related trajectories must share one scoring kind: palette, related" in capsys.readouterr().err


def test_corpus_targets_need_an_evaluation_bundle(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        cli.main(["check-splits", "--targets", str(repo)])
    assert error.value.code == 2
    assert "--targets and --evaluation must be supplied together" in capsys.readouterr().err


def _holdout(repo: Path, name: str, prompt: str, *, expected: int = 42) -> list[str]:
    directory = repo / name
    _file(directory / "prompts" / f"{name}.md", prompt)
    path = _assignments(directory / "splits.toml", _assignment("catalog"), _assignment(name, "test"))
    bundle = _bundle(directory / "bundle.json", name, expected)
    return [
        "confirm",
        "--splits",
        str(path),
        "--prompts",
        str(directory / "prompts"),
        "--evaluation",
        str(bundle),
        "--decision-rule",
        str(repo / "rule.txt"),
    ]


def test_an_alternate_manifest_cannot_promote_registered_development_material(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _assignments(repo / "alternate.toml", _assignment("catalog", "test"))
    assert cli.main(["check-splits", "--splits", str(path)]) == 2
    assert "changes the registered assignment for catalog" in capsys.readouterr().err


def test_private_catalog_can_add_public_history_labels(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _assignments(repo / "alternate.toml", _assignment("catalog", history=["ancestor"]))
    assert cli.main(["check-splits", "--splits", str(path)]) == 0
    _file(repo / "private/stats.md", PRIVATE)
    _assignments(path, _assignment("catalog", history=["ancestor"]), _assignment("stats", "test", history=["ancestor"]))
    assert cli.main(["check-splits", "--splits", str(path), "--prompts", str(repo / "private")]) == 2
    assert "share history 'ancestor' across splits" in capsys.readouterr().err


def test_ordinary_runs_cannot_include_registered_test_projects(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _file(repo / "prompts/stats.md", PRIVATE)
    _assignments(repo / "evaluation/splits.toml", _assignment("catalog"), _assignment("stats", "test"))
    for args in (["run", "stats"], ["run", "--prompt", PRIVATE, "--name", "stats"]):
        assert cli.main(args) == 2
        assert "test projects require `forge confirm`" in capsys.readouterr().err
    assert cli.main(["run", "--all"]) == 2
    assert "use --evaluation to isolate runs" in capsys.readouterr().err
    if shutil.which("bwrap") is None:
        pytest.skip("Bubblewrap is unavailable")
    bundle = _bundle(repo / "catalog.json", "catalog")
    assert cli.main(["run", "--all", "--evaluation", str(bundle)]) == 0
    assert (repo / "runs/catalog").is_dir()
    assert not (repo / "runs/stats").exists()


def test_ordinary_runs_can_use_private_validation_without_opening_the_test(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _file(repo / "private/stats.md", PRIVATE)
    _file(repo / "private/palette.md", NEW_PRIVATE)
    path = _assignments(
        repo / "alternate.toml",
        _assignment("catalog"),
        _assignment("stats", "validation"),
        _assignment("palette", "test"),
    )
    options = ["--splits", str(path), "--prompts", str(repo / "private")]
    assert cli.main(["run", "palette", *options]) == 2
    assert "test projects require `forge confirm`" in capsys.readouterr().err
    assert cli.main(["run", "stats", *options]) == 2
    assert "use --evaluation to isolate runs" in capsys.readouterr().err
    if shutil.which("bwrap") is None:
        pytest.skip("Bubblewrap is unavailable")
    bundle = _bundle(repo / "validation.json", "stats")
    assert cli.main(["run", "stats", *options, "--evaluation", str(bundle)]) == 0
    assert (repo / "runs/stats").is_dir()
    assert not (repo / "runs/palette").exists()


def test_previously_run_validation_material_cannot_be_promoted_to_test(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if shutil.which("bwrap") is None:
        pytest.skip("Bubblewrap is unavailable")
    args = _holdout(repo, "stats", PRIVATE)
    manifest = repo / "stats/splits.toml"
    _assignments(manifest, _assignment("catalog"), _assignment("stats", "validation"))
    assert cli.main(["run", "stats", *args[1 : args.index("--decision-rule")]]) == 0
    _assignments(manifest, _assignment("catalog"), _assignment("stats", "test"))
    assert cli.main(args) == 2
    assert "already used in validation" in capsys.readouterr().err
    assert len(list((repo / "runs/stats").glob("*/meta/run.json"))) == 1


def test_ad_hoc_alias_cannot_score_known_test_or_be_promoted_later(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    confirm = _holdout(repo, "stats", PRIVATE)
    bundle = _bundle(repo / "alias.json", "alias")
    options = confirm[1 : confirm.index("--evaluation")]
    ad_hoc = ["run", "--prompt", PRIVATE, "--name", "alias"]
    assert cli.main([*ad_hoc, *options, "--evaluation", str(bundle)]) == 2
    assert "near-duplicate prompts across splits" in capsys.readouterr().err
    assert not list((repo / "runs").glob("_custom-prompts/*/prompt.md"))
    assert cli.main(ad_hoc) == 0
    assert cli.main(["check-splits", *options]) == 2
    assert "near-duplicate prompt was already used in development" in capsys.readouterr().err


def test_shared_pinned_seed_cannot_cross_splits(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    confirm = _holdout(repo, "stats", PRIVATE)
    config = repo / "forge.toml"
    commit = "1" * 40
    seeds = "".join(
        f'\n[seed.{name}]\nrepository = "fixture-{name}"\ncommit = "{commit}"\n' for name in ("catalog", "stats")
    )
    _file(config, config.read_text() + seeds)
    assert cli.main(["check-splits", *confirm[1 : confirm.index("--evaluation")]]) == 2
    assert "share seed commit" in capsys.readouterr().err


def test_bad_seed_pin_is_rejected_before_retirement(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "verify_sandbox", lambda _: None)
    args = _holdout(repo, "stats", PRIVATE)
    config = repo / "forge.toml"
    _file(config, config.read_text() + f'\n[seed.stats]\nrepository = "missing"\ncommit = "{"1" * 40}"\n')
    assert cli.main(args) == 2
    assert "could not seed from" in capsys.readouterr().err
    assert not (repo / "state").exists()


@pytest.mark.parametrize(
    ("argument", "file", "label"),
    [
        ("--splits", "splits.toml", "split file"),
        ("--prompts", "prompts/stats.md", "test prompt"),
        ("--decision-rule", "rule.txt", "decision rule"),
        ("--seed", "seed", "test seed repository"),
    ],
)
def test_confirmation_refuses_inputs_visible_from_the_sandbox(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argument: str,
    file: str,
    label: str,
) -> None:
    args = _holdout(repo, "stats", PRIVATE)
    mounted = repo / "mounted"
    if argument == "--prompts":
        source = repo / "stats/prompts/stats.md"
        _file(mounted / file, source.read_text())
        source.unlink()
        source.symlink_to(mounted / file)
    elif argument == "--seed":
        config = repo / "forge.toml"
        repository = mounted / file
        repository.mkdir(parents=True)
        pin = "1" * 40
        _file(config, config.read_text() + f'\n[seed.stats]\nrepository = "{repository}"\ncommit = "{pin}"\n')
    else:
        original = Path(args[args.index(argument) + 1])
        args[args.index(argument) + 1] = str(_file(mounted / file, original.read_text()))
    monkeypatch.setattr(sandbox, "SYSTEM_MOUNTS", (mounted,))
    monkeypatch.setattr(cli, "verify_sandbox", lambda _: pytest.fail("private paths must be checked before launch"))
    assert cli.main(args) == 2
    assert f"the {label} must be outside" in capsys.readouterr().err
    if argument == "--seed":
        validation = _bundle(repo / "development.json", "catalog")
        options = args[1 : args.index("--evaluation")]
        assert cli.main(["run", "catalog", *options, "--evaluation", str(validation)]) == 2
        assert f"the {label} must be outside" in capsys.readouterr().err


@pytest.mark.parametrize("expected", [99, 42])
def test_confirmation_records_the_freeze_and_refuses_reuse_after_any_score(
    repo: Path, capsys: pytest.CaptureFixture[str], expected: int
) -> None:
    if shutil.which("bwrap") is None:
        pytest.skip("Bubblewrap is unavailable")
    args = _holdout(repo, "stats", PRIVATE, expected=expected)
    assert cli.main([*args, "--repeat", "2"]) == 0
    manifests = [json.loads(path.read_text()) for path in (repo / "runs/stats").glob("*/meta/run.json")]
    assert len(manifests) == 2
    assert {manifest["score"] for manifest in manifests} == {float(expected == 42)}
    confirmation_id = manifests[0]["confirmation_id"]
    assert {manifest["confirmation_id"] for manifest in manifests} == {confirmation_id}
    assert {manifest["split"] for manifest in manifests} == {"test"}
    with closing(sqlite3.connect(repo / "state/forge/confirmations.sqlite3")) as db:
        saved = db.execute("SELECT freeze, result FROM confirmations WHERE id = ?", (confirmation_id,)).fetchone()
    freeze = json.loads(saved[0])
    result = json.loads(saved[1])
    assert freeze["candidate"]["name"] == "offline"
    assert freeze["decision_rule"] == RULE
    assert freeze["repeat"] == 2
    assert "stats" in freeze["tasks"]
    assert {manifest["split_revision"] for manifest in manifests} == {freeze["split_revision"]}
    assert set(result["run_ids"]) == {manifest["run_id"] for manifest in manifests}

    _file(repo / "rule.txt", "A different decision rule.\n")
    assert cli.main(args) == 2
    assert f"holdout already used by confirmation {confirmation_id}" in capsys.readouterr().err
    assert len(list((repo / "runs/stats").glob("*/meta/run.json"))) == 2
    assert cli.main(_holdout(repo, "alias", PRIVATE.replace("edited", "calibrated"))) == 2
    assert "near-duplicate prompt" in capsys.readouterr().err
    assert cli.main(_holdout(repo, "palette", NEW_PRIVATE)) == 0


def test_new_confirmation_can_use_a_fresh_cohort_in_the_same_catalog(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if shutil.which("bwrap") is None:
        pytest.skip("Bubblewrap is unavailable")
    args = _holdout(repo, "stats", PRIVATE)
    assert cli.main([*args, "catalog"]) == 2
    assert "confirmation needs test projects" in capsys.readouterr().err
    assert cli.main(args) == 0
    _file(repo / "stats/prompts/palette.md", NEW_PRIVATE)
    _assignments(
        repo / "stats/splits.toml", _assignment("catalog"), _assignment("stats", "test"), _assignment("palette", "test")
    )
    assert cli.main(["check-splits", *args[1 : args.index("--evaluation")]]) == 0
    assert "Used test projects: stats" in capsys.readouterr().out
    assert cli.main([*args, "stats"]) == 2
    assert "holdout already used" in capsys.readouterr().err
    _bundle(repo / "stats/bundle.json", "palette")
    assert cli.main([*args, "palette"]) == 0
    assert len(list((repo / "runs/palette").glob("*/meta/run.json"))) == 1


def test_both_comparison_arms_use_one_holdout_and_the_frozen_plan(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if shutil.which("bwrap") is None:
        pytest.skip("Bubblewrap is unavailable")
    args = _holdout(repo, "stats", PRIVATE)
    extra = _holdout(repo, "palette", NEW_PRIVATE, expected=7)
    _file(repo / "stats/prompts/palette.md", NEW_PRIVATE)
    _assignments(
        repo / "stats/splits.toml", _assignment("catalog"), _assignment("stats", "test"), _assignment("palette", "test")
    )
    rule = repo / "rule.txt"
    config = repo / "forge.toml"
    control = _file(repo / "control", (repo / "harness").read_text().replace("42", "7"))
    control.chmod(0o755)
    _file(config, config.read_text() + f"\n[harness.control]\ncommand = [{json.dumps(str(control))}]\n")
    bundle = Path(args[args.index("--evaluation") + 1])
    other_bundle = Path(extra[extra.index("--evaluation") + 1])
    projects = json.loads(bundle.read_text())["projects"] | json.loads(other_bundle.read_text())["projects"]
    _file(bundle, json.dumps({"projects": projects}))
    plan = {
        "split": "test",
        "baseline": "control",
        "candidate": "offline",
        "evaluation_revision": sha256(bundle.read_bytes()).hexdigest(),
        "through_step": None,
        "target_effect": 0.1,
        "alpha": 0.05,
        "power": 0.8,
        "paired_sd": 0.2,
        "runs_per_project": 1,
        "judge_repeats": 1,
        "families": {"stats": ["stats"], "palette": ["palette"]},
    }
    _file(rule, json.dumps(plan))
    assert cli.main([*args, "--baseline", "offline"]) == 2
    assert "baseline and candidate must name distinct harnesses" in capsys.readouterr().err
    assert cli.main([*args, "--baseline", "control", "--repeat", "2"]) == 2
    assert "paired plan differs from confirmation: runs_per_project" in capsys.readouterr().err
    assert cli.main([*args, "--baseline", "control", "palette"]) == 2
    assert "paired plan differs from confirmation: projects" in capsys.readouterr().err
    manifest = repo / "stats/splits.toml"
    original_split = manifest.read_text()
    _assignments(
        manifest, _assignment("catalog"), _assignment("stats", "test", family="palette"), _assignment("palette", "test")
    )
    assert cli.main([*args, "--baseline", "control"]) == 2
    assert "paired plan splits the related test group" in capsys.readouterr().err
    _file(manifest, original_split)
    assert not (repo / "state").exists()
    assert cli.main([*args, "--baseline", "control"]) == 0
    paths = sorted((repo / "runs").glob("*/*/meta/run.json"))
    manifests = [json.loads(path.read_text()) for path in paths]
    assert {(data["project"], data["harness"], data["score"]) for data in manifests} == {
        ("stats", "offline", 1.0),
        ("stats", "control", 0.0),
        ("palette", "offline", 0.0),
        ("palette", "control", 1.0),
    }
    assert len({data["confirmation_id"] for data in manifests}) == 1
    capsys.readouterr()
    compare = ["compare", str(rule), *map(str, paths)]
    assert cli.main(compare) == 0
    assert json.loads(capsys.readouterr().out)["winner"] is None
    other = _file(repo / "other.json", json.dumps(manifests[0] | {"confirmation_id": "other-confirmation"}))
    assert cli.main(["compare", str(rule), str(other), *map(str, paths[1:])]) == 2
    assert "one confirmation" in capsys.readouterr().err
    _file(rule, json.dumps(plan | {"minimum_effect": 0.01}))
    assert cli.main(compare) == 2
    assert "plan differs from the frozen confirmation decision rule" in capsys.readouterr().err


def test_confirmation_requires_the_whole_linked_test_group(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    if shutil.which("bwrap") is None:
        pytest.skip("Bubblewrap is unavailable")
    args = _holdout(repo, "stats", PRIVATE)
    _file(repo / "stats/prompts/palette.md", NEW_PRIVATE)
    _file(repo / "stats/prompts/bridge.md", "Produce braille art for simple geometric designs.")
    _assignments(
        repo / "stats/splits.toml",
        _assignment("catalog"),
        _assignment("stats", "test", history=["same-origin"]),
        _assignment("bridge", "test", history=["same-origin"], family="palette"),
        _assignment("palette", "test"),
    )
    assert cli.main([*args, "stats"]) == 2
    assert "select every project in the related test group: bridge, palette, stats" in capsys.readouterr().err

    manifest = repo / "stats/splits.toml"
    full_catalog = manifest.read_text()
    bridge = repo / "stats/prompts/bridge.md"
    bridge_text = bridge.read_text()
    bridge.unlink()
    _assignments(
        manifest,
        _assignment("catalog"),
        _assignment("stats", "test", history=["same-origin"]),
        _assignment("palette", "test"),
    )
    assert cli.main([*args, "stats"]) == 0
    _file(bridge, bridge_text)
    _file(manifest, full_catalog)
    _bundle(repo / "stats/bundle.json", "palette")
    assert cli.main([*args, "palette"]) == 2
    assert "holdout already used" in capsys.readouterr().err


def test_check_splits_treats_a_new_uncommitted_ledger_as_empty(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = repo / "state/forge/confirmations.sqlite3"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE confirmations (id TEXT PRIMARY KEY)")
        assert cli.main(["check-splits"]) == 0
        db.rollback()
        assert cli.main(["check-splits"]) == 0
        db.execute("CREATE TABLE confirmations (id TEXT PRIMARY KEY)")
    assert cli.main(["check-splits"]) == 2
    assert "confirmation ledger has an incomplete schema" in capsys.readouterr().err


def test_confirmation_snapshots_inputs_before_launch(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if shutil.which("bwrap") is None:
        pytest.skip("Bubblewrap is unavailable")
    args = _holdout(repo, "stats", PRIVATE)
    run_project = cli.run_project

    def mutate_source(*args: Any, **kwargs: Any) -> cli.RunResult:
        with closing(sqlite3.connect(repo / "state/forge/confirmations.sqlite3")) as db:
            assert db.execute("SELECT COUNT(*) FROM confirmations").fetchone() == (1,)
        _file(repo / "harness", "#!/bin/sh\nexit 1\n")
        _file(repo / "stats/prompts/stats.md", "A replacement prompt.")
        _file(repo / "rule.txt", "Replaced rule.")
        _file(repo / "stats/bundle.json", "Replaced bundle.")
        assert args[1].steps[0].text() == PRIVATE
        return run_project(*args, **kwargs)

    monkeypatch.setattr(cli, "run_project", mutate_source)
    assert cli.main(args) == 0
    assert "trajectory score: 1.000" in capsys.readouterr().out


def test_interrupted_confirmation_still_retires_the_holdout(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "verify_sandbox", lambda _: None)
    args = _holdout(repo, "stats", PRIVATE)

    def interrupt(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_run_selected", interrupt)
    with pytest.raises(KeyboardInterrupt):
        cli.main(args)
    with closing(sqlite3.connect(repo / "state/forge/confirmations.sqlite3")) as db:
        assert db.execute("SELECT result FROM confirmations").fetchone() == (None,)
    assert cli.main(args) == 2
    assert "holdout already used" in capsys.readouterr().err


def test_confirmation_checks_rule_and_bundle_before_retiring(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "verify_sandbox", lambda _: None)
    args = _holdout(repo, "stats", PRIVATE)
    path = repo / "stats/bundle.json"
    original = path.read_text()
    _file(path, '{"projects": {}}')
    assert cli.main(args) == 2
    assert "needs one plan for each planned step" in capsys.readouterr().err
    _file(path, original)
    _file(repo / "rule.txt", "\n")
    assert cli.main(args) == 2
    assert "needs a non-empty decision rule" in capsys.readouterr().err
    assert not (repo / "state").exists()


def test_only_one_competing_confirmation_can_reserve_a_holdout(repo: Path) -> None:
    _holdout(repo, "stats", PRIVATE)
    config = load_config(repo)
    projects = discover_projects(repo / "prompts") | discover_projects(repo / "stats/prompts")
    splits = load_splits(repo / "stats/splits.toml", projects)
    evaluation = load_evaluation(repo / "stats/bundle.json", config.workspace_root)

    def reserve() -> str:
        try:
            reserve_holdout(config, splits, evaluation, config.harness(), repo / "harness", repo / "rule.txt", {}, 1)
        except ConfigError as e:
            return str(e)
        return "reserved"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: reserve(), range(2)))
    assert results.count("reserved") == 1
    assert any("holdout already used" in result for result in results)


class _WithoutScipy(MetaPathFinder):
    def find_spec(self, fullname: str, path: object, target: object = None) -> None:
        if fullname == "scipy":
            raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)


def test_corpus_power_needs_the_comparison_extra(
    corpus_args: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in [name for name in sys.modules if name in ("forge.comparison", "scipy") or name.startswith("scipy.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "meta_path", [_WithoutScipy(), *sys.meta_path])
    with pytest.raises(SystemExit) as error:
        cli.main(corpus_args)
    assert error.value.code == 2
    assert "install Forge with the comparison extra to use --targets" in capsys.readouterr().err
