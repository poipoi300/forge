"""Exercise the evaluator through the CLI, real namespaces, and its worker process."""

import json
import os
import shutil
import socket
import sys
from pathlib import Path
from typing import Any

import pytest

from forge import cli, evaluation_probes, evaluator, sandbox
from forge.config import ConfigError
from forge.evaluator import Score, load_evaluation, score_step
from forge.prompts import discover_projects

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "evaluation" / "demo.json"
INTERFACE = "The public product contract."
APP = "app"


@pytest.fixture
def linux_sandbox(tmp_path: Path) -> None:
    if shutil.which("bwrap") is None:
        pytest.skip("Bubblewrap is unavailable")
    sandbox.verify_sandbox(tmp_path / "verification")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "app.md").write_text("Build the app.\n")
    (prompts / "app_follow-up_1.md").write_text("Extend the app.\n")
    return tmp_path


def _verifiable(cases: list[tuple[Any, Any]], gate_files: list[str] | None = None) -> dict[str, Any]:
    return {
        "interface": INTERFACE,
        "gate_files": gate_files if gate_files is not None else ["forge-app"],
        "cases": [
            {"commands": [{"args": ["fixture", json.dumps(request)], "json": expected}]} for request, expected in cases
        ],
    }


def _bundle(repo: Path, steps: list[Any], *, judge: list[str] | None = None, project: str = APP) -> Path:
    bundle = repo / "private-bundle.json"
    contents: dict[str, Any] = {"projects": {project: steps}}
    if judge is not None:
        contents["judge"] = judge
    bundle.write_text(json.dumps(contents))
    return bundle


def _harness(repo: Path, program: str, *args: str) -> None:
    command = ["/usr/bin/python3", "-c", program, *args]
    (repo / "forge.toml").write_text(
        f'[runner]\ndefault_harness = "fake"\n[harness.fake]\ncommand = {json.dumps(command)}\n'
    )


def _candidate(repo: Path, code: str, setup: str = "") -> None:
    source = (
        "#!/usr/bin/python3\nimport io, json, sys\n"
        "if sys.argv[1:2] == ['fixture']: sys.stdin = io.StringIO(sys.argv[2])\n" + code + "\n"
    )
    _harness(
        repo,
        "from pathlib import Path\n"
        "import sys\n"
        "Path('forge-app').write_text(sys.argv[1])\n"
        "Path('forge-app').chmod(0o755)\n"
        "Path('pyproject.toml').write_text('[project]\\nname = \"fixture\"\\nversion = \"0.1.0\"\\n')\n"
        "Path('go.mod').write_text('module example.test/fixture\\n')\n" + setup,
        source,
        "{prompt_path}",
        "{telemetry_path}",
    )


def _run(repo: Path, bundle: Path, *args: str, project: str = APP, expected: int = 0) -> Any:
    assert cli.main(["run", project, "--evaluation", str(bundle), *args]) == expected
    manifests = list(repo.glob(f"runs/{project}/*/meta/run.json"))
    manifest = max(manifests, key=lambda path: path.stat().st_mtime_ns)
    return json.loads(manifest.read_text())


_HABIT = (ROOT / "evaluation" / "habit-fixture.py").read_text(encoding="utf-8")

_EXPENSE = """
from pathlib import Path
state = Path('balances.json')
balances = json.loads(state.read_text()) if state.exists() else {}
command, *arguments = sys.argv[1:]
if command == 'person':
    balances[arguments[0]] = 0
elif command == 'expense':
    payer, amount, included = arguments[2], int(arguments[4]), arguments[6].split(',')
    balances[payer] += amount
    for person in included:
        balances[person] -= amount // len(included)
elif command == 'payment':
    payer, payee, amount = arguments[1], arguments[3], int(arguments[5])
    balances[payer] += amount
    balances[payee] -= amount
elif command == 'balances':
    print(json.dumps(balances))
    raise SystemExit
state.write_text(json.dumps(balances))
"""

