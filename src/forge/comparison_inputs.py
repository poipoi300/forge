"""Read comparison plans and evaluator-owned Forge run manifests."""

import json
import math
import re
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from statistics import mean, variance
from sys import float_info
from typing import get_args

from forge.config import ConfigError
from forge.prompts import PromptError, validate_project_name
from forge.telemetry import ExitReason

EXIT_REASONS: tuple[str, ...] = get_args(ExitReason.__value__)
FAMILY_SEARCH_LIMIT = 1_000_000


@dataclass(frozen=True)
class ComparisonPlan:
    split: str
    baseline: str
    candidate: str
    evaluation_revision: str
    through_step: int | None
    target_effect: float
    minimum_effect: float
    alpha: float
    power: float
    runs_per_project: int
    judge_repeats: int
    families: dict[str, tuple[str, ...]]
    paired_sd: float | None
    sha256: str


@dataclass(frozen=True)
class Attempt:
    exit_reason: str
    cost_usd: float | None


@dataclass(frozen=True)
class ScoredRun:
    run_id: str
    project: str
    harness: str
    started_at: datetime
    score: float
    exit_reason: str
    attempts: tuple[Attempt, ...]
    judge_variance: float | None
    evaluation_errors: int
    task_fingerprint: str | None
    confirmation_id: str | None = None


