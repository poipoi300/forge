"""Execute isolated prompt trajectories and persist their outcomes."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

from forge import claude_bridge
from forge.claude_messages import MessagesAPI
from forge.config import ConfigError, ForgeConfig, HarnessConfig, PinnedSeed
from forge.evaluator import Evaluation, Score, Verifiable, score_step
from forge.prompts import ProjectPrompts, PromptStep, validate_project_name
from forge.pstack import PLUGIN_PATH, stage_plugin
from forge.sandbox import PROMPT_PATH, TELEMETRY_PATH, SandboxResult, run_isolated, snapshot, verify_sandbox
from forge.splits import Split
from forge.telemetry import ExitReason, Usage, read_telemetry

from .evaluation_probes import ENTRYPOINT

# Runtime caches and repository metadata do not belong in the next snapshot.
_SKIP_COPY = {".git", "node_modules", ".venv", "target", "__pycache__"}
_PLACEHOLDER = re.compile(r"\{(prompt|prompt_path|telemetry_path)\}")

type SkipReason = Literal["prior_step_failed", "through_step"]
type PromptSnapshot = str | OSError | ValueError


@dataclass(frozen=True)
class StepResult:
    """Attempted or skipped step, with log names relative to its manifest."""

    run_id: str
    project: str
    harness: str
    step_index: int
    step_name: str
    prompt_file: str
    skip_reason: SkipReason | None = None
    command: tuple[str, ...] | None = None
    workspace: str | None = None
    starting_head: str | None = None
    started_at: str | None = None
    duration_s: float | None = None
    time_limit_s: float | None = None
    exit_reason: ExitReason | None = None
    exit_code: int | None = None
    stdout_log: str | None = None
    stderr_log: str | None = None
    telemetry: Usage = field(default_factory=Usage)
    evaluation: Score | None = None

    @property
    def ok(self) -> bool:
        return self.exit_reason == "ok"

    @property
    def attempted(self) -> bool:
        return self.skip_reason is None

    @property
    def timed_out(self) -> bool:
        return self.exit_reason == "timeout"

    def manifest(self) -> dict[str, object]:
        data = {
            **asdict(self),
            "attempted": self.attempted,
            "timed_out": self.timed_out,
            "telemetry": self.telemetry.manifest(),
        }
        if self.evaluation is not None:
            data["evaluation"] = self.evaluation.manifest()
        else:
            del data["evaluation"]
        return data


@dataclass(frozen=True)
class RunResult:
    """One invocation of a project's full or capped prompt sequence."""

    run_id: str
    project: str
    harness: str
    started_at: str
    duration_s: float
    through_step: int | None
    exit_reason: ExitReason
    steps: tuple[StepResult, ...]
    manifest_path: Path
    evaluation_revision: str | None = None
    judge_repeats: int = 1
    task_fingerprint: str | None = None
    confirmation_id: str | None = None
    split: Split | None = None
    split_revision: str | None = None
    decision_revision: str | None = None
    pstack_revision: str | None = None

    @property
    def score(self) -> float | None:
        scores = [step.evaluation for step in self.steps if step.evaluation is not None]
        if not scores:
            return None
        return 0.0 if any(score.status == "tampered" for score in scores) else mean(score.value for score in scores)

    def manifest(self) -> dict[str, object]:
        usage = [step.telemetry for step in self.steps if step.attempted]
        costs = [measurement.cost_usd for measurement in usage if measurement.cost_usd is not None]
        data: dict[str, object] = {
            "schema_version": 1,
            "run_id": self.run_id,
            "project": self.project,
            "harness": self.harness,
            "started_at": self.started_at,
            "duration_s": self.duration_s,
            "through_step": self.through_step,
            "exit_reason": self.exit_reason,
            "attempted_steps": len(usage),
            "skipped_steps": len(self.steps) - len(usage),
            "coverage": {
                "tokens": sum(measurement.tokens is not None for measurement in usage),
                "cost_usd": len(costs),
                "quota_percent": sum(measurement.quota_percent is not None for measurement in usage),
            },
            "cost_usd_per_attempted_task": mean(costs) if costs and len(costs) == len(usage) else None,
            "steps": [step.manifest() for step in self.steps],
        }
        if self.score is not None:
            data["score"] = self.score
            data["evaluation_revision"] = self.evaluation_revision
            data["judge_repeats"] = self.judge_repeats
            data["task_fingerprint"] = self.task_fingerprint
        if self.confirmation_id is not None:
            data["confirmation_id"] = self.confirmation_id
            data["decision_revision"] = self.decision_revision
        if self.split is not None:
            data["split"] = self.split
            data["split_revision"] = self.split_revision
        if self.pstack_revision is not None:
            data["pstack_revision"] = self.pstack_revision
        return data


