"""Compare paired trajectory scores and plan an independent confirmation."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from math import inf, isfinite, sqrt, ulp
from statistics import mean, stdev, variance

from scipy.stats import chi2, nct, t

from forge.comparison_inputs import EXIT_REASONS, FAMILY_SEARCH_LIMIT, ComparisonPlan, PilotSizing, ScoredRun
from forge.config import ConfigError

type FamilyRuns = dict[str, tuple[tuple[ScoredRun, ...], ...]]


def _group(
    plan: ComparisonPlan, runs: Iterable[ScoredRun], *, pilot: bool
) -> tuple[dict[str, FamilyRuns], list[str], list[str]]:
    cells: dict[tuple[str, str], list[ScoredRun]] = defaultdict(list)
    projects = {project for names in plan.families.values() for project in names}
    arms = (plan.baseline, plan.candidate)
    ids: set[str] = set()
    confirmations: set[str | None] = set()
    for run in runs:
        if run.run_id in ids:
            raise ConfigError(f"duplicate run ID: {run.run_id}")
        if run.harness not in arms or run.project not in projects:
            raise ConfigError(f"{run.run_id}: run harness or project is outside the plan")
        ids.add(run.run_id)
        confirmations.add(run.confirmation_id)
        cells[run.harness, run.project].append(run)
    if len(confirmations) > 1:
        raise ConfigError("paired held-out runs must all come from one confirmation")

    used: dict[str, FamilyRuns] = {}
    unused: list[str] = []
    fingerprints: dict[str, set[str | None]] = defaultdict(set)
    count = plan.runs_per_project
    for arm in arms:
        used[arm] = {}
        for family, names in plan.families.items():
            members = []
            for project in names:
                cell = cells[arm, project]
                if len(cell) < count or (not pilot and len(cell) != count):
                    raise ConfigError(f"{arm}/{project}: fixed budget is {count} run(s), found {len(cell)}")
                ordered = sorted(cell, key=lambda run: (run.started_at, run.run_id))
                selected = tuple(ordered[:count])
                members.append(selected)
                fingerprints[project].update(run.task_fingerprint for run in selected)
                unused.extend(run.run_id for run in ordered[count:])
            used[arm][family] = tuple(members)
    for project, values in fingerprints.items():
        if len(values - {None}) > 1:
            raise ConfigError(f"{project}: run task fingerprints differ")
    return used, unused, sorted(project for project, values in fingerprints.items() if None in values)


def _family_quality(families: FamilyRuns) -> dict[str, float]:
    return {
        family: mean(mean(run.score for run in repeats) for repeats in projects)
        for family, projects in families.items()
    }


def _outcomes(reasons: Iterable[str]) -> dict[str, dict[str, float | int | None]]:
    counts = dict.fromkeys(EXIT_REASONS, 0)
    for reason in reasons:
        counts[reason] += 1
    total = sum(counts.values())
    return {reason: {"count": count, "rate": count / total if total else None} for reason, count in counts.items()}


def _arm_report(families: FamilyRuns, quality: dict[str, float], plan: ComparisonPlan) -> dict[str, object]:
    runs = [run for projects in families.values() for repeats in projects for run in repeats]
    attempts = [attempt for run in runs for attempt in run.attempts]
    costs = [attempt.cost_usd for attempt in attempts if attempt.cost_usd is not None]
    observed = None
    if plan.runs_per_project > 1:
        observed = mean(
            mean(variance(run.score for run in repeats) for repeats in projects) for projects in families.values()
        )
    judge = None
    if all(run.judge_variance is not None for run in runs):
        judge = mean(
            mean(mean(run.judge_variance for run in repeats if run.judge_variance is not None) for repeats in projects)
            for projects in families.values()
        )
    return {
        "quality": mean(quality.values()),
        "runs": len(runs),
        "run_ids": [run.run_id for run in runs],
        "attempted_tasks": len(attempts),
        "cost_usd_per_attempted_task": mean(costs) if costs and len(costs) == len(attempts) else None,
        "cost_usd_covered_attempts": len(costs),
        "evaluation_errors": sum(run.evaluation_errors for run in runs),
        "run_exit_reasons": _outcomes(run.exit_reason for run in runs),
        "attempt_exit_reasons": _outcomes(attempt.exit_reason for attempt in attempts),
        "observed_run_variance": observed,
        "judge_variance": judge,
        "run_variance": max(0.0, observed - judge / plan.judge_repeats)
        if observed is not None and judge is not None
        else None,
    }


def _critical(alpha: float, df: int) -> float:
    value = float(t.isf(alpha / 2, df))
    if not isfinite(value) or value <= 0:
        raise ConfigError("could not calculate a critical value for this alpha and family count")
    return value


def _power(families: int, standard_effect: float, alpha: float) -> float:
    df = families - 1
    noncentrality = sqrt(families) * standard_effect
    if noncentrality == inf:
        return 1.0
    value = float(nct.sf(_critical(alpha, df), df, noncentrality))
    if not isfinite(value):
        raise ConfigError("could not calculate power for these sizing inputs")
    return value


def _family_target(standard_effect: float, alpha: float, power: float) -> int | None:
    low, high = 1, 2
    while _power(high, standard_effect, alpha) < power:
        if high == FAMILY_SEARCH_LIMIT:
            return None
        low, high = high, min(high * 2, FAMILY_SEARCH_LIMIT)
    while high - low > 1:
        mid = (high + low) // 2
        if _power(mid, standard_effect, alpha) < power:
            low = mid
        else:
            high = mid
    return high


@dataclass(frozen=True)
class CorpusPower:
    """Confirmation power on the families a corpus has, and how far its target moves with the pilot spread."""

    power: float
    families_short: int
    families_at_sd_bounds: tuple[int | None, int | None]


def corpus_power(sizing: PilotSizing, available: int) -> CorpusPower:
    """Bound the target with the (1 - alpha) chi-square interval of the pilot's paired SD."""
    margin = sizing.target_effect - sizing.minimum_effect
    if _family_target(margin / sizing.paired_sd, sizing.alpha, sizing.power) != sizing.families_required:
        raise ConfigError("the pilot's family target does not match its sizing inputs")
    df = sizing.pilot_families - 1
    tail = sizing.alpha / 2
    bounds = (
        sizing.paired_sd * sqrt(df / float(chi2.isf(tail, df))),
        sizing.paired_sd * sqrt(df / float(chi2.ppf(tail, df))),
    )
    low, high = (_family_target(margin / sd, sizing.alpha, sizing.power) for sd in bounds)
    # A paired t interval needs two families; with fewer, no confirmation can choose a winner.
    power = _power(available, margin / sizing.paired_sd, sizing.alpha) if available >= 2 else 0.0
    return CorpusPower(power, max(0, sizing.families_required - available), (low, high))


