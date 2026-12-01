"""Matched Council runs through the CLI and real evaluator sandbox."""

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from forge import cli, hillclimb, sandbox
from forge.runner import StepResult

_AGENT = r"""
import json, sys
from pathlib import Path
model, prompt, telemetry = sys.argv[1:]
assert model == 'fixed-model'
value = 'improved' if 'Improve the answer to improved.' in prompt else 'base'
Path('answer.txt').write_text(value)
Path('prompt.txt').write_text(prompt)
Path('forge-app').write_text("#!/usr/bin/python3\nprint('" + json.dumps(value) + "')\n")
Path('forge-app').chmod(0o755)
Path(telemetry).write_text('{"cost_usd": 1}')
"""
_COUNCIL = """#!/usr/bin/python3
import json, sys
from pathlib import Path
request = json.load(sys.stdin)
assert request['artifacts']['answer.txt'] == 'base'
Path('telemetry.json').write_text('{"cost_usd": 2}')
print(json.dumps({"feedback": "Improve the answer to improved."}))
"""
_JUDGE = """
import json, sys
from pathlib import Path
request = json.load(sys.stdin)
assert set(request) == {'instructions', 'rubric', 'artifacts'}
Path('telemetry.json').write_text('{"cost_usd": 3}')
print(json.dumps([request['artifacts']['answer.txt'] == 'improved']))
"""


@pytest.fixture
def pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if shutil.which("bwrap") is None:
        pytest.skip("Bubblewrap is unavailable")
    sandbox.verify_sandbox(tmp_path / "verification")
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts/app.md").write_text("Build the app.\n")
    _harness(tmp_path, _AGENT)
    council = tmp_path / "council"
    council.write_text(_COUNCIL)
    council.chmod(0o700)
    return tmp_path


def _harness(pair: Path, agent: str, seed: str = "") -> None:
    command = ["/usr/bin/python3", "-c", agent, "{model}", "{prompt}", "{telemetry_path}"]
    (pair / "forge.toml").write_text(
        '[runner]\ndefault_harness = "fixture"\nstep_timeout_s = 5\n'
        f"[harness.fixture]\ncommand = {json.dumps(command)}\n{seed}"
    )


def _evaluation(path: Path, plan: dict[str, Any], *, judge: bool = False) -> Path:
    bundle: dict[str, Any] = {"projects": {"app": [plan]}}
    if judge:
        bundle["judge"] = ["/usr/bin/python3", "-c", _JUDGE]
    path.write_text(json.dumps(bundle))
    return path


def _probe(command: str) -> dict[str, Any]:
    return {
        "cases": [{"commands": [{"args": [command], "json": "improved"}]}],
        "gate_files": ["answer.txt"],
        "interface": "Print a JSON answer.",
    }


def _capture_case(alias: str) -> dict[str, Any]:
    return {
        "sessions": [
            [
                {"method": "GET", "path": "/same", "status": 200, "capture": {alias: "id"}},
                {"method": "GET", "path": f"/items/{{{alias}}}", "status": 200},
            ]
        ]
    }


def _run(pair: Path, evaluation: Path, *args: str, candidates: int = 2, expected: int = 0) -> None:
    result: int = cli.main(
        [
            "hillclimb",
            "app",
            "--evaluation",
            str(evaluation),
            "--council",
            str(pair / "council"),
            "--model",
            "fixed-model",
            "--candidates",
            str(candidates),
            *args,
        ]
    )
    assert result == expected


def _report(pair: Path) -> Any:
    (path,) = pair.glob("runs/app/*/meta/hillclimb.json")
    return json.loads(path.read_text())


@pytest.mark.parametrize("judgment", [False, True])
def test_pair_exposes_only_permitted_feedback_and_counts_reviews(pair: Path, judgment: bool) -> None:
    final = pair / "final.json"
    if judgment:
        _evaluation(final, {"rubric": ["Answer is improved"], "artifacts": ["answer.txt"]}, judge=True)
        _run(pair, final)
    else:
        _evaluation(final, _probe("final"))
        feedback = _evaluation(pair / "feedback.json", _probe("feedback"))
        _run(pair, final, "--feedback-evaluation", str(feedback))

    report = _report(pair)
    assert report["status"] == "complete"
    assert report["selection_uses_final_scores"] is judgment
    assert all(report["held_equal"].values())
    off, on = (report["arms"][arm] for arm in ("off", "on"))
    assert (off["final_quality"], on["final_quality"]) == (0, 1)
    assert (off["total_cost_usd"], on["total_cost_usd"]) == ((8, 10) if judgment else (2, 4))
    assert off["candidates_receiving_council_feedback"] == 0
    assert on["candidates_receiving_council_feedback"] == 1
    assert len(report["final_scoring_order"]) == (4 if judgment else 2)
    prompts = []
    for arm in (off, on):
        first, second = arm["candidates"]
        assert first["parent"] is None
        assert second["parent"] == first["attempt"]["run_id"]
        assert first["attempt"]["run_id"] != second["attempt"]["run_id"]
        assert first["attempt"]["time_limit_s"] == second["attempt"]["time_limit_s"] == 5
        assert arm["selected_candidate"] == second["attempt"]["run_id"]
        prompts.append(
            tuple((Path(candidate["attempt"]["workspace"]) / "prompt.txt").read_text() for candidate in (first, second))
        )
    assert prompts[0][0] == prompts[1][0]
    assert ("Hidden test results" in prompts[0][1]) is (not judgment)
    assert "Council feedback" not in prompts[0][1]
    assert "Council feedback" in prompts[1][1]
    assert ("Hidden test results" in prompts[1][1]) is (not judgment)
    assert "Answer is improved" not in prompts[1][1]


