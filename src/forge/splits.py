"""Validate corpus assignments and identify related trajectories."""

import re
import tomllib
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from hashlib import sha256
from itertools import chain, combinations, product
from pathlib import Path
from types import MappingProxyType
from typing import Literal, TypeGuard

from .config import PinnedSeed
from .prompts import ProjectPrompts
from .requirements import ConfigError

type Split = Literal["development", "validation", "test"]


@dataclass(frozen=True)
class Task:
    project: ProjectPrompts
    split: Split
    family: str
    trajectory: str
    history: tuple[str, ...]
    tokens: tuple[tuple[str, ...], ...]
    seed: PinnedSeed | None = None

    @property
    def name(self) -> str:
        return self.project.project

    def groups(self) -> Iterator[tuple[str, str]]:
        yield "project", self.name
        yield "family", self.family
        yield "trajectory", self.trajectory
        for history in self.history:
            yield "history", history
        if self.seed is not None:
            yield "seed repository", str(self.seed.repository.resolve())
            yield "seed commit", self.seed.commit

    def comparisons(self) -> Iterator[tuple[str, tuple[str, ...]]]:
        for step, tokens in zip(self.project.steps, self.tokens, strict=True):
            if tokens:
                yield f"step {step.index}", tokens
        if len(self.tokens) > 1:
            yield "trajectory", tuple(chain.from_iterable(self.tokens))


@dataclass(frozen=True)
class Splits:
    source: Path
    revision: str
    tasks: MappingProxyType[str, Task]

    def test_tasks(self, projects: Iterable[str] = ()) -> tuple[Task, ...]:
        names = set(projects)
        selected = tuple(
            task for task in self.tasks.values() if task.split == "test" and (not names or task.name in names)
        )
        unknown = sorted(names - {task.name for task in selected})
        if unknown:
            raise ConfigError(f"confirmation needs test projects, got: {', '.join(unknown)}")
        return selected


def near_duplicate(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    """Compare ordered tokens and detect reused passages after reordering."""
    if min(len(left), len(right)) >= 20:
        left_shingles = set(zip(left, left[1:], left[2:], left[3:], strict=False))
        right_shingles = set(zip(right, right[1:], right[2:], right[3:], strict=False))
        size = min(len(left_shingles), len(right_shingles))
        if size >= 12 and len(left_shingles & right_shingles) >= 0.85 * size:
            return True
    for first, second in ((left, right), (right, left)):
        match = SequenceMatcher(None, first, second, autojunk=False)
        if match.quick_ratio() >= 0.85 and match.ratio() >= 0.85:
            return True
    return False


def _label(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _prompt_match(left: Task, right: Task) -> tuple[str, str] | None:
    for (first_label, first), (second_label, second) in product(left.comparisons(), right.comparisons()):
        if near_duplicate(first, second):
            return first_label, second_label
    return None


def related_test_groups(tasks: Iterable[Task]) -> list[tuple[str, ...]]:
    """Treat linked test trajectories as one independent unit."""
    return related_groups(task for task in tasks if task.split == "test")


def related_groups(tasks: Iterable[Task]) -> list[tuple[str, ...]]:
    """Find independent families after joining all related trajectories."""
    tasks = tuple(tasks)
    groups = {task.name: set(task.groups()) for task in tasks}
    components = {task.name: {task.name} for task in tasks}
    for left, right in combinations(tasks, 2):
        first, second = components[left.name], components[right.name]
        if first is second:
            continue
        if groups[left.name] & groups[right.name] or _prompt_match(left, right) is not None:
            merged = first | second
            for name in merged:
                components[name] = merged
    return sorted({tuple(sorted(component)) for component in components.values()})


def _snapshot(project: ProjectPrompts) -> tuple[ProjectPrompts, tuple[tuple[str, ...], ...]]:
    steps = tuple(replace(step, frozen_text=step.text()) for step in project.steps)
    tokens = tuple(tuple(re.findall(r"\w+", unicodedata.normalize("NFKC", step.text()).casefold())) for step in steps)
    return replace(project, steps=steps), tokens


def development_task(project: ProjectPrompts, seed: PinnedSeed | None) -> Task:
    """Capture an ad hoc prompt as development material before launch."""
    frozen, tokens = _snapshot(project)
    return Task(frozen, "development", project.project, project.project, (), tokens, seed)


def _task(project: ProjectPrompts, table: object, seed: PinnedSeed | None) -> Task:
    name = project.project
    fields = {"split", "family", "trajectory", "history", "screening", "accessible_solution"}
    if not isinstance(table, dict) or set(table) - fields:
        raise ConfigError(f"{name}: invalid split assignment fields")
    split = table.get("split")
    if split not in ("development", "validation", "test"):
        raise ConfigError(f"{name}: split must be development, validation, or test")
    family, trajectory, history = (table.get(key) for key in ("family", "trajectory", "history"))
    if not _label(family) or not _label(trajectory) or not isinstance(history, list) or not all(map(_label, history)):
        raise ConfigError(f"{name}: split assignment needs family and trajectory labels and a history array")
    accessible = table.get("accessible_solution")
    screening = table.get("screening")
    if split != "development" and (accessible is not False or not _label(screening)):
        raise ConfigError(f"{name}: held-out assignments need screening evidence and accessible_solution = false")
    frozen, tokens = _snapshot(project)
    if not all(tokens):
        raise ConfigError(f"{name}: split check needs text in every prompt")
    return Task(frozen, split, family, trajectory, tuple(history), tokens, seed)


def check_assignments(tasks: Iterable[Task]) -> None:
    tasks = tuple(tasks)
    groups: dict[tuple[str, str], Task] = {}
    for task in tasks:
        for key in task.groups():
            peer = groups.setdefault(key, task)
            if peer.split != task.split:
                raise ConfigError(f"{task.name} and {peer.name} share {key[0]} {key[1]!r} across splits")
    for left, right in combinations(tasks, 2):
        if left.split != right.split and (match := _prompt_match(left, right)) is not None:
            i, j = match
            raise ConfigError(f"near-duplicate prompts across splits: {left.name} {i}, {right.name} {j}")


def load_splits(
    path: Path, projects: dict[str, ProjectPrompts], seeds: Mapping[str, PinnedSeed] | None = None
) -> Splits:
    """Require one assignment per project and keep related tasks together."""
    try:
        source = path.read_bytes()
        data = tomllib.loads(source.decode("utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"could not read split file: {e}") from e
    assignments = data.get("projects")
    version = data.get("schema_version")
    if (
        set(data) != {"schema_version", "projects"}
        or type(version) is not int
        or version != 1
        or not isinstance(assignments, dict)
    ):
        raise ConfigError("split file needs schema_version = 1 and a projects table")
    missing, unknown = sorted(projects.keys() - assignments.keys()), sorted(assignments.keys() - projects.keys())
    if missing or unknown:
        raise ConfigError(f"split assignments must cover the prompt catalog (missing: {missing}, unknown: {unknown})")
    seed_map = seeds or {}
    tasks = {name: _task(projects[name], assignments[name], seed_map.get(name)) for name in sorted(projects)}
    check_assignments(tasks.values())
    return Splits(path, sha256(source).hexdigest(), MappingProxyType(tasks))
