"""The gate registry, the published hooks, forge's own hooks and the CI workflows agree."""

import hashlib
import io
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any, NamedTuple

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
    setup_uv = next(step for step in steps if step.get("uses", "").startswith("astral-sh/setup-uv@"))
    assert steps.index(setup_uv) < steps.index(install)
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


def _write_python_wrapper(path: Path, body: str) -> None:
    helper = path.with_suffix(".py")
    helper.write_text(body, encoding="utf-8")
    path.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(helper))} "$@"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


class ScannerInstallRun(NamedTuple):
    result: subprocess.CompletedProcess[str]
    bin_dir: Path
    github_path: Path
    curl_urls: list[str]
    uv_calls: list[dict[str, Any]]


def _run_scanner_installer(
    tmp_path: Path,
    *,
    runner_os: str,
    runner_arch: str,
    fixtures: dict[str, Path],
    sha_overrides: dict[str, str] | None = None,
) -> ScannerInstallRun:
    script = step_script("lane", "Install security scanners")
    for pinned, replacement in (sha_overrides or {}).items():
        assert pinned in script
        script = script.replace(pinned, replacement, 1)

    runner_temp = tmp_path / "runner temp with spaces"
    runner_temp.mkdir()
    bin_dir = runner_temp / "forge-scanners"
    tool_dir = runner_temp / "forge-scanner-tools"
    github_path = tmp_path / "github_path"
    github_path.write_text("", encoding="utf-8")

    isolated_bin = tmp_path / "isolated-bin"
    isolated_bin.mkdir()
    for tool in ("bash", "mkdir", "sha256sum", "tar", "gzip", "install"):
        resolved = shutil.which(tool)
        assert resolved is not None, f"missing host tool {tool}"
        (isolated_bin / tool).symlink_to(resolved)
    python312 = Path(sys.executable).resolve() if sys.version_info[:2] == (3, 12) else shutil.which("python3.12")
    if python312 is not None:
        (isolated_bin / "python3.12").symlink_to(python312)
    assert shutil.which("unzip", path=str(isolated_bin)) is None

    curl_log = tmp_path / "curl-log.json"
    curl_log.write_text("[]", encoding="utf-8")
    fixture_map = {url: str(path) for url, path in fixtures.items()}
    _write_python_wrapper(
        isolated_bin / "curl",
        f"""
import json, shutil, sys
from pathlib import Path

fixtures = {fixture_map!r}
log_path = Path({str(curl_log)!r})
args = sys.argv[1:]
dest = None
urls = []
i = 0
while i < len(args):
    arg = args[i]
    if arg == "-o" or (arg.startswith("-") and not arg.startswith("--") and arg.endswith("o")):
        if i + 1 >= len(args):
            sys.stderr.write(f"missing -o target: {{args!r}}\\n")
            sys.exit(22)
        dest = args[i + 1]
        i += 2
    elif arg.startswith("-"):
        i += 1
    else:
        urls.append(arg)
        i += 1
if dest is None or len(urls) != 1 or urls[0] not in fixtures:
    sys.stderr.write(f"unexpected curl invocation: {{args!r}}\\n")
    sys.exit(22)
url = urls[0]
entries = json.loads(log_path.read_text(encoding="utf-8"))
entries.append(url)
log_path.write_text(json.dumps(entries), encoding="utf-8")
shutil.copyfile(fixtures[url], dest)
""",
    )

    real_uv = shutil.which("uv")
    assert real_uv is not None
    uv_log = tmp_path / "uv-tool-log.json"
    uv_log.write_text("[]", encoding="utf-8")
    _write_python_wrapper(
        isolated_bin / "uv",
        f"""
import json, os, sys
from pathlib import Path

log_path = Path({str(uv_log)!r})
if sys.argv[1:3] == ["tool", "install"]:
    entries = json.loads(log_path.read_text(encoding="utf-8"))
    entries.append({{
        "argv": sys.argv[1:],
        "UV_TOOL_BIN_DIR": os.environ.get("UV_TOOL_BIN_DIR"),
        "UV_TOOL_DIR": os.environ.get("UV_TOOL_DIR"),
    }})
    log_path.write_text(json.dumps(entries), encoding="utf-8")
    sys.exit(0)
os.execv({real_uv!r}, [{real_uv!r}, *sys.argv[1:]])
""",
    )

    env: dict[str, str] = {
        "PATH": str(isolated_bin),
        "RUNNER_OS": runner_os,
        "RUNNER_ARCH": runner_arch,
        "UV_TOOL_BIN_DIR": str(bin_dir),
        "UV_TOOL_DIR": str(tool_dir),
        "GITHUB_PATH": str(github_path),
    }
    for key in (
        "HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "UV_CACHE_DIR",
        "UV_PYTHON_INSTALL_DIR",
        "UV_OFFLINE",
        "UV_PYTHON_DOWNLOADS",
        "UV_PYTHON_PREFERENCE",
    ):
        if key in os.environ:
            env[key] = os.environ[key]

    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        cwd=runner_temp,
        env=env,
        capture_output=True,
        text=True,
    )
    curl_urls: list[str] = json.loads(curl_log.read_text(encoding="utf-8"))
    uv_calls: list[dict[str, Any]] = json.loads(uv_log.read_text(encoding="utf-8"))
    return ScannerInstallRun(result, bin_dir, github_path, curl_urls, uv_calls)


