"""Freeze a confirmation and consume its holdout in one durable transaction."""

import json
import os
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from .config import ConfigError, ForgeConfig, HarnessConfig
from .evaluator import Evaluation
from .sandbox import require_private
from .splits import Split, Splits, Task, near_duplicate, related_test_groups


@dataclass(frozen=True)
class Confirmation:
    id: str
    decision_revision: str


def _ledger_path() -> Path:
    state = os.environ.get("XDG_STATE_HOME")
    root = Path(state) if state else Path.home() / ".local" / "state"
    return root / "forge" / "confirmations.sqlite3"


def _digest(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@contextmanager
def _ledger(workspace_root: Path) -> Iterator[sqlite3.Connection]:
    path = _ledger_path()
    require_private(path, workspace_root, label="confirmation ledger")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with closing(sqlite3.connect(path)) as db, db:
            # Serialize exposure checks and writes across launches.
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS confirmations (id TEXT PRIMARY KEY, freeze TEXT NOT NULL, result TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS seen_groups (kind TEXT, label TEXT, split TEXT NOT NULL, "
                "confirmation_id TEXT, PRIMARY KEY (kind, label))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS seen_prompts (tokens TEXT PRIMARY KEY, split TEXT NOT NULL, "
                "confirmation_id TEXT)"
            )
            yield db
    except sqlite3.Error as e:
        raise ConfigError(f"could not write the confirmation ledger: {e}") from e


def _check_exposures(
    db: sqlite3.Connection, tasks: Iterable[Task], *, fresh: frozenset[str] = frozenset()
) -> list[str]:
    tasks = tuple(tasks)
    existing_groups: dict[tuple[str, str], tuple[Split, str | None]] = {
        (kind, label): (split, prior)
        for kind, label, split, prior in db.execute("SELECT kind, label, split, confirmation_id FROM seen_groups")
    }
    existing_prompts: list[tuple[tuple[str, ...], Split, str | None]] = [
        (tuple(json.loads(raw)), split, prior)
        for raw, split, prior in db.execute("SELECT tokens, split, confirmation_id FROM seen_prompts ORDER BY tokens")
    ]
    used: dict[str, tuple[str | None, str]] = {}
    for task in tasks:
        matches = [
            (f"shared {kind} {label!r}", *match)
            for kind, label in task.groups()
            if (match := existing_groups.get((kind, label))) is not None
        ]
        matches.extend(
            ("near-duplicate prompt", previous, prior)
            for _, current in task.comparisons()
            for earlier, previous, prior in existing_prompts
            if (task.split != previous or task.split == "test") and near_duplicate(current, earlier)
        )
        for label, previous, prior in matches:
            if task.split != previous:
                raise ConfigError(f"split leakage: {task.name}: {label} was already used in {previous}")
            if task.split == "test":
                used.setdefault(task.name, (prior, label))
    if not used and not fresh:
        return []
    for component in related_test_groups(tasks):
        selected = fresh.intersection(component)
        earlier = next((name for name in component if name in used), None)
        if earlier is not None:
            prior, _ = used[earlier]
            if selected:
                name = min(selected)
                _, reason = used.get(name, (prior, f"related to {earlier}"))
                raise ConfigError(f"holdout already used by confirmation {prior}: {name}: {reason}")
            for name in component:
                used.setdefault(name, (prior, f"related to {earlier}"))
        elif selected and len(selected) != len(component):
            raise ConfigError(f"select every project in the related test group: {', '.join(component)}")
    return sorted(used)


def _record_exposures(db: sqlite3.Connection, tasks: Iterable[Task], confirmation_id: str | None = None) -> None:
    tasks = tuple(tasks)
    groups = {group: task.split for task in tasks for group in task.groups()}
    prompts = {tokens: task.split for task in tasks for _, tokens in task.comparisons()}
    db.executemany(
        "INSERT INTO seen_groups VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
        ((kind, label, split, confirmation_id) for (kind, label), split in groups.items()),
    )
    db.executemany(
        "INSERT INTO seen_prompts VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
        ((json.dumps(tokens), split, confirmation_id) for tokens, split in prompts.items()),
    )


def check_corpus_exposure(workspace_root: Path, splits: Splits) -> list[str]:
    """Find used tests and reject moved material without changing the ledger."""
    path = _ledger_path()
    if not path.exists():
        return []
    require_private(path, workspace_root, label="confirmation ledger")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db, db:
            db.execute("BEGIN")
            tables = {name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
            if not tables:
                return []
            if not {"confirmations", "seen_groups", "seen_prompts"}.issubset(tables):
                raise ConfigError("confirmation ledger has an incomplete schema")
            return _check_exposures(db, splits.tasks.values())
    except sqlite3.Error as e:
        raise ConfigError(f"could not read the confirmation ledger: {e}") from e


def record_run_exposure(workspace_root: Path, tasks: Iterable[Task], catalog: Iterable[Task]) -> None:
    """Keep development and validation material in its original split."""
    with _ledger(workspace_root) as db:
        _check_exposures(db, catalog)
        _record_exposures(db, tasks)


def reserve_holdout(
    config: ForgeConfig,
    splits: Splits,
    evaluation: Evaluation,
    harness: HarnessConfig,
    executable: Path,
    rule_file: Path,
    variables: dict[str, str],
    repeat: int,
    *,
    projects: Iterable[str] = (),
    baseline: tuple[HarnessConfig, Path] | None = None,
    judge_repeats: int = 1,
) -> Confirmation:
    """Commit the frozen run inputs and retire the test tasks before scoring."""
    tasks = splits.test_tasks(projects)
    if not tasks:
        raise ConfigError("a confirmation needs at least one test project")
    for task in tasks:
        evaluation.plans(task.project)
    rule_bytes = rule_file.read_bytes()
    rule = rule_bytes.decode("utf-8")
    if not rule.strip():
        raise ConfigError("a confirmation needs a non-empty decision rule")
    confirmation = Confirmation(str(uuid4()), sha256(rule_bytes).hexdigest())
    frozen = {
        "candidate": asdict(harness),
        "executable_sha256": sha256(executable.read_bytes()).hexdigest(),
        "agent_environment_sha256": _digest(variables),
        "agent_environment_names": sorted(variables),
        "decision_rule": rule,
        "decision_revision": confirmation.decision_revision,
        "repeat": repeat,
        "judge_repeats": judge_repeats,
        "step_timeout_s": config.step_timeout_s,
        "split_revision": splits.revision,
        "evaluation_revision": evaluation.revision,
        "tasks": {
            task.name: {
                "prompt_sha256": _digest([step.text() for step in task.project.steps]),
                "seed_commit": task.seed.commit if task.seed is not None else None,
            }
            for task in tasks
        },
    }
    if baseline is not None:
        control, control_executable = baseline
        frozen["baseline"] = asdict(control)
        frozen["baseline_executable_sha256"] = sha256(control_executable.read_bytes()).hexdigest()
    with _ledger(config.workspace_root) as db:
        _check_exposures(db, splits.tasks.values(), fresh=frozenset(task.name for task in tasks))
        _record_exposures(db, tasks, confirmation.id)
        db.execute("INSERT INTO confirmations (id, freeze) VALUES (?, ?)", (confirmation.id, json.dumps(frozen)))
    return confirmation


def finish_confirmation(workspace_root: Path, confirmation_id: str, exit_code: int, run_ids: list[str]) -> None:
    result = json.dumps({"exit_code": exit_code, "run_ids": run_ids})
    with _ledger(workspace_root) as db:
        db.execute("UPDATE confirmations SET result = ? WHERE id = ?", (result, confirmation_id))