def _object(value: object, field: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ConfigError(f"{field} must be an object")
    return value


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ConfigError("duplicate JSON object key")
    return result


def _number(value: object, field: str, maximum: float = float_info.max) -> float:
    if not isinstance(value, int | float) or isinstance(value, bool) or not 0 <= value <= maximum:
        raise ConfigError(f"{field} must be a number between 0 and {maximum:g}")
    return float(value)


def _integer(value: object, field: str, minimum: int) -> int:
    if type(value) is not int or value < minimum:
        raise ConfigError(f"{field} must be an integer >= {minimum}")
    return value


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{field} must be a non-empty string")
    return value


def _families(value: object) -> dict[str, tuple[str, ...]]:
    families = _object(value, "families")
    if len(families) < 2:
        raise ConfigError("a plan needs at least two independent families")
    result = {}
    seen: set[str] = set()
    for family, projects in sorted(families.items()):
        _text(family, "family")
        if not isinstance(projects, list) or not projects:
            raise ConfigError(f"{family}: expected a non-empty list of projects")
        names = [_text(project, "project") for project in projects]
        for project in names:
            validate_project_name(project)
            if project in seen:
                raise ConfigError(f"{project}: each project must appear exactly once")
            seen.add(project)
        result[family] = tuple(sorted(names))
    return result


def _check_sizing_inputs(target: float, margin: float, alpha: float, power: float) -> None:
    if not margin < target or not 0 < alpha / 2 < 0.5 or not 0.5 < power < 1:
        raise ConfigError("require minimum_effect < target_effect, 0 < alpha < 1 and 0.5 < power < 1")


def load_plan(path: Path, *, pilot: bool) -> ComparisonPlan:
    try:
        content = path.read_bytes()
        raw = _object(json.loads(content, object_pairs_hook=_unique_keys), "plan")
        split = _text(raw.pop("split"), "split")
        baseline = _text(raw.pop("baseline"), "baseline")
        candidate = _text(raw.pop("candidate"), "candidate")
        if baseline == candidate:
            raise ConfigError("baseline and candidate must name distinct harnesses")
        revision = _text(raw.pop("evaluation_revision"), "evaluation_revision")
        if re.fullmatch(r"[0-9a-f]{64}", revision) is None:
            raise ConfigError("evaluation_revision must be the bundle's SHA-256")
        cap = raw.pop("through_step")
        if cap is not None:
            cap = _integer(cap, "through_step", 0)
        target = _number(raw.pop("target_effect"), "target_effect", 1)
        margin = _number(raw.pop("minimum_effect", 0), "minimum_effect", 1)
        alpha = _number(raw.pop("alpha"), "alpha", 1)
        power = _number(raw.pop("power"), "power", 1)
        _check_sizing_inputs(target, margin, alpha, power)
        repeats = _integer(raw.pop("runs_per_project"), "runs_per_project", 1)
        judges = _integer(raw.pop("judge_repeats"), "judge_repeats", 1)
        families = _families(raw.pop("families"))
        sd = None
        if not pilot:
            sd = _number(raw.pop("paired_sd"), "paired_sd", math.sqrt(2))
            if sd == 0:
                raise ConfigError("paired_sd must be positive and fixed before confirmation")
        if raw:
            raise ConfigError(f"unexpected plan fields: {', '.join(sorted(raw))}")
    except (ConfigError, OSError, ValueError, KeyError, PromptError, RecursionError) as e:
        raise ConfigError(f"{path}: invalid comparison plan: {e}") from e
    return ComparisonPlan(
        split,
        baseline,
        candidate,
        revision,
        cap,
        target,
        margin,
        alpha,
        power,
        repeats,
        judges,
        families,
        sd,
        sha256(content).hexdigest(),
    )


@dataclass(frozen=True)
class PilotSizing:
    """The sizing inputs and family target frozen in one comparator pilot report."""

    target_effect: float
    minimum_effect: float
    alpha: float
    power: float
    paired_sd: float
    pilot_families: int
    families_required: int


def load_pilot_sizing(path: Path, split: str) -> PilotSizing:
    """Read a usable family target and the inputs that produced it from a frozen pilot report."""
    try:
        report = _object(json.loads(path.read_bytes(), object_pairs_hook=_unique_keys), "pilot report")
        sizing = _object(report["sizing"], "sizing")
        required, spread = sizing["families_required"], sizing["paired_sd"]
        pilot_families = report["family_count"]
        if (
            type(report["schema_version"]) is not int
            or report["schema_version"] != 1
            or report["mode"] != "pilot"
            or report["split"] != split
            or type(required) is not int
            or not 2 <= required <= FAMILY_SEARCH_LIMIT
            or type(pilot_families) is not int
            or pilot_families < 2
            or not isinstance(spread, int | float)
            or isinstance(spread, bool)
            or not 0 < spread <= math.sqrt(2)
            or spread != report["observed_paired_sd"]
            or report["unverified_projects"] != []
        ):
            raise ValueError("invalid pilot sizing fields")
        target = _number(sizing["target_effect"], "target_effect", 1)
        margin = _number(sizing["minimum_effect"], "minimum_effect", 1)
        alpha = _number(sizing["alpha"], "alpha", 1)
        power = _number(sizing["target_power"], "target_power", 1)
        _check_sizing_inputs(target, margin, alpha, power)
    except (ConfigError, OSError, ValueError, KeyError, RecursionError) as e:
        raise ConfigError(f"{path}: need a {split} pilot report with a usable family target: {e}") from e
    return PilotSizing(target, margin, alpha, power, float(spread), pilot_families, required)


def _exit_reason(value: object) -> str:
    reason = _text(value, "exit_reason")
    if reason not in EXIT_REASONS:
        raise ConfigError(f"unknown exit_reason {reason!r}")
    return reason


def _step(step: dict[str, object], judge_repeats: int) -> tuple[Attempt | None, float, float | None, str]:
    evaluation = _object(step["evaluation"], "step evaluation")
    status = evaluation["status"]
    score = _number(evaluation["score"], "step score", 1)
    attempted = step["attempted"]
    if attempted is False and status == "skipped" and score == 0 and step["exit_reason"] is None:
        return None, 0.0, 0.0, "skipped"
    if attempted is not True:
        raise ConfigError("inconsistent step attempt")
    reason = _exit_reason(step["exit_reason"])
    telemetry = _object(step["telemetry"], "step telemetry")
    cost = telemetry["cost_usd"]
    attempt = Attempt(reason, None if cost is None else _number(cost, "cost_usd"))
    if reason != "ok":
        if (
            not isinstance(status, str)
            or status not in ("failed", "gate_fail", "tampered", "error")
            or score != 0
            or "judge_scores" in evaluation
        ):
            raise ConfigError("a failed step must have a zero score and no judge ratings")
        return attempt, 0.0, None if status == "error" else 0.0, status
    if status != "scored":
        raise ConfigError("a successful step must be scored")
    if "judge_scores" not in evaluation:
        return attempt, score, 0.0, "scored"
    ratings = evaluation["judge_scores"]
    if not isinstance(ratings, list) or len(ratings) != judge_repeats:
        raise ConfigError("inconsistent number of judge ratings")
    scores = [_number(rating, "judge score", 1) for rating in ratings]
    if not math.isclose(mean(scores), score, rel_tol=1e-12):
        raise ConfigError("judge ratings do not match the step score")
    return attempt, score, variance(scores) if judge_repeats > 1 else None, "scored"


def load_run(path: Path, plan: ComparisonPlan) -> ScoredRun:
    try:
        raw = _object(json.loads(path.read_bytes(), object_pairs_hook=_unique_keys), "run manifest")
        if _integer(raw["schema_version"], "schema_version", 1) != 1:
            raise ConfigError("unsupported run schema version")
        if raw["evaluation_revision"] != plan.evaluation_revision:
            raise ConfigError("run uses a different evaluation revision")
        confirmation_id = raw.get("confirmation_id")
        if confirmation_id is not None:
            confirmation_id = _text(confirmation_id, "confirmation_id")
            if raw.get("decision_revision") != plan.sha256:
                raise ConfigError("plan differs from the frozen confirmation decision rule")
        cap = raw["through_step"]
        if cap is not None:
            cap = _integer(cap, "through_step", 0)
        if cap != plan.through_step:
            raise ConfigError("run uses a different through_step")
        judges = _integer(raw.get("judge_repeats", 1), "judge_repeats", 1)
        if judges != plan.judge_repeats:
            raise ConfigError("run uses a different judge repeat count")
        steps = raw["steps"]
        if not isinstance(steps, list) or not steps:
            raise ConfigError("run needs at least one planned step")
        attempts = []
        scores = []
        variances = []
        tampered = False
        evaluation_errors = 0
        first_failure = "ok"
        for index, value in enumerate(steps):
            step = _object(value, "step")
            if _integer(step["step_index"], "step_index", 0) != index:
                raise ConfigError("step indices must start at zero and be consecutive")
            skip = None
            if cap is not None and index > cap:
                skip = "through_step"
            elif first_failure != "ok":
                skip = "prior_step_failed"
            if step["skip_reason"] != skip or step["attempted"] is not (skip is None):
                raise ConfigError(f"step {index} does not match the planned skip or attempt")
            attempt, score, judge_variance, status = _step(step, judges)
            if attempt is not None:
                attempts.append(attempt)
                first_failure = attempt.exit_reason
            scores.append(score)
            variances.append(judge_variance)
            tampered |= status == "tampered"
            evaluation_errors += status == "error"
        exit_reason = _exit_reason(raw["exit_reason"])
        run_score = _number(raw["score"], "trajectory score", 1)
        if (
            _integer(raw["attempted_steps"], "attempted_steps", 0) != len(attempts)
            or _integer(raw["skipped_steps"], "skipped_steps", 0) != len(steps) - len(attempts)
            or first_failure != exit_reason
            or not math.isclose(run_score, 0.0 if tampered else mean(scores), rel_tol=1e-12)
        ):
            raise ConfigError("inconsistent run summary")
        # Older manifests did not distinguish a judgment from a deterministic score.
        within_run = None
        if tampered:
            within_run = 0.0
        elif "judge_repeats" in raw and all(value is not None for value in variances):
            within_run = sum(value for value in variances if value is not None) / len(steps) ** 2
        started = datetime.fromisoformat(_text(raw["started_at"], "started_at"))
        if started.tzinfo is None:
            raise ConfigError("started_at must include a timezone")
        fingerprint = raw.get("task_fingerprint")
        if fingerprint is not None:
            fingerprint = _text(fingerprint, "task_fingerprint")
            if re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
                raise ConfigError("task_fingerprint must be a SHA-256")
        return ScoredRun(
            _text(raw["run_id"], "run_id"),
            _text(raw["project"], "project"),
            _text(raw["harness"], "harness"),
            started,
            run_score,
            exit_reason,
            tuple(attempts),
            within_run,
            evaluation_errors,
            fingerprint,
            confirmation_id,
        )
    except (ConfigError, OSError, ValueError, KeyError, RecursionError, OverflowError) as e:
        raise ConfigError(f"{path}: invalid scored run: {e}") from e