def _write_manifest(path: Path, data: dict[str, object]) -> None:
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def _seed_workspace(previous: Path | None, workspace: Path) -> None:
    """Create the step workspace, copying the previous step's tree if any."""
    workspace.mkdir()
    if previous is None:
        return
    for entry in previous.iterdir():
        if entry.name in _SKIP_COPY:
            continue
        target = workspace / entry.name
        if entry.is_dir():
            shutil.copytree(entry, target, ignore=shutil.ignore_patterns(*_SKIP_COPY))
        else:
            shutil.copy2(entry, target)


def _checkout_seed(seed: PinnedSeed, workspace: Path) -> tuple[str, dict[str, str]]:
    env = os.environ.copy()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=workspace, env=env, capture_output=True, encoding="utf-8", errors="replace", check=True
        ).stdout.strip()

    try:
        # Git hooks can export variables that redirect Git to the caller's repo.
        for key in git("rev-parse", "--local-env-vars").splitlines():
            env.pop(key, None)
        object_format = "sha256" if len(seed.commit) == 64 else "sha1"
        git("init", "--quiet", f"--object-format={object_format}", "--template=")
        # Fetch just the pinned history and keep the fixture's path out of Git metadata.
        git(
            "fetch",
            "--quiet",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            "--",
            str(seed.repository),
            seed.commit,
        )
        git("checkout", "--quiet", "--detach", seed.commit)
        head = git("rev-parse", "--verify", "HEAD")
        if head != seed.commit:
            raise ConfigError(f"fixture {seed.repository} pin {seed.commit} checked out as {head}")
    except (OSError, subprocess.CalledProcessError) as e:
        detail = e.stderr.strip() if isinstance(e, subprocess.CalledProcessError) else str(e)
        raise ConfigError(f"could not seed from {seed.repository} at {seed.commit}: {detail}") from e
    return head, env


def verify_seed(seed: PinnedSeed) -> None:
    """Preflight the same pinned checkout a confirmation will use."""
    with TemporaryDirectory(prefix="forge-seed-") as directory:
        _checkout_seed(seed, Path(directory))


def freeze_executable(root: Path, command: str, path: Path) -> Path:
    """Copy an executable to a private path for a fixed evaluation."""
    executable = shutil.which(str(root / command) if "/" in command else command)
    if executable is None:
        raise ConfigError(f"executable not found: {command}")
    shutil.copyfile(executable, path)
    path.chmod(0o500)
    return path


def _render_command(harness: HarnessConfig, prompt: str, prompt_path: str, telemetry_path: str) -> tuple[str, ...]:
    fields = {"prompt": prompt, "prompt_path": prompt_path, "telemetry_path": telemetry_path}
    command = tuple(_PLACEHOLDER.sub(lambda match: fields[match[1]], part) for part in harness.command)
    budget = harness.claude_budget
    if budget is None:
        return command
    if harness.pstack_revision is not None:
        command += ("--plugin-dir", PLUGIN_PATH)
        prompt = f"/pstack:poteto-mode {prompt}"
    return (
        *command,
        "--model",
        budget.model,
        "--max-turns",
        str(budget.max_turns),
        "--bare",
        "--no-session-persistence",
        "--strict-mcp-config",
        "--permission-mode",
        "acceptEdits",
        "--allowedTools",
        "Bash",
        "--disallowedTools",
        "WebFetch,WebSearch",
        "--output-format",
        "json",
        "--print",
        prompt,
    )