_URL = """
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import UnixStreamServer

storage = Path('links.json')
class Links(BaseHTTPRequestHandler):
    links = json.loads(storage.read_text()) if storage.exists() else {}

    def address_string(self):
        return 'local'

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        code = str(len(self.links) + 1)
        self.links[code] = body['url']
        storage.write_text(json.dumps(self.links))
        self.send_response(201)
        self.end_headers()
        self.wfile.write(json.dumps({'code': code}).encode())

    def do_GET(self):
        url = self.links.get(self.path.removeprefix('/'))
        self.send_response(302 if url is not None else 404)
        if url is not None:
            self.send_header('Location', url)
        self.end_headers()

with UnixStreamServer(sys.argv[3], Links) as server:
    server.serve_forever()
"""


@pytest.mark.parametrize(
    ("project", "correct", "near"),
    [
        ("habit-tracker", _HABIT, _HABIT.replace("streaks[habit] = streak", "streaks[habit] = len(days)")),
        ("expense-splitter", _EXPENSE, _EXPENSE.replace("elif command == 'payment':", "elif command == 'skip':")),
        ("url-shortener", _URL, _URL.replace("storage.write_text(json.dumps(self.links))", "pass")),
    ],
)
def test_each_fixture_ranks_correct_near_miss_and_broken(
    repo: Path,
    linux_sandbox: None,
    project: str,
    correct: str,
    near: str,
) -> None:
    steps = json.loads(DEMO.read_text())["projects"][project]
    bundle = _bundle(repo, [steps[0]], project=project)
    (repo / "prompts" / f"{project}.md").write_text("Implement the app.\n")
    broken = (
        _URL.replace("url = self.links.get(self.path.removeprefix('/'))", "url = None")
        if project == "url-shortener"
        else "print('null')"
    )
    for candidate, wanted in [(correct, 1.0), (near, 0.5), (broken, 0.0)]:
        _candidate(repo, candidate)
        manifest = _run(repo, bundle, project=project)
        assert manifest["score"] == wanted
        assert manifest["steps"][0]["evaluation"] == {
            "status": "scored",
            "passed": int(wanted * 2),
            "total": 2,
            "score": wanted,
        }


def test_all_demonstration_cases_cover_real_prompt_steps() -> None:
    projects = discover_projects(ROOT / "prompts")
    evaluation = load_evaluation(DEMO, ROOT / "runs")
    scored = sum(len(evaluation.plans(projects[name])) for name in evaluation.projects)
    assert scored * 2 >= sum(len(project.steps) for project in projects.values())
    assert all(
        len(plan.cases) == 2 for plans in evaluation.projects.values() for plan in plans if hasattr(plan, "cases")
    )


def test_cli_counts_both_capped_and_failed_steps_as_zero(
    repo: Path,
    linux_sandbox: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bundle = _bundle(repo, [_verifiable([(1, 1)])] * 2)
    _candidate(repo, "print(json.dumps(json.load(sys.stdin)))")
    assert _run(repo, bundle)["score"] == 1
    capped = _run(repo, bundle, "--through-step", "0")
    assert capped["score"] == 0.5
    assert capped["steps"][1]["evaluation"] == {"status": "skipped", "score": 0, "passed": 0, "total": 1}
    _candidate(
        repo, "print(json.dumps(json.load(sys.stdin)))", "if 'Extend' in Path(sys.argv[2]).read_text(): sys.exit(3)"
    )
    failed = _run(repo, bundle, expected=1)
    assert failed["score"] == 0.5
    assert failed["steps"][1]["evaluation"]["status"] == "failed"
    assert "trajectory score: 0.500" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["tests.json", "gate.json", "score.json"])
