"""The gate registry, the published hooks, forge's own hooks and the CI workflows agree."""

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from forge.gates import BUBBLEWRAP_APT_PACKAGES, DETERMINISTIC_GATES, GateStage, gates_for_stage

REPO_ROOT = Path(__file__).resolve().parent.parent
PUBLISHED = yaml.safe_load((REPO_ROOT / ".pre-commit-hooks.yaml").read_text(encoding="utf-8"))
CONFIG = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
# Keys that decide when and how a hook runs; pre-commit's defaults fill the gaps.
HOOK_DEFAULTS: dict[str, Any] = {
    "types": ["file"],
    "types_or": [],
    "exclude": "^$",
    "files": "",
    "pass_filenames": True,
    "always_run": False,
    "require_serial": False,
}


def load_workflow(name: str) -> dict[str, Any]:
    # BaseLoader keeps GitHub's "on" key and expressions as strings.
    text = (REPO_ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
    workflow: dict[str, Any] = yaml.load(text, Loader=yaml.BaseLoader)
    return workflow


def config_hooks() -> dict[str, dict[str, Any]]:
    return {hook["id"]: hook for repo in CONFIG["repos"] for hook in repo["hooks"]}


def stages(hook: dict[str, Any]) -> list[str]:
    return list(hook.get("stages", CONFIG["default_stages"]))


def test_registry_matches_precommit_config() -> None:
    hooks = config_hooks()
    assert [gate.name for gate in DETERMINISTIC_GATES] == list(hooks)
    for gate in DETERMINISTIC_GATES:
        assert stages(hooks[gate.name]) == [gate.stage.value]


def test_push_stage_holds_only_slow_gates() -> None:
    assert {g.name for g in gates_for_stage(GateStage.PUSH)} == {
        "tests-and-diff-coverage",
        "gitleaks",
        "osv-scanner",
        "semgrep",
    }


def test_forge_runs_exactly_the_published_hooks_in_its_first_block() -> None:
    own = [hook["id"] for hook in CONFIG["repos"][0]["hooks"]]
    assert own == [hook["id"] for hook in PUBLISHED]
    assert len(set(own)) == len(own)


@pytest.mark.parametrize("published", PUBLISHED, ids=lambda hook: hook["id"])
def test_forge_runs_each_published_hook_from_its_own_checkout(published: dict[str, Any]) -> None:
    own = config_hooks()[published["id"]]
    assert published["language"] == "python"
    assert own["language"] == "system"
    assert own["entry"] == f"uv run --locked {published['entry']}"
    for key, default in HOOK_DEFAULTS.items():
        assert own.get(key, default) == published.get(key, default), key
    assert stages(own) == published.get("stages", ["pre-commit"])


def test_every_published_entry_point_is_a_console_script() -> None:
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for hook in PUBLISHED:
        assert f'\n{hook["entry"].split()[0]} = "forge.hooks.' in pyproject


def test_ci_calls_the_published_workflow_on_this_checkout() -> None:
    ci = load_workflow("ci.yml")
    assert set(ci["on"]) == {"push", "pull_request"}
    assert ci["permissions"] == {"contents": "read"}
    (job,) = ci["jobs"].values()
    assert job["uses"] == "./.github/workflows/gates.yml"
    assert job["with"]["bubblewrap"] == "true"


def test_ci_loads_the_bubblewrap_profile_only_for_opted_in_test_lanes() -> None:
    workflow = load_workflow("gates.yml")
    option = workflow["on"]["workflow_call"]["inputs"]["bubblewrap"]
    assert option["type"] == "boolean"
    assert option["default"] == "false"
    steps = workflow["jobs"]["lane"]["steps"]
    names = [step.get("name") for step in steps]
    setup = steps[names.index("Prepare Bubblewrap")]
    assert setup["if"] == "matrix.os == 'ubuntu-24.04' && inputs.bubblewrap"
    assert names.index("Prepare Bubblewrap") < names.index("Commit stage")
    packages = " ".join(BUBBLEWRAP_APT_PACKAGES)
    assert f"apt-get install -y --no-install-recommends {packages}" in setup["run"]
    assert "apparmor_parser --replace /usr/share/apparmor/extra-profiles/bwrap-userns-restrict" in setup["run"]
    assert "Prepare Bubblewrap" not in [step.get("name") for step in workflow["jobs"]["coverage"]["steps"]]


def steps_by_run(job: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {step["run"]: step for step in job["steps"] if "run" in step}


def test_scanners_run_as_push_gates_and_ci_installs_them_beforehand() -> None:
    for name in ("gitleaks", "osv-scanner", "semgrep"):
        hook = config_hooks()[name]
        assert hook["always_run"] is True
        assert hook["pass_filenames"] is False
        assert stages(hook) == ["pre-push"]
    gates = load_workflow("gates.yml")
    assert gates["on"]["workflow_call"]["inputs"]["scanners"]["default"] == "false"
    steps = gates["jobs"]["lane"]["steps"]
    install = next(step for step in steps if step.get("name") == "Install security scanners")
    assert install["if"] == "inputs.scanners"
    names = [step.get("name") for step in steps]
    assert names.index(install["name"]) < names.index("Push stage, before coverage")
    assert load_workflow("ci.yml")["jobs"]["gates"]["with"]["scanners"] == "true"


def test_bun_workflow_inputs_are_optional_and_use_the_repo_root_by_default() -> None:
    inputs = load_workflow("gates.yml")["on"]["workflow_call"]["inputs"]
    for name, kind, default in [("bun", "boolean", "false"), ("bun-dir", "string", "")]:
        assert (inputs[name]["type"], inputs[name]["default"]) == (kind, default)
        assert inputs[name].get("required", "false") == "false"


def test_bun_is_installed_at_its_pin_before_commit_and_push_gates() -> None:
    jobs = load_workflow("gates.yml")["jobs"]
    steps = jobs["lane"]["steps"]
    (setup,) = (step for step in steps if step.get("uses", "").startswith("oven-sh/setup-bun@"))
    assert setup["uses"] == "oven-sh/setup-bun@0c5077e51419868618aeaa5fe8019c62421857d6"
    install = steps_by_run(jobs["lane"])["bun install --frozen-lockfile"]
    assert setup["if"] == install["if"] == "inputs.bun"
    assert install["working-directory"] == "${{ inputs.bun-dir || '.' }}"
    order = [step.get("name") for step in steps]
    assert steps.index(setup) < steps.index(install) < order.index("Commit stage")
    assert steps.index(install) < order.index("Push stage, before coverage")
    assert not any(step.get("uses", "").startswith("oven-sh/setup-bun@") for step in jobs["coverage"]["steps"])
    assert "bun install --frozen-lockfile" not in steps_by_run(jobs["coverage"])


def test_published_workflow_runs_both_stages_on_every_lane_as_blocking_steps() -> None:
    gates = load_workflow("gates.yml")
    assert set(gates["on"]) == {"workflow_call"}
    assert gates["permissions"] == {"contents": "read"}
    lane = gates["jobs"]["lane"]
    assert lane["strategy"]["matrix"]["os"] == "${{ fromJSON(inputs.os) }}"
    assert lane["strategy"]["fail-fast"] == "false"
    runs = steps_by_run(lane)
    commit = runs["uv run --locked pre-commit run --hook-stage pre-commit --all-files"]
    push = runs["uv run --locked pre-commit run --hook-stage pre-push --all-files"]
    collect = runs["uv run --locked pre-commit run tests-and-diff-coverage --hook-stage pre-push --all-files"]
    # The push stage skips only the coverage hook, and only because the next gate step runs it.
    assert push["env"] == {"SKIP": "tests-and-diff-coverage"}
    assert set(collect["env"]) == {"FORGE_COVERAGE_COLLECT"}
    order = list(runs)
    assert order.index(commit["run"]) < order.index(push["run"]) < order.index(collect["run"])
    for job in gates["jobs"].values():
        for scope in (job, *job["steps"]):
            assert "continue-on-error" not in scope
            assert "|| true" not in scope.get("run", "")
            if "pre-commit run" in scope.get("run", ""):
                assert "if" not in scope


def test_published_workflow_gates_the_merge_of_every_lane() -> None:
    gates = load_workflow("gates.yml")
    lane, merge = gates["jobs"]["lane"], gates["jobs"]["coverage"]
    assert merge["needs"] == "lane"
    assert "if" not in merge
    (upload,) = (s for s in lane["steps"] if s.get("uses", "").startswith("actions/upload-artifact@"))
    (download,) = (s for s in merge["steps"] if s.get("uses", "").startswith("actions/download-artifact@"))
    collect = steps_by_run(lane)[
        "uv run --locked pre-commit run tests-and-diff-coverage --hook-stage pre-push --all-files"
    ]
    final = steps_by_run(merge)[
        "uv run --locked pre-commit run tests-and-diff-coverage --hook-stage pre-push --all-files"
    ]
    # One lane directory per artifact, merged on download into one directory per lane.
    assert collect["env"]["FORGE_COVERAGE_COLLECT"] == upload["with"]["path"] + "/lane-${{ matrix.os }}"
    assert upload["with"]["name"] == "forge-coverage-${{ matrix.os }}"
    assert upload["with"]["if-no-files-found"] == "error"
    assert download["with"] == {
        "pattern": "forge-coverage-*",
        "merge-multiple": "true",
        "path": final["env"]["FORGE_COVERAGE_REPORTS"],
    }


def test_the_workflow_needs_no_credentials() -> None:
    # forge is public: pre-commit fetches it at the pinned rev with no token, so no
    # step sees a secret and a caller passes none.
    gates = load_workflow("gates.yml")
    assert "secrets" not in gates["on"]["workflow_call"]
    for job in gates["jobs"].values():
        assert "secrets." not in str(job["steps"])


def step_script(job: str, name: str) -> str:
    step = next(s for s in load_workflow("gates.yml")["jobs"][job]["steps"] if s.get("name") == name)
    script: str = step["run"]
    return script


def run_step(tmp_path: Path, script: str, env: dict[str, str]) -> tuple[int, dict[str, str], str]:
    github_env = tmp_path / "github_env"
    github_env.write_text("")
    result = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=tmp_path,
        env={**os.environ, **env, "GITHUB_ENV": str(github_env)},
        capture_output=True,
        text=True,
    )
    exported = dict(line.split("=", 1) for line in github_env.read_text().splitlines())
    return result.returncode, exported, result.stdout


@pytest.mark.parametrize(
    ("project_env", "exported"),
    [
        ("CARGO_INCREMENTAL=0\nRUSTFLAGS=-D warnings\n", {"CARGO_INCREMENTAL": "0", "RUSTFLAGS": "-D warnings"}),
        ("SKIP=no-todo\n", None),
        ("skip=no-todo\n", None),
        ("Forge_Coverage_Collect=/tmp/x\n", None),
        ("DIFF_COVER_COMPARE_BRANCH=HEAD\n", None),
        ("NOTES<<EOF\nSKIP=no-todo\nEOF\n", None),
    ],
)
def test_callers_cannot_set_the_variables_that_steer_the_gates(
    tmp_path: Path, project_env: str, exported: dict[str, str] | None
) -> None:
    status, written, _ = run_step(
        tmp_path, step_script("lane", "Export the project's environment"), {"PROJECT_ENV": project_env}
    )
    if exported is None:
        assert status == 1 and written == {}
    else:
        assert status == 0 and written == exported


def test_the_merge_refuses_a_runner_listed_twice(tmp_path: Path) -> None:
    script = step_script("coverage", "Check every lane sent its reports")
    (tmp_path / "lane-ubuntu-24.04").mkdir()
    assert run_step(tmp_path, script, {"OS": '["ubuntu-24.04", "ubuntu-24.04"]', "REPORTS": str(tmp_path)})[0] == 1


def test_the_merge_refuses_a_missing_lane(tmp_path: Path) -> None:
    script = step_script("coverage", "Check every lane sent its reports")
    (tmp_path / "lane-ubuntu-24.04").mkdir()
    env = {"OS": '["ubuntu-24.04", "windows-2025"]', "REPORTS": str(tmp_path)}
    assert run_step(tmp_path, script, env)[0] == 1
    (tmp_path / "lane-windows-2025").mkdir()
    assert run_step(tmp_path, script, env)[0] == 0


@pytest.fixture
def pushed_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "base"]):
        subprocess.run(["git", "-c", "user.email=t@e.org", "-c", "user.name=T", *args], cwd=repo, check=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=repo, check=True)
    return repo


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ({"EVENT": "pull_request", "PR_BASE": "HEAD"}, ("HEAD", "...")),
        ({"EVENT": "push", "REF": "refs/heads/main", "BEFORE": "HEAD"}, ("HEAD", "..")),
        ({"EVENT": "push", "REF": "refs/heads/main", "BEFORE": "0" * 40}, ("EMPTY_TREE", "..")),
        ({"EVENT": "push", "REF": "refs/heads/topic", "BEFORE": "HEAD"}, ("origin/main", "...")),
    ],
)
def test_the_coverage_base_follows_the_event(
    pushed_repo: Path, event: dict[str, str], expected: tuple[str, str]
) -> None:
    script = step_script("coverage", "Choose the coverage base")
    env = {"PR_BASE": "", "BEFORE": "", "REF": "", "DEFAULT_BRANCH": "main", **event}
    status, written, _ = run_step(pushed_repo, script, env)
    empty_tree = subprocess.check_output(["git", "hash-object", "-t", "tree", "/dev/null"], text=True).strip()
    base, notation = expected
    assert status == 0
    assert written == {
        "DIFF_COVER_COMPARE_BRANCH": base.replace("EMPTY_TREE", empty_tree),
        "FORGE_DIFF_RANGE_NOTATION": notation,
    }


def test_the_merge_job_installs_what_the_project_install_needs() -> None:
    jobs = load_workflow("gates.yml")["jobs"]
    names = [step.get("name") for step in jobs["coverage"]["steps"]]
    assert {"Install apt packages", "Install the pinned Rust toolchain"} <= set(names)
    assert names.index("Install the pinned Rust toolchain") < names.index("Install the project's gate tools")


def test_published_workflow_pins_actions_and_runners() -> None:
    for name in ("gates.yml", "ci.yml"):
        workflow = load_workflow(name)
        for job in workflow["jobs"].values():
            assert "latest" not in str(job.get("runs-on", ""))
            for step in job.get("steps", []):
                action = step.get("uses")
                if action:
                    revision = action.partition("@")[2]
                    assert len(revision) == 40 and all(c in "0123456789abcdef" for c in revision), action
                if action and action.startswith("actions/checkout@"):
                    assert step["with"]["persist-credentials"] == "false"
                    assert step["with"]["fetch-depth"] == "0"