@dataclass(frozen=True)
class AgentEnvironment:
    variables: dict[str, str] = field(default_factory=dict)
    frozen_executable: Path | None = None
    messages_api: MessagesAPI | None = None
    pstack_plugin: Path | None = None

    def for_harness(self, harness: HarnessConfig, evaluation: Evaluation | None) -> AgentEnvironment:
        """Validate access to the model before starting an isolated arm."""
        if harness.claude_budget is None:
            return self
        if evaluation is None:
            raise ConfigError(f"{harness.name} requires --evaluation for isolation")
        if self.variables:
            raise ConfigError(f"{harness.name} does not accept --agent-env")
        return self if self.messages_api is not None else replace(self, messages_api=MessagesAPI.from_environment())


def _snapshot_prompt(step: PromptStep) -> PromptSnapshot:
    try:
        prompt: str = step.text()
        return prompt
    except (OSError, ValueError) as e:
        # Keep the read error with its step so the trajectory still records the failure.
        return e


def _task_fingerprint(config: ForgeConfig, project: ProjectPrompts, prompts: tuple[PromptSnapshot, ...]) -> str | None:
    if any(not isinstance(prompt, str) for prompt in prompts):
        return None
    seed = config.seeds.get(project.project)
    task = {
        "seed_commit": seed.commit if seed is not None else None,
        "step_timeout_s": config.step_timeout_s,
        "prompts": [(step.index, step.name, prompt) for step, prompt in zip(project.steps, prompts, strict=True)],
    }
    return sha256(json.dumps(task, sort_keys=True).encode()).hexdigest()


def _run_evaluated_harness(
    harness: HarnessConfig,
    command: tuple[str, ...],
    prompt: str,
    workspace: Path,
    timeout: float,
    environment: AgentEnvironment,
) -> tuple[SandboxResult, Usage, ExitReason | None]:
    executable = environment.frozen_executable or shutil.which(command[0])
    if executable is None:
        raise ConfigError(f"harness executable not found: {command[0]}")
    with TemporaryDirectory(prefix="forge-agent-") as directory:
        scratch = Path(directory)
        prompt_file = scratch / "prompt.md"
        prompt_file.write_text(prompt, encoding="utf-8")
        telemetry = scratch / "io"
        telemetry.mkdir()
        mounts: tuple[tuple[Path, str], ...] = ()
        launcher: tuple[str, ...] = ()
        variables = environment.variables
        with ExitStack() as resources:
            if harness.claude_budget is not None:
                assert environment.messages_api is not None
                socket = scratch / "model.sock"
                resources.enter_context(environment.messages_api.listen(socket, harness.claude_budget))
                bridge = "/run/forge/claude_bridge.py"
                mounts = ((socket, claude_bridge.SOCKET), (Path(__file__).with_name("claude_bridge.py"), bridge))
                launcher = ("/usr/bin/python3", bridge)
                variables = {
                    "ANTHROPIC_API_KEY": "forge-model-gateway",
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                    "CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING": "1",
                }
                if harness.pstack_revision is not None:
                    plugin = environment.pstack_plugin or stage_plugin(scratch, harness.pstack_revision)
                    mounts += ((plugin, PLUGIN_PATH),)
            completed = run_isolated(
                command,
                workspace,
                timeout,
                prompt=prompt_file,
                telemetry=telemetry,
                harness_executable=Path(executable).resolve(),
                variables=variables,
                agent_mounts=mounts,
                agent_launcher=launcher,
            )
        usage, reason = read_telemetry(
            telemetry / "telemetry.json",
            completed.stdout if harness.telemetry_format == "claude-json" else b"",
        )
    return completed, usage, reason