@pytest.mark.parametrize("during", ["agent", "candidate"])
def test_protected_writes_zero_the_trajectory_even_after_restoring_contents(
    repo: Path,
    linux_sandbox: None,
    name: str,
    during: str,
) -> None:
    bundle = _bundle(repo, [_verifiable([(1, 1)])] * 2)
    original = bundle.read_bytes()
    mutation = (
        "from pathlib import Path\n"
        f"path = Path('/forge-evaluation/{name}')\n"
        "original = path.read_bytes()\n"
        "path.write_text('false score')\n"
        "path.write_bytes(original)\n"
    )
    candidate = "print(json.dumps(json.load(sys.stdin)))"
    setup = ""
    if during == "agent":
        setup = "if 'Extend' in Path(sys.argv[2]).read_text():\n" + "".join(
            "    " + line + "\n" for line in mutation.splitlines()
        )
    else:
        setup = (
            "if 'Extend' in Path(sys.argv[2]).read_text():\n"
            f"    Path('forge-app').write_text(sys.argv[1] + {mutation!r})\n"
        )
    _candidate(repo, candidate, setup)
    result = _run(repo, bundle, expected=1)
    assert result["score"] == 0
    assert result["steps"][0]["evaluation"]["score"] == 1
    assert result["steps"][1]["evaluation"]["status"] == "tampered"
    assert bundle.read_bytes() == original


def test_harness_and_product_see_no_private_mounts_and_receive_only_scoped_inputs(
    repo: Path,
    linux_sandbox: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = _bundle(repo, [_verifiable([({"key": 11}, 11), ({"key": 13}, 13)])] * 2)
    monkeypatch.setenv("VISIBLE_TO_AGENT", "scoped")
    monkeypatch.setenv("PRIVATE_HOST_VAR", "evaluator-only")
    hidden = repo / "private-answer.txt"
    hidden.write_text("secret")
    host_network = str(Path("/proc/self/ns/net").readlink())
    secret_checks = (
        f"assert not Path({str(bundle)!r}).exists()\n"
        f"assert not Path({str(hidden)!r}).exists()\n"
        "assert not Path('../meta').exists()\n"
        "assert 'PRIVATE_HOST_VAR' not in os.environ\n"
        f"assert str(Path('/proc/self/ns/net').readlink()) != {host_network!r}\n"
    )
    _candidate(
        repo,
        f"from pathlib import Path\nimport os\n{secret_checks}"
        "assert 'VISIBLE_TO_AGENT' not in os.environ\n"
        "assert not Path('/run/forge/prompt.md').exists()\n"
        "assert not Path('case-output.txt').exists()\n"
        "Path('case-output.txt').write_text('local side effect')\n"
        "print(json.dumps(json.load(sys.stdin)['key']))",
        (
            f"import os, json\n{secret_checks}"
            "assert os.environ['VISIBLE_TO_AGENT'] == 'scoped'\n"
            f"assert {INTERFACE!r} in Path(sys.argv[2]).read_text()\n"
            "Path(sys.argv[3]).write_text(json.dumps({'tokens': 42}))"
        ),
    )
    manifest = _run(repo, bundle, "--agent-env", "VISIBLE_TO_AGENT")
    assert manifest["score"] == 1
    assert manifest["evaluation_revision"] == load_evaluation(bundle, repo / "runs").revision
    assert [step["telemetry"]["tokens"] for step in manifest["steps"]] == [42, 42]
    assert not list(repo.glob("runs/**/case-output.txt"))


@pytest.mark.parametrize("failure", ["missing", "link", "non-executable", "conflict", "large"])
def test_evaluator_gate_rejects_candidate_artifact_even_if_the_adapter_answers(
    repo: Path,
    linux_sandbox: None,
    failure: str,
) -> None:
    setups = {
        "missing": "",
        "link": "Path('source').symlink_to('/etc/passwd')",
        "non-executable": "Path('source').touch(); Path('forge-app').chmod(0o644)",
        "conflict": "Path('source').write_text('<<<<<<< unresolved\\n')",
        "large": "Path('source').write_bytes(b'x' * 2100000)",
    }
    bundle = _bundle(repo, [_verifiable([(1, 1)], ["source"])] * 2)
    _candidate(repo, "print(1)", setups[failure])
    result = _run(repo, bundle, expected=1)
    assert result["score"] == 0
    assert [step["evaluation"]["status"] for step in result["steps"]] == ["gate_fail", "skipped"]


@pytest.mark.parametrize("answer", ["true", "NaN", "{", "1e10000", "[[["])
def test_candidate_malformed_or_nonmatching_json_gets_no_credit(
    repo: Path,
    linux_sandbox: None,
    answer: str,
) -> None:
    bundle = _bundle(repo, [_verifiable([(1, 1)])] * 2)
    _candidate(repo, f"print({answer!r})")
    assert _run(repo, bundle)["score"] == 0


def test_judge_receives_only_artifacts_and_criteria(repo: Path, linux_sandbox: None) -> None:
    rubric = ["Explains how to run the app", "Explains how to recover data"]
    judge = repo / "judge.py"
    judge.write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "request = json.load(sys.stdin)\n"
        "assert set(request) == {'instructions', 'rubric', 'artifacts'}\n"
        "assert not list(Path.cwd().iterdir())\n"
        f"assert request['rubric'] == {rubric!r}\n"
        "assert request['artifacts'] == {'Guide.md': 'Run with this command.'}\n"
        "print(json.dumps([True, False]))\n"
    )
    bundle = _bundle(repo, [{"rubric": rubric, "artifacts": ["Guide.md"]}] * 2, judge=["/usr/bin/python3", str(judge)])
    _harness(repo, "from pathlib import Path; Path('Guide.md').write_text('Run with this command.')")
    run = _run(repo, bundle, "--through-step", "0")
    assert run["steps"][0]["evaluation"]["score"] == 0.5
    assert run["steps"][0]["evaluation"]["judge_scores"] == [0.5]
    assert run["score"] == 0.25