def compare(plan: ComparisonPlan, runs: Iterable[ScoredRun], *, pilot: bool) -> dict[str, object]:
    """Use one quality contrast per family, regardless of its project or run count."""
    arms, unused, unverified = _group(plan, runs, pilot=pilot)
    baseline, candidate = plan.baseline, plan.candidate
    quality = {arm: _family_quality(families) for arm, families in arms.items()}
    differences = {family: quality[candidate][family] - quality[baseline][family] for family in plan.families}
    count = len(differences)
    effect = mean(differences.values())
    observed_sd = stdev(differences.values())
    # Subtracting two [0, 1] averages can introduce a rounding-scale spread in equal effects.
    if observed_sd <= ulp(1.0):
        observed_sd = 0.0
    reports = {arm: _arm_report(families, quality[arm], plan) for arm, families in arms.items()}
    usable = not unverified and not any(report["evaluation_errors"] for report in reports.values())
    interval = None
    if usable and observed_sd > 0:
        half_width = _critical(plan.alpha, count - 1) * observed_sd / sqrt(count)
        interval = (effect - half_width, effect + half_width)
    winner = None
    if not pilot and interval is not None:
        if interval[0] > plan.minimum_effect:
            winner = candidate
        elif interval[1] < -plan.minimum_effect:
            winner = baseline

    planning_sd = plan.paired_sd
    if pilot and usable and observed_sd > 0:
        planning_sd = observed_sd
    required = achieved_power = short = None
    if planning_sd is not None:
        standard_effect = (plan.target_effect - plan.minimum_effect) / planning_sd
        required = _family_target(standard_effect, plan.alpha, plan.power)
        achieved_power = _power(count, standard_effect, plan.alpha)
        if required is not None:
            short = max(0, required - count)
    meets_target = achieved_power >= plan.power if achieved_power is not None else None
    return {
        "schema_version": 1,
        "mode": "pilot" if pilot else "confirmation",
        "plan_sha256": plan.sha256,
        "split": plan.split,
        "evaluation_revision": plan.evaluation_revision,
        "through_step": plan.through_step,
        "baseline": baseline,
        "candidate": candidate,
        "family_count": count,
        "runs_per_project": plan.runs_per_project,
        "judge_repeats": plan.judge_repeats,
        "family_differences": differences,
        "quality_difference": effect,
        "quality_difference_ci": interval,
        "observed_paired_sd": observed_sd,
        "winner": winner,
        "underpowered": meets_target is not True,
        "arms": reports,
        "unverified_projects": unverified,
        "unused_pilot_runs": unused,
        "sizing": {
            "target_effect": plan.target_effect,
            "minimum_effect": plan.minimum_effect,
            "alpha": plan.alpha,
            "target_power": plan.power,
            "paired_sd": planning_sd,
            "families_required": required,
            "family_search_limit": FAMILY_SEARCH_LIMIT,
            "families_short": short,
            "power_at_family_count": achieved_power,
            "meets_target_power": meets_target,
        },
    }
