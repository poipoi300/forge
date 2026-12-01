"""Load and validate forge.toml, the runner configuration."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from forge.requirements import ConfigError as ConfigError
from forge.requirements import HarnessRequirements, Requirements, parse_requirements, read_toml

CONFIG_FILENAME = "forge.toml"
_COMMIT_ID = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")


@dataclass(frozen=True)
class ClaudeBudget:
    """Shared bounds for Claude Code and the Messages relay."""

    model: str
    max_turns: int


@dataclass(frozen=True)
class HarnessConfig:
    """One agent CLI the runner can invoke.

    Attributes:
        name: Key of the [harness.<name>] table.
        command: Argv template with optional prompt and telemetry paths.
        telemetry_format: Native output format to read for usage.
        claude_budget: Enable the Messages relay with a fixed model and turn budget.
        pstack_revision: Full commit ID of the upstream Claude Code plugin.
    """

    name: str
    command: tuple[str, ...]
    telemetry_format: str | None = None
    claude_budget: ClaudeBudget | None = None
    pstack_revision: str | None = None


@dataclass(frozen=True)
class PinnedSeed:
    """A local fixture repository and the full ID of its starting commit."""

    repository: Path
    commit: str


@dataclass(frozen=True)
class ForgeConfig:
    """Validated view of forge.toml."""

    default_harness: str
    workspace_root: Path
    step_timeout_s: float
    harnesses: dict[str, HarnessConfig]
    requirements: Requirements = field(default_factory=Requirements)
    seeds: dict[str, PinnedSeed] = field(default_factory=dict)

    def harness(self, name: str | None = None) -> HarnessConfig:
        """Return the named harness, or the default when name is None."""
        key = name if name is not None else self.default_harness
        if key not in self.harnesses:
            available = ", ".join(sorted(self.harnesses))
            raise ConfigError(f"harness {key!r} not defined in forge.toml (available: {available})")
        return self.harnesses[key]


def load_config(repo_root: Path) -> ForgeConfig:
    """Parse <repo_root>/forge.toml into a ForgeConfig.

    Raises:
        ConfigError: on a missing file, unparseable TOML, missing keys, or a
            default_harness that names no [harness.*] table.
    """
    path = repo_root / CONFIG_FILENAME
    if not path.is_file():
        raise ConfigError(f"{path} not found")
    raw = read_toml(path)

    runner = raw.get("runner")
    if not isinstance(runner, dict):
        raise ConfigError("forge.toml must contain a [runner] table")

    harness_tables = raw.get("harness")
    if not isinstance(harness_tables, dict) or not harness_tables:
        raise ConfigError("forge.toml must define at least one [harness.<name>] table")

    harnesses: dict[str, HarnessConfig] = {}
    for name, table in harness_tables.items():
        command = table.get("command") if isinstance(table, dict) else None
        if not isinstance(command, list) or not command or not all(isinstance(part, str) for part in command):
            raise ConfigError(f"[harness.{name}] needs a non-empty 'command' list of strings")
        telemetry_format = table.get("telemetry_format")
        if telemetry_format is not None and telemetry_format != "claude-json":
            raise ConfigError(f"[harness.{name}] telemetry_format must be 'claude-json' when set")
        model = table.get("claude_model")
        turns = table.get("claude_max_turns")
        claude_budget = None
        if model is not None or turns is not None:
            if (
                not isinstance(model, str)
                or not model.strip()
                or type(turns) is not int
                or turns <= 0
                or telemetry_format != "claude-json"
            ):
                raise ConfigError(f"[harness.{name}] needs a Claude model, positive turn limit, and 'claude-json'")
            claude_budget = ClaudeBudget(model, turns)
        pstack_revision = table.get("pstack_revision")
        if pstack_revision is not None and (
            claude_budget is None or not isinstance(pstack_revision, str) or not _COMMIT_ID.fullmatch(pstack_revision)
        ):
            raise ConfigError(f"[harness.{name}] pstack_revision needs a full Git commit and a Claude budget")
        harnesses[name] = HarnessConfig(
            name,
            tuple(command),
            telemetry_format,
            claude_budget,
            pstack_revision.lower() if pstack_revision is not None else None,
        )

    default_harness = runner.get("default_harness")
    if not isinstance(default_harness, str) or default_harness not in harnesses:
        raise ConfigError("[runner] default_harness must name a defined [harness.*] table")

    workspace_root = runner.get("workspace_root", "runs")
    if not isinstance(workspace_root, str) or not workspace_root:
        raise ConfigError("[runner] workspace_root must be a non-empty string")

    step_timeout_s = runner.get("step_timeout_s", 3600)
    if not isinstance(step_timeout_s, int | float) or step_timeout_s <= 0:
        raise ConfigError("[runner] step_timeout_s must be a positive number")

    requirements = parse_requirements(raw.get("requirements", {}))
    for name, declaration in requirements.harnesses.items():
        if name not in harnesses or declaration.cli != harnesses[name].command[0]:
            raise ConfigError(f"[requirements.harness.{name}] cli must match the configured harness executable")
    for name, harness in harnesses.items():
        requirements.harnesses.setdefault(name, HarnessRequirements(harness.command[0]))

    seed_tables = raw.get("seed", {})
    if not isinstance(seed_tables, dict):
        raise ConfigError("forge.toml seed must be a table of [seed.<project>] entries")
    seeds: dict[str, PinnedSeed] = {}
    for project, table in seed_tables.items():
        repository = table.get("repository") if isinstance(table, dict) else None
        if not isinstance(repository, str) or not repository or "\0" in repository:
            raise ConfigError(f"[seed.{project}] repository must be a non-empty local path without NUL characters")
        commit = table.get("commit")
        if not isinstance(commit, str) or not _COMMIT_ID.fullmatch(commit):
            raise ConfigError(f"[seed.{project}] commit must be a full Git commit ID")
        seeds[project] = PinnedSeed(repository=(repo_root / repository).absolute(), commit=commit.lower())

    return ForgeConfig(
        default_harness=default_harness,
        workspace_root=repo_root / workspace_root,
        step_timeout_s=float(step_timeout_s),
        harnesses=harnesses,
        requirements=requirements,
        seeds=seeds,
    )