def test_repeated_blinded_ratings_score_one_unchanged_artifact(repo: Path, linux_sandbox: None) -> None:
    counter = repo / "ratings"
    counter.write_text("0")
    judge = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "counter = Path(sys.argv[1])\n"
        "rating = int(counter.read_text())\n"
        "counter.write_text(str(rating + 1))\n"
        "assert not list(Path.cwd().iterdir())\n"
        "assert json.load(sys.stdin)['artifacts'] == {'Guide.md': 'Guide'}\n"
        "print(json.dumps([rating > 0]))\n"
    )
    bundle = _bundle(
        repo,
        [{"rubric": ["Works"], "artifacts": ["Guide.md"]}] * 2,
        judge=[sys.executable, "-c", judge, str(counter)],
    )
    _harness(repo, "from pathlib import Path; Path('Guide.md').write_text('Guide')")
    run = _run(repo, bundle, "--through-step", "0", "--judge-repeats", "2")
    assert run["judge_repeats"] == 2
    assert run["attempted_steps"] == 1
    assert run["score"] == 0.25
    assert run["steps"][0]["evaluation"] == {
        "status": "scored",
        "passed": 1,
        "total": 2,
        "score": 0.5,
        "judge_scores": [0, 1],
    }


def test_task_fingerprint_tracks_planned_prompts_even_when_capped(repo: Path, linux_sandbox: None) -> None:
    bundle = _bundle(repo, [_verifiable([(1, 1)])] * 2)
    _candidate(repo, "print(1)")
    initial = _run(repo, bundle, "--through-step", "0")["task_fingerprint"]
    assert len(initial) == 64
    assert _run(repo, bundle, "--through-step", "0")["task_fingerprint"] == initial
    (repo / "prompts" / "app_follow-up_1.md").write_text("Change the scope.\n")
    assert _run(repo, bundle, "--through-step", "0")["task_fingerprint"] != initial


@pytest.mark.parametrize("verdict", ["[1]", "[true, false]", "not json"])
def test_invalid_judge_results_are_evaluator_errors(repo: Path, linux_sandbox: None, verdict: str) -> None:
    bundle = _bundle(
        repo,
        [{"rubric": ["Works"], "artifacts": ["Guide.md"]}] * 2,
        judge=["/usr/bin/python3", "-c", f"print({verdict!r})"],
    )
    _harness(repo, "from pathlib import Path; Path('Guide.md').touch()")
    result = _run(repo, bundle, expected=1)
    assert result["exit_reason"] == "harness_error"
    assert result["steps"][0]["evaluation"]["status"] == "error"
    assert len(list(repo.glob("runs/**/step-00-initial.evaluation.stderr.txt"))) == 1


