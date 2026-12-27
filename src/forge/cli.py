"""forge command-line interface.

uv run forge list
uv run forge doctor
uv run forge run habit-tracker url-shortener
uv run forge run --all
uv run forge run --prompt "build me a pomodoro timer" --name pomodoro
uv run forge run habit-tracker --harness pi --repeat 2 --through-step 1
uv run forge compare plan.json runs/*/*/meta/run.json
uv run forge screenshots run --only hero
uv run forge seo report ../app ../library
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import TYPE_CHECKING

from forge.comparison_inputs import FAMILY_SEARCH_LIMIT, load_plan, load_run
from forge.config import CONFIG_FILENAME, ConfigError, ForgeConfig, HarnessConfig, PinnedSeed, load_config
from forge.confirmation import (
    Confirmation,
    check_corpus_exposure,
    finish_confirmation,
    record_run_exposure,
    reserve_holdout,
)
from forge.corpus import FamilyCount, check_family_targets
from forge.doctor import check_requirements, format_report, terminal_text
from forge.evaluator import Evaluation, load_evaluation
from forge.hillclimb import Hillclimb, run_hillclimb
from forge.prompts import ProjectPrompts, PromptError, PromptStep, discover_projects, validate_project_name
from forge.pstack import stage_plugin
from forge.requirements import load_project_requirements
from forge.runner import AgentEnvironment, RunResult, freeze_executable, run_project, verify_seed
from forge.sandbox import require_private, verify_sandbox
from forge.seo import command as seo
from forge.splits import Split, Splits, Task, check_assignments, development_task, load_splits, related_test_groups

if TYPE_CHECKING:
    from forge.comparison import CorpusPower


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _screenshots(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    try:
        from forge.screenshots import run as shots
    except ModuleNotFoundError as e:
        if e.name != "PIL":
            raise
        parser.error("install Forge with the screenshots extra to use this command")
    from forge.screenshots.scenario import DEFAULT_CONFIG, ScenarioError, load, select

    root = args.repo.resolve()
    try:
        scenario = select(load(root / (args.config or DEFAULT_CONFIG), root), args.only)
        code: int = shots.run(
            scenario,
            force=args.force,
            keep_run=args.keep_run,
            run_root=args.run_dir,
            changed_list=args.changed_list,
        )
        return code
    except (ScenarioError, shots.fixtures.FixtureError, shots.isolation.IsolationError) as e:
        print(f"error: {terminal_text(str(e))}", file=sys.stderr)
        return 2


def _report(run: RunResult) -> None:
    print(f"{run.project} {run.run_id}: {run.exit_reason} -> {run.manifest_path}")
    for step in run.steps:
        label = f"  step {step.step_index} ({step.step_name})"
        if not step.attempted:
            print(f"{label}: skipped ({step.skip_reason})")
            continue
        cost = step.telemetry.cost_usd
        cost_label = "unknown USD cost" if cost is None else f"{cost:g} USD"
        print(f"{label}: {step.exit_reason} in {step.duration_s}s ({cost_label}) -> {step.workspace}")
    if run.score is not None:
        print(f"  trajectory score: {run.score:.3f}")


def _custom_project(prompt_text: str, name: str, config: ForgeConfig, catalog: tuple[Task, ...]) -> ProjectPrompts:
    """Wrap an ad-hoc prompt as a single-step project, persisting the text."""
    validate_project_name(name)
    scratch_dir = config.workspace_root / "_custom-prompts"
    scratch_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = Path(mkdtemp(prefix="prompt-", dir=scratch_dir)) / "prompt.md"
    text = prompt_text + "\n"
    project = ProjectPrompts(project=name, steps=(PromptStep(0, "initial", prompt_path, text),))
    try:
        task = development_task(project, config.seeds.get(name))
        combined = (*catalog, task)
        check_assignments(combined)
        record_run_exposure(config.workspace_root, (task,), combined)
        prompt_path.write_text(text, encoding="utf-8")
    except (ConfigError, OSError):
        shutil.rmtree(prompt_path.parent)
        raise
    return project


def _corpus(root: Path, split_file: Path | None, extra_prompts: Path | None, seeds: Mapping[str, PinnedSeed]) -> Splits:
    registered = root / "evaluation" / "splits.toml"
    public_projects = discover_projects(root / "prompts")
    extra_projects = discover_projects(extra_prompts) if extra_prompts is not None else {}
    overlaps = sorted(public_projects.keys() & extra_projects.keys())
    if overlaps:
        raise ConfigError(f"extra prompts reuse registered project names: {', '.join(overlaps)}")
    path = split_file or registered
    splits = load_splits(path, public_projects | extra_projects, seeds)
    if path.resolve() != registered.resolve() and registered.is_file():
        baseline = load_splits(registered, public_projects, seeds)
        for name, task in baseline.tasks.items():
            proposed = splits.tasks[name]
            if replace(proposed, history=task.history) != task or not set(task.history).issubset(proposed.history):
                raise ConfigError(f"alternate split file changes the registered assignment for {name}")
    return splits


def _family_count(count: int | None) -> str:
    return str(count) if count is not None else f"over {FAMILY_SEARCH_LIMIT:,}"


def _power_line(count: FamilyCount, power: CorpusPower) -> str:
    sizing = count.sizing
    low, high = power.families_at_sd_bounds
    short = power.families_short
    shortfall = f", underpowered by {short} {'family' if short == 1 else 'families'}" if short else ""
    confidence = 100 * (1 - sizing.alpha)
    return (
        f"{count.split} {count.kind}: {count.available}/{sizing.families_required} independent families, "
        f"power {power.power:.2f} of {sizing.power:.2f}{shortfall}; "
        f"{_family_count(low)} to {_family_count(high)} families across the {confidence:g}% paired SD interval"
    )


def _run_selected(
    config: ForgeConfig,
    selected: list[ProjectPrompts],
    args: argparse.Namespace,
    evaluation: Evaluation | None,
    agent_environment: AgentEnvironment | None,
    *,
    harness_name: str | None,
    splits: Splits | None = None,
    confirmation: Confirmation | None = None,
) -> tuple[int, list[str]]:
    any_failed = False
    run_ids = []
    for project_prompts in selected:
        custom = args.command == "run" and args.prompt
        split: Split | None = None
        revision = None
        if custom:
            split = "development"
        elif splits is not None:
            split = splits.tasks[project_prompts.project].split
            revision = splits.revision
        for _ in range(args.repeat):
            try:
                result = run_project(
                    config,
                    project_prompts,
                    harness_name,
                    args.through_step,
                    evaluation=evaluation,
                    agent_environment=agent_environment,
                    judge_repeats=1 if args.judge_repeats is None else args.judge_repeats,
                    confirmation_id=confirmation.id if confirmation is not None else None,
                    decision_revision=confirmation.decision_revision if confirmation is not None else None,
                    split=split,
                    split_revision=revision,
                )
            except (ConfigError, PromptError, OSError) as e:
                print(f"error: {project_prompts.project}: {e}", file=sys.stderr)
                any_failed = True
                break
            _report(result)
            run_ids.append(result.run_id)
            any_failed = any_failed or result.exit_reason != "ok"
    return (1 if any_failed else 0), run_ids


def _require_private_test_inputs(splits: Splits, workspace_root: Path) -> None:
    require_private(splits.source, workspace_root, label="split file")
    for task in splits.test_tasks():
        if task.seed is not None:
            require_private(task.seed.repository, workspace_root, label="test seed repository")
        for step in task.project.steps:
            require_private(step.path, workspace_root, label="test prompt")


def _check_paired_plan(
    rule: Path,
    baseline: HarnessConfig,
    candidate: HarnessConfig,
    revision: str,
    tasks: tuple[Task, ...],
    repeat: int,
    judge_repeats: int,
) -> None:
    plan = load_plan(rule, pilot=False)
    families = {name: family for family, names in plan.families.items() for name in names}
    fields = {
        "baseline": (plan.baseline, baseline.name),
        "candidate": (plan.candidate, candidate.name),
        "evaluation_revision": (plan.evaluation_revision, revision),
        "through_step": (plan.through_step, None),
        "runs_per_project": (plan.runs_per_project, repeat),
        "judge_repeats": (plan.judge_repeats, judge_repeats),
        "projects": (set(families), {task.name for task in tasks}),
    }
    mismatches = [name for name, (planned, actual) in fields.items() if planned != actual]
    if mismatches:
        raise ConfigError(f"paired plan differs from confirmation: {', '.join(mismatches)}")
    for group in related_test_groups(tasks):
        if len({families[name] for name in group}) > 1:
            raise ConfigError(f"paired plan splits the related test group: {', '.join(group)}")


def _confirm(root: Path, args: argparse.Namespace) -> int:
    config = load_config(root)
    splits = _corpus(root, args.splits, args.prompts, config.seeds)
    selected = splits.test_tasks(args.projects)
    if not selected:
        raise ConfigError("a confirmation needs at least one test project")
    _require_private_test_inputs(splits, config.workspace_root)
    require_private(args.decision_rule, config.workspace_root, label="decision rule")
    require_private(args.evaluation, config.workspace_root)
    variables = {name: os.environ[name] for name in args.agent_env}
    harness = config.harness(args.harness)
    control = config.harness(args.baseline) if args.baseline is not None else None
    if control == harness:
        raise ConfigError("baseline and candidate must name distinct harnesses")
    verify_sandbox(config.workspace_root)
    for task in selected:
        if task.seed is not None:
            verify_seed(task.seed)
    with TemporaryDirectory(prefix="forge-confirmation-") as directory:
        scratch = Path(directory)
        frozen = freeze_executable(root, harness.command[0], scratch / "candidate")
        baseline = (
            (control, freeze_executable(root, control.command[0], scratch / "baseline"))
            if control is not None
            else None
        )
        bundle = scratch / "bundle.json"
        shutil.copyfile(args.evaluation, bundle)
        evaluation = load_evaluation(bundle, config.workspace_root)
        arms = ((harness, frozen),) if baseline is None else (baseline, (harness, frozen))
        environments = [
            AgentEnvironment(variables, executable).for_harness(arm, evaluation) for arm, executable in arms
        ]
        revisions = sorted({revision for arm, _ in arms if (revision := arm.pstack_revision) is not None})
        plugins = {revision: stage_plugin(scratch / revision, revision) for revision in revisions}
        rule = scratch / "decision"
        shutil.copyfile(args.decision_rule, rule)
        if control is not None:
            _check_paired_plan(rule, control, harness, evaluation.revision, selected, args.repeat, args.judge_repeats)
        confirmation = reserve_holdout(
            config,
            splits,
            evaluation,
            harness,
            frozen,
            rule,
            variables,
            args.repeat,
            projects=args.projects,
            baseline=baseline,
            judge_repeats=args.judge_repeats,
        )
        print(f"confirmation {confirmation.id}: holdout retired", flush=True)
        exit_code = 0
        run_ids = []
        for (arm, _), environment in zip(arms, environments, strict=True):
            if arm.pstack_revision is not None:
                environment = replace(environment, pstack_plugin=plugins[arm.pstack_revision])
            status, arm_runs = _run_selected(
                config,
                [task.project for task in selected],
                args,
                evaluation,
                environment,
                harness_name=arm.name,
                splits=splits,
                confirmation=confirmation,
            )
            exit_code = max(exit_code, status)
            run_ids.extend(arm_runs)
        finish_confirmation(config.workspace_root, confirmation.id, exit_code, run_ids)
        return exit_code


def _hillclimb(root: Path, args: argparse.Namespace) -> int:
    config = load_config(root)
    if args.splits is not None or args.prompts is not None or (root / "evaluation" / "splits.toml").is_file():
        splits = _corpus(root, args.splits, args.prompts, config.seeds)
        task = splits.tasks.get(args.project)
        if task is None:
            raise ConfigError(f"unknown project: {args.project}")
        if task.split == "test":
            raise ConfigError(f"test projects require `forge confirm`: {task.name}")
        if splits.test_tasks():
            _require_private_test_inputs(splits, config.workspace_root)
        record_run_exposure(config.workspace_root, (task,), splits.tasks.values())
        project = task.project
    else:
        projects = discover_projects(root / "prompts")
        if args.project not in projects:
            raise ConfigError(f"unknown project: {args.project}")
        project = projects[args.project]
    report, complete = run_hillclimb(
        root,
        config,
        Hillclimb(
            project,
            config.harness(args.harness),
            args.model,
            args.candidates,
            args.evaluation,
            args.feedback_evaluation,
            args.council,
        ),
    )
    print(report)
    return 0 if complete else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="forge", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="list discovered projects and their step counts")
    doctor = sub.add_parser("doctor", help="report host-tool requirements and harness availability")
    doctor.add_argument("--json", action="store_true", help="emit the machine-readable report")
    doctor.add_argument("--manifest", type=Path, help="check a forge.project.toml file or project directory")
    doctor.add_argument(
        "--trust-manifest", action="store_true", help="allow version probes for executables declared by this project"
    )

    comparison = sub.add_parser("compare", help="compare paired evaluated runs or size a confirmation from a pilot")
    comparison.add_argument("plan", type=Path, help="JSON comparison plan")
    comparison.add_argument("manifests", type=Path, nargs="+", help="evaluated run.json files")
    comparison.add_argument("--pilot", action="store_true", help="estimate sizing inputs without choosing a winner")

    run = sub.add_parser("run", help="run prompt sequences through an agent harness")
    run.add_argument("projects", nargs="*", help="project names from prompts/")
    run.add_argument("--all", action="store_true", help="run every discovered project")
    run.add_argument("--prompt", help="ad-hoc prompt text instead of a discovered project")
    run.add_argument("--name", help="project name for --prompt (required with it)")
    run.add_argument("--harness", help="harness from forge.toml (default: [runner] default_harness)")
    run.add_argument("--through-step", type=int, help="stop after this step index (0 = initial only)")
    run.add_argument("--repeat", type=int, default=1, help="number of independent runs per project (default: 1)")
    run.add_argument("--evaluation", type=Path, help="score with a private evaluator bundle (Linux Bubblewrap)")
    run.add_argument("--judge-repeats", type=int, help="independent blinded ratings per judgment step (default: 1)")
    run.add_argument(
        "--agent-env", action="append", default=[], metavar="NAME", help="pass one host variable to the evaluated agent"
    )

    check = sub.add_parser("check-splits", help="validate corpus assignments and check for leakage")
    check.add_argument("--targets", type=Path, help="directory of frozen per-split comparator pilot reports")
    check.add_argument("--evaluation", type=Path, help="evaluator bundle to count toward family targets")
    confirm = sub.add_parser("confirm", help="evaluate a frozen candidate on fresh test trajectories")
    hillclimb = sub.add_parser("hillclimb", help="run a matched Council on/off pair on an initial task")
    hillclimb.add_argument("project", help="development or validation project")
    hillclimb.add_argument("--harness", help="harness from forge.toml")
    hillclimb.add_argument("--model", required=True, help="model ID passed to the harness")
    hillclimb.add_argument("--candidates", type=int, required=True, help="fixed number of candidates per arm")
    hillclimb.add_argument("--evaluation", type=Path, required=True, help="private final evaluator bundle")
    hillclimb.add_argument("--feedback-evaluation", type=Path, help="separate private test bundle for verifiable tasks")
    hillclimb.add_argument("--council", type=Path, required=True, help="trusted Council feedback executable")
    for command in (run, check, confirm, hillclimb):
        command.add_argument("--splits", type=Path, help="split file (default: evaluation/splits.toml)")
        command.add_argument("--prompts", type=Path, help="trusted directory of additional, private prompts")
    confirm.add_argument("projects", nargs="*", help="test projects to confirm (default: every test project)")
    confirm.add_argument("--evaluation", type=Path, required=True, help="private evaluator bundle")
    confirm.add_argument(
        "--decision-rule", type=Path, required=True, help="file containing the prespecified decision rule"
    )
    confirm.add_argument("--harness", help="harness from forge.toml (default: [runner] default_harness)")
    confirm.add_argument("--baseline", help="run a baseline harness on the same test projects")
    confirm.add_argument("--judge-repeats", type=int, default=1, help="independent ratings per judgment step")
    confirm.add_argument("--repeat", type=int, default=1, help="predeclared repeats per test project (default: 1)")
    confirm.add_argument("--agent-env", action="append", default=[], metavar="NAME", help="pass one host variable")
    confirm.set_defaults(through_step=None)

    seo.register(sub)
    screenshots = sub.add_parser("screenshots", help="regenerate README screenshots in a private headless desktop")
    screenshot_commands = screenshots.add_subparsers(dest="screenshots_command", required=True)
    shoot = screenshot_commands.add_parser("run", help="capture every shot and rewrite the images that changed")
    shoot.add_argument("--repo", type=Path, default=Path(), help="project root (default: current directory)")
    shoot.add_argument(
        "--config", type=Path, help="scenario, relative to --repo (default: docs/screenshots/screenshots.toml)"
    )
    shoot.add_argument(
        "--only", action="append", default=[], metavar="NAME", help="capture only this shot (repeatable)"
    )
    shoot.add_argument("--force", action="store_true", help="rewrite images even when they look unchanged")
    shoot.add_argument("--keep-run", action="store_true", help="keep logs and captures after a successful run")
    shoot.add_argument(
        "--run-dir", type=Path, help="make the run's working directory under this one (default: the temp dir)"
    )
    shoot.add_argument(
        "--changed-list", type=Path, metavar="FILE", help="write the paths of the images this run wrote, one per line"
    )

    args = parser.parse_args(argv)
    if args.command == "seo":
        code: int = seo.run(args)
        return code
    if args.command == "screenshots":
        return _screenshots(args, screenshots)
    if args.command == "compare":
        try:
            from forge.comparison import compare
        except ModuleNotFoundError as e:
            if e.name != "scipy":
                raise
            comparison.error("install Forge with the comparison extra to use this command")

        try:
            plan = load_plan(args.plan, pilot=args.pilot)
            report = compare(plan, (load_run(path, plan) for path in args.manifests), pilot=args.pilot)
        except (ConfigError, PromptError) as e:
            print(f"error: {terminal_text(str(e))}", file=sys.stderr)
            return 2
        print(json.dumps(report, indent=2, allow_nan=False))
        return 0

    root = _repo_root()
    try:
        if args.command == "doctor":
            manifest: Path | None = args.manifest
            if args.trust_manifest and manifest is None:
                doctor.error("--trust-manifest requires --manifest")
            requirements = load_config(root).requirements if manifest is None else load_project_requirements(manifest)
            report = check_requirements(requirements, probe_versions=manifest is None or args.trust_manifest)
            print(json.dumps(asdict(report)) if args.json else format_report(report))
            return 0 if report.ok else 1
        if args.command == "check-splits":
            if (args.targets is None) != (args.evaluation is None):
                check.error("--targets and --evaluation must be supplied together")
            config = load_config(root) if (root / CONFIG_FILENAME).is_file() else None
            workspace = config.workspace_root if config is not None else root / "runs"
            splits = _corpus(root, args.splits, args.prompts, config.seeds if config is not None else {})
            used = check_corpus_exposure(workspace, splits)
            print(f"Checked {len(splits.tasks)} split assignments")
            if used:
                print(f"Used test projects: {', '.join(used)}")
            if args.targets is not None:
                try:
                    from forge.comparison import corpus_power
                except ModuleNotFoundError as e:
                    if e.name != "scipy":
                        raise
                    check.error("install Forge with the comparison extra to use --targets")
                evaluation = load_evaluation(args.evaluation, workspace)
                counts = check_family_targets(splits, evaluation, args.targets, used)
                powers = [(count, corpus_power(count.sizing, count.available)) for count in counts]
                for count, power in powers:
                    print(_power_line(count, power))
                return int(any(power.families_short for _, power in powers))
            return 0
        if args.command == "confirm":
            if args.repeat < 1:
                confirm.error("--repeat must be a positive integer")
            if args.judge_repeats < 1:
                confirm.error("--judge-repeats must be a positive integer")
            return _confirm(root, args)
        if args.command == "hillclimb":
            return _hillclimb(root, args)
        config = load_config(root)
        projects = discover_projects(root / "prompts")
        splits = None
        test_projects: set[str] = set()
        if args.command == "run" and (
            args.splits is not None or args.prompts is not None or (root / "evaluation" / "splits.toml").is_file()
        ):
            splits = _corpus(root, args.splits, args.prompts, config.seeds)
            projects = {name: task.project for name, task in splits.tasks.items()}
            test_projects = {task.name for task in splits.test_tasks()}
    except (ConfigError, PromptError, OSError, ValueError, KeyError) as e:
        print(f"error: {terminal_text(str(e))}", file=sys.stderr)
        return 2

    if args.command == "list":
        for name in sorted(projects):
            print(f"{name}: {len(projects[name].steps)} steps")
        return 0

    if args.repeat < 1:
        run.error("--repeat must be a positive integer")
    if args.evaluation is None and args.agent_env:
        run.error("--agent-env requires --evaluation")
    if args.judge_repeats is not None:
        if args.judge_repeats < 1:
            run.error("--judge-repeats must be a positive integer")
        if args.evaluation is None:
            run.error("--judge-repeats requires --evaluation")
    try:
        evaluation = load_evaluation(args.evaluation, config.workspace_root) if args.evaluation is not None else None
        variables = {name: os.environ[name] for name in args.agent_env}
        environment = AgentEnvironment(variables)
        harness = config.harnesses.get(args.harness or config.default_harness)
        if harness is not None:
            environment = environment.for_harness(harness, evaluation)
    except (ConfigError, KeyError) as e:
        print(f"error: {terminal_text(str(e))}", file=sys.stderr)
        return 2
    agent_environment = environment if evaluation is not None else None
    catalog = tuple(splits.tasks.values()) if splits is not None else ()

    if args.prompt:
        if args.projects or args.all:
            print("error: --prompt cannot be combined with project names or --all", file=sys.stderr)
            return 2
        if not args.name:
            print("error: --prompt requires --name", file=sys.stderr)
            return 2
        if args.name in test_projects:
            print(f"error: test projects require `forge confirm`: {args.name}", file=sys.stderr)
            return 2

        try:
            if splits is not None and test_projects:
                if evaluation is None:
                    raise ConfigError("use --evaluation to isolate runs when the split file includes test projects")
                _require_private_test_inputs(splits, config.workspace_root)
            selected = [_custom_project(args.prompt, args.name, config, catalog)]
        except (ConfigError, PromptError, OSError) as e:
            print(f"error: {terminal_text(str(e))}", file=sys.stderr)
            return 2
    elif args.all:
        selected = [projects[name] for name in sorted(projects.keys() - test_projects)]
    elif args.projects:
        unknown = sorted(set(args.projects) - set(projects))
        if unknown:
            print(f"error: unknown projects: {', '.join(unknown)} (see `forge list`)", file=sys.stderr)
            return 2
        held_out = sorted(test_projects.intersection(args.projects))
        if held_out:
            print(f"error: test projects require `forge confirm`: {', '.join(held_out)}", file=sys.stderr)
            return 2
        selected = [projects[name] for name in args.projects]
    else:
        print("error: give project names, --all, or --prompt", file=sys.stderr)
        return 2

    if not selected:
        print("error: no development or validation projects selected", file=sys.stderr)
        return 2
    with ExitStack() as resources:
        try:
            if harness is not None and harness.pstack_revision is not None:
                assert agent_environment is not None
                scratch = Path(resources.enter_context(TemporaryDirectory(prefix="forge-pstack-")))
                agent_environment = replace(
                    agent_environment, pstack_plugin=stage_plugin(scratch, harness.pstack_revision)
                )
            if splits is not None and not args.prompt:
                if test_projects:
                    if evaluation is None:
                        raise ConfigError("use --evaluation to isolate runs when the split file includes test projects")
                    _require_private_test_inputs(splits, config.workspace_root)
                record_run_exposure(
                    config.workspace_root, (splits.tasks[project.project] for project in selected), catalog
                )
        except (ConfigError, OSError) as e:
            print(f"error: {terminal_text(str(e))}", file=sys.stderr)
            return 2
        exit_code, _ = _run_selected(
            config, selected, args, evaluation, agent_environment, harness_name=args.harness, splits=splits
        )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