def test_windows_scanner_install_extracts_only_gitleaks_without_unzip(tmp_path: Path) -> None:
    fixtures_dir = tmp_path / "fixtures"
    fixtures_dir.mkdir()
    gitleaks_zip = fixtures_dir / "gitleaks_8.30.1_windows_x64.zip"
    with zipfile.ZipFile(gitleaks_zip, "w") as zf:
        zf.writestr("gitleaks.exe", b"MZ-synthetic-gitleaks")
        zf.writestr("README.md", b"do not install")
        zf.writestr("LICENSE", b"do not install")
    osv_exe = fixtures_dir / "osv-scanner_windows_amd64.exe"
    osv_exe.write_bytes(b"MZ-synthetic-osv")

    gitleaks_url = "https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_windows_x64.zip"
    osv_url = "https://github.com/google/osv-scanner/releases/download/v2.7.1/osv-scanner_windows_amd64.exe"
    run = _run_scanner_installer(
        tmp_path,
        runner_os="Windows",
        runner_arch="X64",
        fixtures={gitleaks_url: gitleaks_zip, osv_url: osv_exe},
        sha_overrides={
            "d29144deff3a68aa93ced33dddf84b7fdc26070add4aa0f4513094c8332afc4e": hashlib.sha256(
                gitleaks_zip.read_bytes()
            ).hexdigest(),
            "7121dcf420aefbbf89a7f0050c4d3094e079ff93afd334dfc96f16b02ec85800": hashlib.sha256(
                osv_exe.read_bytes()
            ).hexdigest(),
        },
    )

    assert run.result.returncode == 0, run.result.stderr
    assert sorted(p.name for p in run.bin_dir.iterdir()) == ["gitleaks.exe", "osv-scanner.exe"]
    assert (run.bin_dir / "gitleaks.exe").read_bytes() == b"MZ-synthetic-gitleaks"
    assert (run.bin_dir / "osv-scanner.exe").read_bytes() == b"MZ-synthetic-osv"
    assert stat.S_IMODE((run.bin_dir / "gitleaks.exe").stat().st_mode) & 0o111
    assert stat.S_IMODE((run.bin_dir / "osv-scanner.exe").stat().st_mode) & 0o111
    assert run.curl_urls == [gitleaks_url, osv_url]
    assert len(run.uv_calls) == 1
    assert "--no-build" in run.uv_calls[0]["argv"]
    assert "semgrep==1.186.0" in run.uv_calls[0]["argv"]
    assert run.uv_calls[0]["UV_TOOL_BIN_DIR"] == str(run.bin_dir)
    assert run.github_path.read_text(encoding="utf-8").splitlines() == [str(run.bin_dir)]


def test_windows_scanner_install_rejects_a_bad_checksum_before_installing(tmp_path: Path) -> None:
    fixtures_dir = tmp_path / "fixtures"
    fixtures_dir.mkdir()
    bad_zip = fixtures_dir / "gitleaks_8.30.1_windows_x64.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("gitleaks.exe", b"tampered-binary")

    gitleaks_url = "https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_windows_x64.zip"
    run = _run_scanner_installer(
        tmp_path,
        runner_os="Windows",
        runner_arch="X64",
        fixtures={gitleaks_url: bad_zip},
    )

    assert run.result.returncode != 0
    assert "gitleaks_8.30.1_windows_x64.zip: FAILED" in run.result.stdout
    assert run.curl_urls == [gitleaks_url]
    assert list(run.bin_dir.iterdir()) == []
    assert not (run.bin_dir.parent / "gitleaks.exe").exists()
    assert run.uv_calls == []
    assert run.github_path.read_text(encoding="utf-8") == ""