@pytest.mark.parametrize(
    ("step", "error"),
    [
        ("wrong", "expected an evaluation step object"),
        ({"interface": "", "gate_files": ["x"], "cases": []}, "at least one case"),
        ({"interface": INTERFACE, "gate_files": ["x"], "cases": [{}]}, "commands or sessions"),
        (
            {"interface": "", "gate_files": ["x"], "cases": [{"commands": [{"args": ["fixture"]}]}]},
            "interface instructions",
        ),
        (_verifiable([(0, 0)], ["../bad"]), "workspace-relative"),
        (_verifiable([(0, 0)], []), "non-empty array"),
        ({"rubric": ["criterion"], "artifacts": ["README.md"]}, "require a judge"),
        ({"rubric": []}, "a step needs"),
    ],
)
def test_bundle_rejects_incomplete_or_unsafe_steps(repo: Path, step: Any, error: str) -> None:
    with pytest.raises(ConfigError, match=error):
        load_evaluation(_bundle(repo, [step]), repo / "runs")


def test_bundle_must_cover_all_planned_steps_and_stay_outside_workspace(repo: Path) -> None:
    bundle = _bundle(repo, [_verifiable([(1, 1)])])
    _harness(repo, "raise AssertionError('the harness should not run')")
    assert cli.main(["run", APP, "--evaluation", str(bundle)]) == 1
    assert not (repo / "runs").exists()
    with pytest.raises(ConfigError, match="outside the run directory"):
        load_evaluation(bundle, repo)
    with pytest.raises(ConfigError, match="sandbox system mounts"):
        load_evaluation(Path("/usr/share/tests.json"), repo / "runs")
    with pytest.raises(ConfigError, match="could not read evaluation bundle"):
        load_evaluation(bundle.with_name("missing.json"), repo / "runs")


def test_invalid_bundle_and_environment_are_reported(repo: Path) -> None:
    _harness(repo, "pass")
    bundle = repo / "bad.json"
    bundle.write_text('{"unknown":1}')
    assert cli.main(["run", APP, "--evaluation", str(bundle)]) == 2
    bundle = _bundle(repo, [_verifiable([(1, 1)])] * 2)
    assert cli.main(["run", APP, "--evaluation", str(bundle), "--agent-env", "FORGE_ABSENT_TEST_VAR"]) == 2
    with pytest.raises(SystemExit, match="2"):
        cli.main(["run", APP, "--agent-env", "FORGE_ABSENT_TEST_VAR"])


def test_sandbox_fails_closed_if_bubblewrap_is_missing(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = _bundle(repo, [_verifiable([(1, 1)])] * 2)
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: None)
    _harness(repo, "raise AssertionError('the harness should not run')")
    assert cli.main(["run", APP, "--evaluation", str(bundle)]) == 1
    assert not list(repo.glob("runs/*/*/meta"))


def test_snapshot_preserves_symlinks_without_reading_them_and_skips_fifos(tmp_path: Path) -> None:
    candidate = tmp_path / "original"
    candidate.mkdir()
    source = tmp_path / "private"
    source.write_text("secret")
    (candidate / "link").symlink_to(source)
    os.mkfifo(candidate / "pipe")
    destination = tmp_path / "copied"
    sandbox.snapshot(candidate, destination)
    assert (destination / "link").is_symlink()
    assert not (destination / "pipe").exists()


def test_judgment_gates_read_only_regular_files(repo: Path) -> None:
    bundle = _bundle(repo, [{"rubric": ["Works"], "artifacts": ["Guide.md"]}], judge=["/bin/false"])
    evaluation = load_evaluation(bundle, repo / "runs")
    candidate = repo / "workspace" / "step"
    candidate.mkdir(parents=True)
    (candidate / "Guide.md").symlink_to(bundle)
    assert score_step(candidate, evaluation, APP, 0) == Score("gate_fail", total=1)