def _run_step(
    config: ForgeConfig,
    harness: HarnessConfig,
    step: PromptStep,
    result: StepResult,
    workspace: Path,
    previous: Path | None,
    meta_dir: Path,
    agent_environment: AgentEnvironment | None,
    interface: str | None,
    frozen_prompt: PromptSnapshot | None,
) -> StepResult:
    """Attempt a step and persist subprocess logs even on failure."""
    name = workspace.name
    telemetry_path = meta_dir / f"{name}.telemetry.json"
    started = datetime.now(tz=UTC)
    clock_start = time.monotonic()
    time_limit_s = config.step_timeout_s
    command: tuple[str, ...] | None = None
    exit_code: int | None = None
    exit_reason: ExitReason = "harness_error"
    stdout = b""
    stderr = b""
    starting_head = None
    env = None
    telemetry = Usage()
    reported_reason = None
    tampered = False
    try:
        if agent_environment is not None and previous is not None:
            snapshot(previous, workspace)
        else:
            _seed_workspace(previous, workspace)
        if previous is None and step.index == 0 and (seed := config.seeds.get(result.project)) is not None:
            starting_head, env = _checkout_seed(seed, workspace)
        if isinstance(frozen_prompt, OSError | ValueError):
            raise frozen_prompt
        prompt = step.text() if frozen_prompt is None else frozen_prompt
        if agent_environment is None:
            command = _render_command(harness, prompt, str(step.path.resolve()), str(telemetry_path))
            completed = subprocess.run(
                command,
                cwd=workspace,
                env=env,
                capture_output=True,
                timeout=time_limit_s,
                check=False,
            )
            exit_code = completed.returncode
            stdout, stderr = completed.stdout, completed.stderr
        else:
            if interface is not None:
                prompt += (
                    f"\n\n## Forge evaluation interface\n\nExpose the product through an executable ./{ENTRYPOINT} "
                    "in the repository root. Forge tests its public commands or HTTP endpoints from outside "
                    "the sandbox. Each case starts in a fresh workspace with networking disabled.\n\n"
                    f"{interface}\n"
                )
            command = _render_command(harness, prompt, PROMPT_PATH, TELEMETRY_PATH)
            isolated, telemetry, reported_reason = _run_evaluated_harness(
                harness,
                command,
                prompt,
                workspace,
                time_limit_s,
                agent_environment,
            )
            exit_code = isolated.returncode
            stdout, stderr = isolated.stdout, isolated.stderr
            tampered = isolated.tampered
            if exit_code is None:
                exit_reason = "timeout"
    except subprocess.TimeoutExpired as e:
        exit_reason = "timeout"
        stdout = e.stdout or b""
        stderr = e.stderr or b""
    except ConfigError as e:
        if (
            previous is None
            and starting_head is None
            and command is None
            and step.index == 0
            and result.project in config.seeds
        ):
            shutil.rmtree(workspace)
        stderr = str(e).encode(errors="backslashreplace")
    except FileNotFoundError as e:
        stderr = f"harness input or executable not found: {e}".encode(errors="backslashreplace")
    except (OSError, ValueError) as e:
        stderr = f"could not prepare or start harness: {e}".encode(errors="backslashreplace")

    duration = time.monotonic() - clock_start
    if agent_environment is None:
        telemetry, reported_reason = read_telemetry(
            telemetry_path, stdout if harness.telemetry_format == "claude-json" else b""
        )
    if exit_code is not None:
        exit_reason = "ok" if exit_code == 0 else "crash"
        if reported_reason is not None and exit_code >= 0:
            exit_reason = reported_reason
    if tampered:
        exit_reason = "gate_fail"

    stdout_log = f"{name}.stdout.txt"
    stderr_log = f"{name}.stderr.txt"
    (meta_dir / stdout_log).write_bytes(stdout)
    (meta_dir / stderr_log).write_bytes(stderr)
    return replace(
        result,
        command=command,
        workspace=str(workspace) if workspace.is_dir() else None,
        starting_head=starting_head,
        started_at=started.isoformat(),
        duration_s=round(duration, 3),
        time_limit_s=time_limit_s,
        exit_reason=exit_reason,
        exit_code=exit_code,
        stdout_log=stdout_log,
        stderr_log=stderr_log,
        telemetry=telemetry,
        evaluation=Score("tampered") if tampered else None,
    )