@pytest.mark.parametrize(
    ("feedback_cases", "final_cases"),
    [
        ([{"commands": [{"args": ["same"], "json": 1}]}], [{"commands": [{"args": ["same"], "json": 2}]}]),
        ([{"commands": [{"args": ["same"]}]}], [{"commands": [{"args": ["same"]}, {"args": ["extra"]}]}]),
        (
            [{"sessions": [[{"method": "GET", "path": "/same", "status": 200, "capture": {"id": "id"}}]]}],
            [{"sessions": [[{"method": "GET", "path": "/same", "status": 202}]]}],
        ),
        ([_capture_case("feedback_alias")], [_capture_case("final_alias")]),
    ],
)
def test_overlapping_probe_inputs_are_rejected_even_when_expectations_differ(
    pair: Path, feedback_cases: list[Any], final_cases: list[Any]
) -> None:
    final = _evaluation(pair / "final.json", _probe("final") | {"cases": final_cases})
    feedback = _evaluation(pair / "feedback.json", _probe("feedback") | {"cases": feedback_cases})
    _run(pair, final, "--feedback-evaluation", str(feedback), expected=2)
    assert not list(pair.glob("runs/**/*.json"))


@pytest.mark.parametrize(
    ("final_plan", "feedback_plan", "error"),
    [
        (_probe("final"), None, "require --feedback-evaluation"),
        (_probe("final"), _probe("feedback") | {"interface": "Different interface."}, "share the same interface"),
        ({"rubric": ["Answer works"], "artifacts": ["answer.txt"]}, _probe("feedback"), "no feedback evaluation"),
    ],
)
def test_feedback_protocol_must_match_task_type(
    pair: Path,
    final_plan: dict[str, Any],
    feedback_plan: dict[str, Any] | None,
    error: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    final = _evaluation(pair / "final.json", final_plan, judge="rubric" in final_plan)
    args = (
        ()
        if feedback_plan is None
        else ("--feedback-evaluation", str(_evaluation(pair / "feedback.json", feedback_plan)))
    )
    _run(pair, final, *args, expected=2)
    assert error in capsys.readouterr().err
    assert not list(pair.glob("runs/**/*.json"))


def test_failed_council_and_judge_calls_still_count_toward_cost(pair: Path) -> None:
    (pair / "council").write_text(_COUNCIL.replace("Improve the answer to improved.", ""))
    final = _evaluation(pair / "final.json", {"rubric": ["Works"], "artifacts": ["answer.txt"]}, judge=True)
    final.write_text(final.read_text().replace("== 'improved']))", "== 'improved', True]))"))
    _run(pair, final, expected=1)
    report = _report(pair)
    assert report["status"] == "invalid"
    assert "on candidate 1: council failed" in report["errors"]
    assert sum("evaluation failed" in error for error in report["errors"]) == 4
    assert all(report["held_equal"].values())
    off, on = (report["arms"][arm] for arm in ("off", "on"))
    assert (off["total_cost_usd"], on["total_cost_usd"]) == (8, 10)
    assert all(candidate["final_score"]["status"] == "error" for candidate in off["candidates"] + on["candidates"])


def test_missing_council_cost_makes_the_on_arm_total_unknown(pair: Path) -> None:
    (pair / "council").write_text(_COUNCIL.replace("telemetry.json", "unreported.json"))
    final = _evaluation(pair / "final.json", {"rubric": ["Works"], "artifacts": ["answer.txt"]}, judge=True)
    _run(pair, final)
    on = _report(pair)["arms"]["on"]
    assert on["total_cost_usd"] is None
    assert on["cost_covered_calls"] == on["total_calls"] - 1


def test_no_treatment_preserves_the_measured_outcomes_of_both_arms(pair: Path) -> None:
    _harness(pair, _AGENT.replace("assert model == 'fixed-model'", "sys.exit(3)"))
    final = _evaluation(pair / "final.json", _probe("final"))
    feedback = _evaluation(pair / "feedback.json", _probe("feedback"))
    _run(pair, final, "--feedback-evaluation", str(feedback), expected=1)
    report = _report(pair)
    assert report["status"] == "no_treatment"
    assert all(report["held_equal"].values())
    assert all(arm["final_quality"] == 0 for arm in report["arms"].values())


@pytest.mark.parametrize(("crashed_arm", "status"), [("on", "no_treatment"), ("off", "complete")])
def test_an_early_crash_does_not_invalidate_a_matched_pair(
    pair: Path, monkeypatch: pytest.MonkeyPatch, crashed_arm: str, status: str
) -> None:
    run_step = hillclimb._run_step

    def with_crash(*args: Any, **kwargs: Any) -> StepResult:
        attempt = run_step(*args, **kwargs)
        if attempt.step_index == 0 and Path(attempt.workspace or "").parent.name == crashed_arm:
            return replace(attempt, exit_reason="crash")
        return attempt

    monkeypatch.setattr(hillclimb, "_run_step", with_crash)
    final = _evaluation(pair / "final.json", _probe("final"))
    feedback = _evaluation(pair / "feedback.json", _probe("feedback"))
    _run(pair, final, "--feedback-evaluation", str(feedback), expected=int(status != "complete"))
    report = _report(pair)
    assert report["status"] == status
    assert all(report["held_equal"].values())
    assert report["arms"][crashed_arm]["candidates"][0]["attempt"]["exit_reason"] == "crash"
    assert all(arm["final_quality"] is not None for arm in report["arms"].values())


def test_gate_failures_count_as_zero_in_a_complete_pair(pair: Path) -> None:
    _harness(pair, _AGENT + "\nif value == 'base': Path('forge-app').unlink()\n")
    final = _evaluation(pair / "final.json", _probe("final"))
    feedback = _evaluation(pair / "feedback.json", _probe("feedback"))
    _run(pair, final, "--feedback-evaluation", str(feedback))
    report = _report(pair)
    assert report["status"] == "complete"
    off, on = (report["arms"][arm] for arm in ("off", "on"))
    assert off["candidates"][1]["final_score"]["status"] == "gate_fail"
    assert (off["final_quality"], on["final_quality"]) == (0, 1)


def test_feedback_follows_the_inherited_candidate_after_a_crash(pair: Path) -> None:
    _harness(
        pair,
        _AGENT.replace(
            "value = 'improved'",
            "if Path('answer.txt').exists() and 'discarded attempt' not in prompt: sys.exit(3)\nvalue = 'improved'",
        ),
    )
    final = _evaluation(pair / "final.json", _probe("final"))
    feedback = _evaluation(pair / "feedback.json", _probe("feedback"))
    _run(pair, final, "--feedback-evaluation", str(feedback), candidates=3)
    on = _report(pair)["arms"]["on"]
    first, crashed, third = on["candidates"]
    assert crashed["attempt"]["exit_reason"] == "crash"
    assert third["parent"] == first["attempt"]["run_id"]
    assert third["received_council_feedback"]
    assert on["candidates_receiving_council_feedback"] == 2
    prompt = (Path(third["attempt"]["workspace"]) / "prompt.txt").read_text()
    assert "inherited candidate: 0/1 (scored)" in prompt
    assert "discarded attempt: 0/1 (failed)" in prompt
    assert "Council feedback for the inherited candidate" in prompt


def test_attempts_resume_from_the_same_pin_after_a_crash(pair: Path) -> None:
    seed = pair / "seed"
    seed.mkdir()

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=seed, text=True).strip()

    git("init", "--quiet")
    (seed / "base.txt").write_text("pinned")
    git("add", "base.txt")
    git("-c", "user.email=seed@example.test", "-c", "user.name=Forge Fixture", "commit", "-qm", "Pin start")
    commit = git("rev-parse", "HEAD")
    _harness(
        pair,
        _AGENT.replace(
            "assert model == 'fixed-model'",
            "assert model == 'fixed-model' and Path('base.txt').read_text() == 'pinned'\n"
            "if 'Hidden test results' not in prompt: sys.exit(3)",
        ),
        f'\n[seed.app]\nrepository = "seed"\ncommit = "{commit}"\n',
    )
    final = _evaluation(pair / "final.json", _probe("final"))
    feedback = _evaluation(pair / "feedback.json", _probe("feedback"))
    _run(pair, final, "--feedback-evaluation", str(feedback), candidates=3)
    report = _report(pair)
    assert report["held_equal"]["start"]
    for arm in report["arms"].values():
        failed, recovered, last = arm["candidates"]
        assert failed["attempt"]["exit_reason"] == "crash"
        assert recovered["attempt"]["exit_reason"] == "ok"
        assert recovered["parent"] is None
        assert failed["attempt"]["starting_head"] == recovered["attempt"]["starting_head"] == commit
        assert last["parent"] == recovered["attempt"]["run_id"]
        assert arm["selected_candidate"] == last["attempt"]["run_id"]
        assert arm["total_cost_usd"] is None