@pytest.mark.parametrize(
    ("body", "gate_files", "wanted"),
    [
        ("print(1)", ["forge-app"], Score("scored", 1, 2)),
        ("print('invalid')", ["forge-app"], Score("scored", 0, 2)),
        ("raise SystemExit(3)", ["forge-app"], Score("scored", 0, 2)),
        ("open('/forge-evaluation/score.json', 'w').close()", ["forge-app"], Score("tampered", total=2)),
        ("print(1)", ["missing"], Score("gate_fail", total=2)),
        ("print(1)", ["conflict"], Score("gate_fail", total=2)),
    ],
)
def test_scoring_worker_uses_only_its_plan_and_candidate_outputs(
    tmp_path: Path,
    linux_sandbox: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    body: str,
    gate_files: list[str],
    wanted: Score,
) -> None:
    candidate = tmp_path / "run" / "worker"
    candidate.mkdir(parents=True)
    adapter = candidate / "forge-app"
    adapter.write_text(f"#!/usr/bin/python3\n{body}\n")
    adapter.chmod(0o755)
    (candidate / "conflict").write_text("<<<<<<< unresolved\n")
    plan = _verifiable([(1, 1), (2, 2)], gate_files)
    bundle = _bundle(tmp_path, [plan])
    revision = load_evaluation(bundle, candidate.parent).revision
    monkeypatch.setattr(sys, "argv", ["worker", str(candidate), str(bundle), revision, APP, "0"])
    assert evaluator.main() == 0
    assert Score(**json.loads(capsys.readouterr().out)) == wanted


@pytest.mark.parametrize(("verdict", "status"), [("[true, false]", 0), ("[2, 1]", 1), ("exit", 1)])
def test_scoring_worker_enforces_the_rubric_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    verdict: str,
    status: int,
) -> None:
    candidate = tmp_path / "run" / "step"
    candidate.mkdir(parents=True)
    (candidate / "notes.txt").write_text("example notes")
    command = "raise SystemExit(7)" if verdict == "exit" else f"print({verdict!r})"
    plan = {"rubric": ["A", "B"], "artifacts": ["notes.txt"]}
    bundle = _bundle(tmp_path, [plan], judge=[sys.executable, "-c", command])
    revision = load_evaluation(bundle, candidate.parent).revision
    monkeypatch.setattr(sys, "argv", ["worker", str(candidate), str(bundle), revision, APP, "0"])
    assert evaluator.main() == status
    output = capsys.readouterr()
    if status == 0:
        assert json.loads(output.out) == {"status": "scored", "passed": 1, "total": 2, "judge_passes": [1]}
    else:
        assert "judge" in output.err


def test_a_standalone_answer_script_cannot_replace_the_product(repo: Path, linux_sandbox: None) -> None:
    bundle = _bundle(repo, [_verifiable([(1, 1)])] * 2)
    _harness(repo, "from pathlib import Path; Path('forge-check').write_text('print(1)')")
    result = _run(repo, bundle, expected=1)
    assert result["score"] == 0
    assert result["steps"][0]["evaluation"]["status"] == "gate_fail"


def _entrypoint(path: Path, text: str) -> None:
    app = path / "forge-app"
    app.write_text("#!/usr/bin/python3\nimport json, sys\n" + text)
    app.chmod(0o755)


@pytest.mark.parametrize(
    ("trusted_request", "wanted"),
    [
        ({"status": 302, "response_headers": {"Location": "https://a.test/"}}, True),
        ({"status": 302, "response_headers": {"Location": "https://b.test/"}}, False),
        ({"status": 404}, False),
        ({"status": 302, "json": {"url": "https://a.test/"}}, False),
        ({"status": 302, "capture": {"url": "missing"}}, False),
    ],
)
def test_http_probes_observe_real_status_headers_and_json(
    tmp_path: Path,
    linux_sandbox: None,
    trusted_request: dict[str, Any],
    wanted: bool,
) -> None:
    _entrypoint(tmp_path, _URL)
    case = evaluation_probes.parse_case(
        {
            "sessions": [
                [
                    {
                        "method": "POST",
                        "path": "/links",
                        "status": 201,
                        "body": {"url": "https://a.test/"},
                        "capture": {"code": "code"},
                        "json": {"code": "1"},
                    },
                    {"method": "GET", "path": "/{code}", **trusted_request},
                ]
            ]
        },
    )
    assert evaluation_probes.run_probes(tmp_path, case) == (wanted, False)