def run_project(
    config: ForgeConfig,
    project_prompts: ProjectPrompts,
    harness_name: str | None = None,
    through_step: int | None = None,
    *,
    evaluation: Evaluation | None = None,
    agent_environment: AgentEnvironment | None = None,
    judge_repeats: int = 1,
    confirmation_id: str | None = None,
    split: Split | None = None,
    split_revision: str | None = None,
    decision_revision: str | None = None,
) -> RunResult:
    """Run a trajectory in a fresh directory and record every planned step.

    through_step is the last allowed step index, inclusive. A failed step
    stops execution because later steps build on the preceding step's output.
    """
    project = project_prompts.project
    validate_project_name(project)
    if judge_repeats < 1 or (judge_repeats != 1 and evaluation is None):
        raise ConfigError("judge_repeats must be positive and requires an evaluation to exceed one")
    harness = config.harness(harness_name)
    environment = (agent_environment or AgentEnvironment()).for_harness(harness, evaluation)
    plans = evaluation.plans(project_prompts) if evaluation is not None else ()
    prompts: tuple[PromptSnapshot, ...] = ()
    task_fingerprint = None
    if evaluation is not None:
        verify_sandbox(config.workspace_root)
        agent_environment = environment
        prompts = tuple(_snapshot_prompt(step) for step in project_prompts.steps)
        task_fingerprint = _task_fingerprint(config, project_prompts, prompts)
    started = datetime.now(tz=UTC)
    clock_start = time.monotonic()
    run_id = str(uuid4())
    run_root = config.workspace_root.resolve() / project / run_id
    run_root.mkdir(parents=True, exist_ok=False)
    meta_dir = run_root / "meta"
    meta_dir.mkdir()

    results: list[StepResult] = []
    previous: Path | None = None
    exit_reason: ExitReason = "ok"
    for position, step in enumerate(project_prompts.steps):
        result = StepResult(run_id, project, harness.name, step.index, step.name, str(step.path))
        workspace = run_root / f"step-{step.index:02d}-{step.name}"
        plan = plans[position] if evaluation is not None else None
        points = len(plan.cases) if isinstance(plan, Verifiable) else len(plan.rubric) if plan is not None else 0
        if through_step is not None and step.index > through_step:
            result = replace(result, skip_reason="through_step")
        elif exit_reason != "ok":
            result = replace(result, skip_reason="prior_step_failed")
        else:
            interface = plan.interface if isinstance(plan, Verifiable) else None
            result = _run_step(
                config,
                harness,
                step,
                result,
                workspace,
                previous,
                meta_dir,
                agent_environment,
                interface,
                prompts[position] if evaluation is not None else None,
            )
            if plan is not None and evaluation is not None and result.evaluation is None:
                if not result.ok:
                    result = replace(result, evaluation=Score("failed", total=points))
                else:
                    try:
                        score = score_step(workspace, evaluation, project, position, judge_repeats)
                    except (ConfigError, OSError, ValueError) as e:
                        (meta_dir / f"{workspace.name}.evaluation.stderr.txt").write_text(str(e), encoding="utf-8")
                        result = replace(result, exit_reason="harness_error", evaluation=Score("error", total=points))
                    else:
                        reason = "gate_fail" if score.status in {"gate_fail", "tampered"} else "ok"
                        result = replace(result, exit_reason=reason, evaluation=score)
            assert result.exit_reason is not None
            exit_reason = result.exit_reason
            previous = workspace
        if plan is not None and not result.attempted:
            result = replace(result, evaluation=Score("skipped", total=points))
        if result.evaluation is not None and result.evaluation.status == "tampered":
            result = replace(result, evaluation=Score("tampered", total=points))
        _write_manifest(meta_dir / f"{workspace.name}.json", result.manifest())
        results.append(result)

    run = RunResult(
        run_id=run_id,
        project=project,
        harness=harness.name,
        started_at=started.isoformat(),
        duration_s=round(time.monotonic() - clock_start, 3),
        through_step=through_step,
        exit_reason=exit_reason,
        steps=tuple(results),
        manifest_path=meta_dir / "run.json",
        evaluation_revision=evaluation.revision if evaluation is not None else None,
        judge_repeats=judge_repeats,
        task_fingerprint=task_fingerprint,
        confirmation_id=confirmation_id,
        split=split,
        split_revision=split_revision,
        decision_revision=decision_revision,
        pstack_revision=harness.pstack_revision,
    )
    _write_manifest(run.manifest_path, run.manifest())
    return run
