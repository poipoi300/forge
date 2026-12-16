"""Prove the comparison contract using the runner's actual manifest format."""

import json
from hashlib import sha256
from math import sqrt
from pathlib import Path
from typing import Any

import pytest

from forge import cli
from forge.evaluator import Score
from forge.runner import RunResult, StepResult
from forge.telemetry import ExitReason, Usage

REVISION = "f" * 64


def _plan(tmp_path: Path, *, pilot: bool = False, **overrides: object) -> Path:
    data = {
        "split": "verifiable",
        "baseline": "base",
        "candidate": "new",
        "evaluation_revision": REVISION,
        "through_step": None,
        "target_effect": 0.2,
        "minimum_effect": 0.05,
        "alpha": 0.05,
        "power": 0.8,
        "runs_per_project": 1,
        "judge_repeats": 1,
        "families": {"one": ["p1"], "two": ["p2"]},
        **({} if pilot else {"paired_sd": 0.1}),
        **overrides,
    }
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(data))
    return path


def _run(
    tmp_path: Path,
    project: str,
    arm: str,
    score: float | Score,
    *,
    repeat: int = 1,
    reason: ExitReason = "ok",
    first: Score | None = None,
    cost: float | None = 2,
    judges: int = 1,
    skip: bool = False,
) -> Path:
    run_id = f"{project}-{arm}-{repeat}"
    path = tmp_path / f"{run_id}.json"
    scores = (
        *([(first, "ok", 0.0)] if first is not None else []),
        (Score("scored", round(score * 1000), 1000) if isinstance(score, float) else score, reason, cost),
        *([(Score("skipped", total=1), None, None)] if skip else []),
    )
    steps = tuple(
        StepResult(
            run_id,
            project,
            arm,
            index,
            "initial",
            "prompt.md",
            skip_reason="prior_step_failed" if step_reason is None else None,
            exit_reason=step_reason,
            telemetry=Usage(cost_usd=step_cost),
            evaluation=evaluation,
        )
        for index, (evaluation, step_reason, step_cost) in enumerate(scores)
    )
    run = RunResult(
        run_id,
        project,
        arm,
        f"2026-01-01T00:00:{repeat:02d}+00:00",
        1,
        None,
        reason,
        steps,
        path,
        REVISION,
        judges,
        sha256(project.encode()).hexdigest(),
    )
    path.write_text(json.dumps(run.manifest()))
    return path


def _report(capsys: pytest.CaptureFixture[str], plan: Path, *runs: Path, pilot: bool = False) -> Any:
    assert cli.main(["compare", str(plan), *map(str, runs), *(["--pilot"] if pilot else [])]) == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("effects", "winner"),
    [
        ((-0.02, 0.02), None),
        ((0.02, 0.021), None),
        ((0.3, 0.32), "new"),
        ((-0.3, -0.32), "base"),
    ],
)
def test_confirmation_uses_paired_confidence_interval_and_practical_margin(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    effects: tuple[float, float],
    winner: str | None,
) -> None:
    runs = [
        _run(tmp_path, f"p{i}", arm, 0.5 + (effect if arm == "new" else 0.0))
        for i, effect in enumerate(effects, 1)
        for arm in ("base", "new")
    ]
    report = _report(capsys, _plan(tmp_path), *runs)
    assert report["winner"] == winner
    assert report["underpowered"] is True
    assert report["sizing"]["families_short"] == 4
    assert report["family_count"] == 2
    assert report["quality_difference"] == pytest.approx(sum(effects) / 2)
    assert report["plan_sha256"] == sha256((tmp_path / "plan.json").read_bytes()).hexdigest()