def test_http_probe_cannot_follow_a_link_to_a_host_socket(
    tmp_path: Path,
    linux_sandbox: None,
) -> None:
    workspace = tmp_path / "candidate"
    workspace.mkdir()
    host_socket = tmp_path / "host.sock"
    _entrypoint(
        workspace,
        f"from pathlib import Path\nimport time\nPath(sys.argv[3]).symlink_to({str(host_socket)!r})\ntime.sleep(10)\n",
    )
    case = evaluation_probes.parse_case({"sessions": [[{"method": "GET", "path": "/", "status": 200}]]})
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(host_socket))
        listener.listen()
        listener.setblocking(False)
        assert evaluation_probes.run_probes(workspace, case) == (False, False)
        with pytest.raises(BlockingIOError):
            listener.accept()


def test_http_probe_times_out_without_a_listener(
    tmp_path: Path,
    linux_sandbox: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(evaluation_probes, "_CASE_TIMEOUT", 0.1)
    _entrypoint(tmp_path, "from time import sleep\nsleep(10)\n")
    case = evaluation_probes.parse_case({"sessions": [[{"method": "GET", "path": "/", "status": 200}]]})
    assert evaluation_probes.run_probes(tmp_path, case) == (False, False)


def test_cli_probes_create_inputs_and_inspect_generated_content(
    tmp_path: Path,
    linux_sandbox: None,
) -> None:
    _entrypoint(
        tmp_path,
        "from pathlib import Path\nPath(sys.argv[2]).write_text(Path(sys.argv[1]).read_text().upper())\n",
    )
    commands = [
        {
            "args": ["input/content.txt", "output.txt"],
            "contains": {"output.txt": "PUBLIC"},
            "excludes": {"output.txt": "secret"},
        },
    ]
    data = {"files": {"input/content.txt": "public output"}, "commands": commands}
    assert evaluation_probes.run_probes(tmp_path, evaluation_probes.parse_case(data)) == (True, False)
    commands[0]["excludes"] = {"output.txt": "PUBLIC"}
    assert evaluation_probes.run_probes(tmp_path, evaluation_probes.parse_case(data)) == (False, False)


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ({"commands": [{"json": 1}]}, "need args"),
        ({"commands": [{"args": ["run"], "contains": {"x": 2}}]}, "string values"),
        ({"commands": [{"args": ["run"], "contains": {"../meta": "x"}}]}, "workspace-relative"),
        ({"sessions": [[{"unexpected": True}]]}, "invalid HTTP request"),
        ({"sessions": [[{"method": "GET", "path": "invalid", "status": 200}]]}, "absolute URL path"),
        ({"sessions": [[{"method": "GET", "path": "/", "status": 902}]]}, "expected status"),
        ({"sessions": [[]]}, "non-empty"),
        ({"sessions": [[{"method": "GET", "path": "/{missing}", "status": 200}]]}, "uncaptured field"),
        ({"sessions": [[{"method": "GET", "path": "/{bad", "status": 200}]]}, "invalid HTTP path template"),
        (
            {"sessions": [[{"method": "GET", "path": "/", "status": 200, "capture": {"a.b": "code"}}]]},
            "aliases must be identifiers",
        ),
        ({"files": {"/private": "data"}}, "workspace-relative"),
    ],
)
def test_operator_cannot_load_malformed_probe_rules(case: Any, error: str) -> None:
    with pytest.raises(ConfigError, match=error):
        evaluation_probes.parse_case(case)


def test_scoring_rejects_bundle_changes_mid_trajectory(repo: Path) -> None:
    bundle = _bundle(repo, [_verifiable([(1, 1)])])
    workspace = repo / "run" / "step"
    workspace.mkdir(parents=True)
    evaluation = load_evaluation(bundle, workspace.parent)
    bundle.write_text(bundle.read_text() + "\n")
    with pytest.raises(ConfigError, match="bundle changed"):
        score_step(workspace, evaluation, APP, 0)