def test_unix_scanner_install_extracts_only_gitleaks(tmp_path: Path) -> None:
    fixtures_dir = tmp_path / "fixtures"
    fixtures_dir.mkdir()
    gitleaks_tar = fixtures_dir / "gitleaks_8.30.1_linux_x64.tar.gz"
    with tarfile.open(gitleaks_tar, "w:gz") as tf:
        for name, payload, mode in (
            ("gitleaks", b"#!/bin/sh\necho gitleaks\n", 0o755),
            ("README.md", b"do not install", 0o644),
            ("LICENSE", b"do not install", 0o644),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(payload)
            info.mode = mode
            tf.addfile(info, io.BytesIO(payload))
    osv_bin = fixtures_dir / "osv-scanner_linux_amd64"
    osv_bin.write_bytes(b"#!/bin/sh\necho osv\n")

    gitleaks_url = "https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_x64.tar.gz"
    osv_url = "https://github.com/google/osv-scanner/releases/download/v2.7.1/osv-scanner_linux_amd64"
    run = _run_scanner_installer(
        tmp_path,
        runner_os="Linux",
        runner_arch="X64",
        fixtures={gitleaks_url: gitleaks_tar, osv_url: osv_bin},
        sha_overrides={
            "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb": hashlib.sha256(
                gitleaks_tar.read_bytes()
            ).hexdigest(),
            "fb7dab19a8bd9bbe5c3189f09d4b7ee1820c9553a23bac202648a56efd2f6ee8": hashlib.sha256(
                osv_bin.read_bytes()
            ).hexdigest(),
        },
    )

    assert run.result.returncode == 0, run.result.stderr
    assert sorted(p.name for p in run.bin_dir.iterdir()) == ["gitleaks", "osv-scanner"]
    assert (run.bin_dir / "gitleaks").read_bytes() == b"#!/bin/sh\necho gitleaks\n"
    assert (run.bin_dir / "osv-scanner").read_bytes() == b"#!/bin/sh\necho osv\n"
    assert stat.S_IMODE((run.bin_dir / "gitleaks").stat().st_mode) & 0o111
    assert stat.S_IMODE((run.bin_dir / "osv-scanner").stat().st_mode) & 0o111
    assert run.curl_urls == [gitleaks_url, osv_url]
    assert len(run.uv_calls) == 1
    assert run.github_path.read_text(encoding="utf-8").splitlines() == [str(run.bin_dir)]


def test_screenshots_workflow_pins_actions_and_never_runs_on_pull_requests() -> None:
    workflow = load_workflow("screenshots.yml")
    assert set(workflow["on"]) == {"workflow_call"}
    assert workflow["permissions"] == {"contents": "read"}
    for step in (step for job in workflow["jobs"].values() for step in job["steps"]):
        action = step.get("uses")
        if action:
            revision = action.partition("@")[2]
            assert len(revision) == 40 and all(c in "0123456789abcdef" for c in revision), action
        if action and action.startswith("actions/checkout@"):
            assert step["with"]["persist-credentials"] == "false"
        # Inputs reach scripts only through the environment, never by template expansion.
        assert "inputs." not in step.get("run", "")
    # Enforced, not only documented: a caller on pull_request would run PR code on the runner.
    capture = workflow["jobs"]["capture"]
    assert capture["if"] == "github.event_name == 'push' || github.event_name == 'workflow_dispatch'"
    shoot = next(s for s in capture["steps"] if s.get("name") == "Capture the screenshots")
    assert "uv run --locked" in shoot["run"]


def test_screenshots_write_token_never_shares_a_job_with_project_code() -> None:
    jobs = load_workflow("screenshots.yml")["jobs"]
    assert {name: job["permissions"] for name, job in jobs.items()} == {
        "capture": {"contents": "read"},
        "commit": {"contents": "write"},
    }
    assert "github.token" not in json.dumps(jobs["capture"])
    (upload,) = [s for s in jobs["capture"]["steps"] if s.get("with", {}).get("name") == "changed-screenshots"]
    assert upload["with"]["include-hidden-files"] == "true"
    commit = jobs["commit"]
    assert commit["runs-on"] == "ubuntu-24.04"
    assert commit["needs"] == "capture"
    assert "default_branch" in commit["if"]
    assert "forge screenshots run" not in json.dumps(commit)
    names = [step.get("name") for step in commit["steps"]]
    accept, push = names.index("Accept only the scenario's images"), len(names) - 1
    assert accept < push
    assert "forge.screenshots.publish" in commit["steps"][accept]["run"]
    # Only the accepted images are staged, and the token never reaches a command line.
    script = commit["steps"][push]["run"]
    assert "git --literal-pathspecs add --pathspec-from-file=" in script
    assert "git add --all" not in script
    assert "-c http" not in script