def test_failed_runs_and_attempts_contribute_to_quality_cost_and_exit_rates(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runs = [
        _run(tmp_path, "p1", "base", 0.7, cost=0),
        _run(tmp_path, "p2", "base", 0.3, cost=None),
        _run(
            tmp_path,
            "p1",
            "new",
            Score("failed", total=2),
            first=Score("scored", 1, 1),
            reason="timeout",
            cost=9,
            skip=True,
        ),
        _run(tmp_path, "p2", "new", 0.9, cost=1),
    ]
    report = _report(capsys, _plan(tmp_path), *runs)
    new, base = (report["arms"][arm] for arm in ("new", "base"))
    assert new["quality"] == pytest.approx((1 / 3 + 0.9) / 2)
    assert new["runs"] == 2
    assert new["attempted_tasks"] == 3
    assert new["cost_usd_per_attempted_task"] == pytest.approx(10 / 3)
    assert new["cost_usd_covered_attempts"] == 3
    assert new["run_exit_reasons"]["timeout"] == {"count": 1, "rate": 1 / 2}
    assert new["attempt_exit_reasons"]["timeout"] == {"count": 1, "rate": 1 / 3}
    assert new["attempt_exit_reasons"]["crash"] == {"count": 0, "rate": 0}
    assert base["cost_usd_per_attempted_task"] is None
    assert base["cost_usd_covered_attempts"] == 1


def test_pilot_sizes_independent_families_and_ignores_surplus_repeats(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan = _plan(tmp_path, pilot=True, target_effect=0.05 + 0.125 / sqrt(2))
    runs = [
        _run(tmp_path, "p1", "base", 0.5),
        _run(tmp_path, "p2", "base", 0.5),
        _run(tmp_path, "p1", "new", 0.375),
        _run(tmp_path, "p2", "new", 0.625),
    ]
    pilot = _report(capsys, plan, *runs, pilot=True)
    extra = [_run(tmp_path, "p1", "new", 1.0, repeat=i) for i in range(2, 7)]
    larger = _report(capsys, plan, *extra, *reversed(runs), pilot=True)
    assert pilot["winner"] is None
    assert pilot["family_count"] == larger["family_count"] == 2
    assert pilot["sizing"] == larger["sizing"]
    assert pilot["sizing"]["families_required"] == 34
    assert pilot["sizing"]["paired_sd"] == pytest.approx(sqrt(2) * 0.125)
    assert larger["unused_pilot_runs"] == [f"p1-new-{i}" for i in range(2, 7)]


def test_project_variants_share_their_familys_weight(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plan = _plan(tmp_path, families={"one": ["p1", "p1b"], "two": ["p2"]})
    runs = [
        _run(tmp_path, project, arm, 0.1 if arm == "base" else score)
        for project, score in (("p1", 0.2), ("p1b", 0.4), ("p2", 0.9))
        for arm in ("base", "new")
    ]
    report = _report(capsys, plan, *runs)
    assert report["family_count"] == 2
    assert report["quality_difference"] == pytest.approx(0.5)


def test_variance_separates_repeated_judgments_from_repeated_runs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan = _plan(tmp_path, judge_repeats=2, runs_per_project=2)
    runs = [
        _run(tmp_path, project, arm, Score("scored", sum(ratings), 8, ratings), repeat=repeat, judges=2)
        for project in ("p1", "p2")
        for arm in ("base", "new")
        for repeat, ratings in enumerate(((0, 2), (2, 4)), 1)
    ]
    report = _report(capsys, plan, *runs)
    assert report["winner"] is None
    for arm in report["arms"].values():
        assert arm["quality"] == 0.5
        assert arm["judge_variance"] == 0.125
        assert arm["observed_run_variance"] == 0.125
        assert arm["run_variance"] == 0.0625


def test_single_and_legacy_ratings_leave_judge_variance_unknown(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    judge = _run(tmp_path, "p1", "base", Score("scored", 1, 2, (1,)))
    legacy = _run(tmp_path, "p1", "new", 0.5)
    data = json.loads(legacy.read_text())
    del data["judge_repeats"]
    legacy.write_text(json.dumps(data))
    report = _report(
        capsys,
        _plan(tmp_path),
        judge,
        legacy,
        _run(tmp_path, "p2", "base", 0.5),
        _run(tmp_path, "p2", "new", 0.5),
    )
    for arm in report["arms"].values():
        assert arm["judge_variance"] is None
        assert arm["run_variance"] is None


def test_pilot_zero_spread_and_unachievable_power_are_explicit(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runs = [_run(tmp_path, project, arm, 0.5) for project in ("p1", "p2") for arm in ("base", "new")]
    report = _report(capsys, _plan(tmp_path, pilot=True), *runs, pilot=True)
    assert report["sizing"]["families_required"] is None
    assert report["sizing"]["paired_sd"] is None
    assert report["sizing"]["families_short"] is None
    assert report["underpowered"] is True
    plan = _plan(tmp_path, target_effect=0.0500001, paired_sd=0.5)
    report = _report(capsys, plan, *runs)
    assert report["sizing"]["families_required"] is None
    assert report["sizing"]["families_short"] is None
    assert report["sizing"]["meets_target_power"] is False
    assert report["underpowered"] is True


def test_confirmation_with_enough_families_is_not_labelled_underpowered(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = [
        _run(tmp_path, project, arm, 0.5 + (effect if arm == "new" else 0.0))
        for project, effect in (("p1", 0.3), ("p2", 0.32))
        for arm in ("base", "new")
    ]
    report = _report(capsys, _plan(tmp_path, paired_sd=0.01), *runs)
    assert report["winner"] == "new"
    assert report["underpowered"] is False
    assert report["sizing"]["families_required"] == 2
    assert report["sizing"]["families_short"] == 0
    assert report["sizing"]["meets_target_power"] is True


@pytest.mark.parametrize("pilot", [False, True])
def test_equal_family_effects_provide_no_uncertainty_estimate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], pilot: bool
) -> None:
    runs = [
        _run(tmp_path, project, arm, score)
        for project, arm, score in (("p1", "base", 0.6), ("p1", "new", 0.8), ("p2", "base", 0.1), ("p2", "new", 0.3))
    ]
    report = _report(capsys, _plan(tmp_path, pilot=pilot), *runs, pilot=pilot)
    assert report["quality_difference"] == pytest.approx(0.2)
    assert report["observed_paired_sd"] == 0
    assert report["quality_difference_ci"] is None
    assert report["winner"] is None
    if pilot:
        assert report["sizing"]["families_required"] is None


@pytest.mark.parametrize("pilot", [False, True])
def test_evaluator_outage_counts_but_cannot_establish_run_variance_or_a_winner(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], pilot: bool
) -> None:
    runs = [
        _run(tmp_path, project, arm, Score("scored", 2, 2, (1, 1)), repeat=repeat, judges=2)
        for project in ("p1", "p2")
        for arm in ("base", "new")
        for repeat in (1, 2)
        if (project, arm, repeat) != ("p1", "new", 2)
    ]
    runs.append(_run(tmp_path, "p1", "new", Score("error", total=1), repeat=2, judges=2, reason="harness_error"))
    report = _report(capsys, _plan(tmp_path, judge_repeats=2, runs_per_project=2, pilot=pilot), *runs, pilot=pilot)
    new = report["arms"]["new"]
    assert new["quality"] == 0.75
    assert new["run_exit_reasons"]["harness_error"] == {"count": 1, "rate": 0.25}
    assert new["evaluation_errors"] == 1
    assert new["observed_run_variance"] == 0.25
    assert new["judge_variance"] is None
    assert new["run_variance"] is None
    assert report["winner"] is None
    assert report["quality_difference_ci"] is None
    if pilot:
        assert report["sizing"]["families_required"] is None


def test_different_task_fingerprints_cannot_be_paired(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runs = [_run(tmp_path, project, arm, 0.5) for project in ("p1", "p2") for arm in ("base", "new")]
    for path, fingerprint in zip(runs, ("a", "b", "c", "c"), strict=True):
        manifest = json.loads(path.read_text())
        manifest["task_fingerprint"] = fingerprint * 64
        path.write_text(json.dumps(manifest))
    assert cli.main(["compare", str(_plan(tmp_path)), *map(str, runs)]) == 2
    assert "p1: run task fingerprints differ" in capsys.readouterr().err


def test_manifest_with_step_attempted_above_cap_is_rejected(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _run(tmp_path, "p1", "base", 0.75, first=Score("scored", 1, 1))
    path.write_text(json.dumps(json.loads(path.read_text()) | {"through_step": 0}))
    assert cli.main(["compare", str(_plan(tmp_path, through_step=0)), str(path)]) == 2
    assert "step 1 does not match the planned skip" in capsys.readouterr().err


def test_legacy_task_without_fingerprint_is_descriptive_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = [
        _run(tmp_path, project, arm, score)
        for project, arm, score in (("p1", "base", 0.4), ("p1", "new", 0.8), ("p2", "base", 0.1), ("p2", "new", 0.49))
    ]
    manifest = json.loads(runs[0].read_text())
    del manifest["task_fingerprint"]
    runs[0].write_text(json.dumps(manifest))
    report = _report(capsys, _plan(tmp_path), *runs)
    assert report["quality_difference"] == pytest.approx(0.395)
    assert report["unverified_projects"] == ["p1"]
    assert report["quality_difference_ci"] is None
    assert report["winner"] is None


def test_tamper_zeroes_quality_and_preserves_attempts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runs = [
        _run(tmp_path, "p1", "base", Score("tampered", total=1), first=Score("scored", 1, 1), reason="gate_fail"),
        _run(tmp_path, "p1", "new", 0.0),
        _run(tmp_path, "p2", "base", 0.0),
        _run(tmp_path, "p2", "new", 0.0),
    ]
    report = _report(capsys, _plan(tmp_path), *runs)
    assert report["quality_difference"] == 0
    assert report["arms"]["base"]["attempt_exit_reasons"]["gate_fail"] == {"rate": 1 / 3, "count": 1}


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"baseline": "new"}, "distinct harnesses"),
        ({"evaluation_revision": "latest"}, "bundle's SHA-256"),
        ({"target_effect": 0.01}, "require minimum_effect < target_effect"),
        ({"families": {"one": ["p1"], "two": ["p1"]}}, "appear exactly once"),
        ({"families": {}}, "at least two independent families"),
        ({"families": {"one": ["p1"], "two": []}}, "non-empty list"),
        ({"paired_sd": 0}, "paired_sd must be positive"),
        ({"typo": 3}, "unexpected plan fields"),
        ({"judge_repeats": 0}, "judge_repeats must be an integer"),
    ],
)
def test_invalid_designs_fail_before_reading_runs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    changes: dict[str, Any],
    message: str,
) -> None:
    assert cli.main(["compare", str(_plan(tmp_path, **changes)), "missing.json"]) == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"schema_version": 2}, "unsupported run schema"),
        ({"evaluation_revision": "latest"}, "different evaluation revision"),
        ({"through_step": 0}, "different through_step"),
        ({"judge_repeats": 2}, "different judge repeat count"),
        ({"steps": []}, "at least one planned step"),
        ({"exit_reason": "other"}, "unknown exit_reason"),
        ({"attempted_steps": 0}, "inconsistent run summary"),
        ({"project": "elsewhere"}, "outside the plan"),
        ({"started_at": "2026-01-01"}, "include a timezone"),
        ({"score": float("nan")}, "trajectory score must be a number"),
    ],
)
def test_incompatible_runs_cannot_enter_confirmation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    changes: dict[str, Any],
    message: str,
) -> None:
    path = _run(tmp_path, "p1", "base", 0.5)
    path.write_text(json.dumps(json.loads(path.read_text()) | changes))
    assert cli.main(["compare", str(_plan(tmp_path)), str(path)]) == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"attempted": False}, "does not match the planned skip or attempt"),
        ({"step_index": 1}, "step indices must start at zero"),
        ({"exit_reason": "crash"}, "a failed step must have a zero score"),
        ({"evaluation": {"status": "skipped", "score": 0}}, "a successful step must be scored"),
        (
            {"evaluation": {"status": "scored", "score": 0.5, "judge_scores": []}},
            "inconsistent number of judge ratings",
        ),
        ({"evaluation": {"status": "scored", "score": 0.5, "judge_scores": [0]}}, "judge ratings do not match"),
    ],
)
def test_invalid_steps_fail_with_manifest_context(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    changes: dict[str, Any],
    message: str,
) -> None:
    path = _run(tmp_path, "p1", "base", 0.5)
    data = json.loads(path.read_text())
    data["steps"][0].update(changes)
    path.write_text(json.dumps(data))
    assert cli.main(["compare", str(_plan(tmp_path)), str(path)]) == 2
    error = capsys.readouterr().err
    assert str(path) in error and message in error


def test_fixed_confirmation_refuses_missing_surplus_or_duplicate_runs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan = str(_plan(tmp_path))
    runs = [str(_run(tmp_path, project, arm, 0.5)) for project in ("p1", "p2") for arm in ("base", "new")]
    extra = str(_run(tmp_path, "p1", "base", 0.5, repeat=2))
    for selected, error in [
        (runs[:-1], "fixed budget is 1 run(s), found 0"),
        ([*runs, extra], "fixed budget is 1 run(s), found 2"),
        ([*runs, runs[0]], "duplicate run ID"),
    ]:
        assert cli.main(["compare", plan, *selected]) == 2
        assert error in capsys.readouterr().err
