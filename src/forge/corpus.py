"""Check a corpus against per-split targets frozen from comparator pilots."""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from typing import Literal, get_args

from .comparison_inputs import PilotSizing, load_pilot_sizing
from .evaluator import Evaluation, Judgment, Verifiable
from .requirements import ConfigError
from .splits import Split, Splits, related_groups

type TaskKind = Literal["verifiable", "judgment"]


@dataclass(frozen=True)
class FamilyCount:
    split: Split
    kind: TaskKind
    available: int
    sizing: PilotSizing


def check_family_targets(
    splits: Splits, evaluation: Evaluation, targets: Path, retired: Iterable[str]
) -> list[FamilyCount]:
    """Count a related group once, retaining unscored links between its variants."""
    retired_set = set(retired)
    unknown = sorted(evaluation.projects.keys() - splits.tasks.keys())
    if unknown:
        raise ConfigError(f"evaluation bundle contains unregistered projects: {', '.join(unknown)}")

    kinds: dict[str, TaskKind] = {}
    for name, task in splits.tasks.items():
        if name not in evaluation.projects and task.split == "development":
            continue
        plans = evaluation.plans(task.project)
        if all(isinstance(plan, Verifiable) for plan in plans):
            kinds[name] = "verifiable"
        elif all(isinstance(plan, Judgment) for plan in plans):
            kinds[name] = "judgment"
        else:
            raise ConfigError(f"{name}: a corpus trajectory must use one scoring kind throughout")

    counts: Counter[tuple[Split, TaskKind]] = Counter()
    for group in related_groups(splits.tasks.values()):
        if retired_set.intersection(group):
            continue
        group_kinds = {kinds[name] for name in group if name in kinds}
        if len(group_kinds) > 1:
            raise ConfigError(f"related trajectories must share one scoring kind: {', '.join(group)}")
        counts.update((splits.tasks[group[0]].split, kind) for kind in group_kinds)

    return [
        FamilyCount(
            split, kind, counts[split, kind], load_pilot_sizing(targets / f"{split}-{kind}.json", f"{split}-{kind}")
        )
        for split, kind in product(get_args(Split.__value__), get_args(TaskKind.__value__))
    ]
