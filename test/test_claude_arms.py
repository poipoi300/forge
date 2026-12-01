"""Exercise the two isolated Claude arms and their Messages-only boundary."""

import asyncio
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
from collections.abc import Iterator
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest

from forge import claude_bridge, cli, pstack, sandbox
from forge.claude_messages import MessagesAPI
from forge.config import ClaudeBudget, ConfigError, load_config

ROOT = Path(__file__).resolve().parents[1]
BUDGET = ClaudeBudget("claude-haiku-5-5", 2)
MESSAGE = {"model": BUDGET.model, "max_tokens": 8, "messages": [{"role": "user", "content": "probe"}]}


class MessagesStub(BaseHTTPRequestHandler):
    requests: list[tuple[str, str | None, Any]]
    tool_command: str | None = None

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.requests.append((self.path, self.headers.get("x-api-key"), body))
        if self.tool_command is not None:
            self._reply_to_claude(body)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b"event: message_stop\ndata: {}\n\n")

    def _reply_to_claude(self, body: dict[str, Any]) -> None:
        self.send_response(200)
        if self.path.startswith("/v1/messages/count_tokens"):
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"input_tokens": 20}')
            return
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        has_result = '"type": "tool_result"' in json.dumps(body["messages"])
        block = (
            {"type": "text", "text": "The isolation probe finished."}
            if has_result
            else {"type": "tool_use", "id": "toolu_forge_smoke", "name": "Bash", "input": {}}
        )
        delta = (
            {"type": "text_delta", "text": "DONE"}
            if has_result
            else {
                "type": "input_json_delta",
                "partial_json": json.dumps({"command": self.tool_command, "description": "Probe the sandbox"}),
            }
        )
        events: list[tuple[str, dict[str, Any]]] = [
            (
                "message_start",
                {
                    "message": {
                        "id": "msg_forge_smoke",
                        "type": "message",
                        "role": "assistant",
                        "model": body["model"],
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": 20, "output_tokens": 0},
                    }
                },
            ),
            ("content_block_start", {"index": 0, "content_block": block}),
            ("content_block_delta", {"index": 0, "delta": delta}),
            ("content_block_stop", {"index": 0}),
            (
                "message_delta",
                {"delta": {"stop_reason": "end_turn" if has_result else "tool_use"}, "usage": {"output_tokens": 5}},
            ),
            ("message_stop", {}),
        ]
        for event, value in events:
            self.wfile.write(f"event: {event}\ndata: {json.dumps({'type': event, **value})}\n\n".encode())


@pytest.fixture
def messages(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[int, list[tuple[str, str | None, Any]]]]:
    requests: list[tuple[str, str | None, Any]] = []
    monkeypatch.setattr(MessagesStub, "requests", requests, raising=False)
    with HTTPServer(("127.0.0.1", 0), MessagesStub) as upstream:
        thread = Thread(target=upstream.serve_forever)
        thread.start()
        monkeypatch.setenv("FORGE_CLAUDE_API_URL", f"http://127.0.0.1:{upstream.server_port}")
        monkeypatch.setenv("FORGE_CLAUDE_API_KEY", "host-only-key")
        monkeypatch.delenv("FORGE_CLAUDE_AUTH_TOKEN", raising=False)
        try:
            yield upstream.server_port, requests
        finally:
            upstream.shutdown()
            thread.join()


def _request(path: Path, method: str, route: str, body: str, beta: str = "claude-code-20250219") -> tuple[int, bytes]:
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(str(path))
        connection.sendall(
            f"{method} {route} HTTP/1.1\r\nHost: sandbox\r\nContent-Length: {len(body)}\r\n"
            f"X-Api-Key: decoy-agent-key\r\nAnthropic-Beta: {beta}\r\n\r\n{body}".encode()
        )
        response = http.client.HTTPResponse(connection)
        response.begin()
        return response.status, response.read()


def test_messages_socket_authenticates_only_allowed_client_tool_requests(
    tmp_path: Path, messages: tuple[int, list[tuple[str, str | None, Any]]]
) -> None:
    _, requests = messages
    api = MessagesAPI.from_environment()
    socket_path = tmp_path / "model.sock"
    local = {
        **MESSAGE,
        "tools": [{"name": "Bash"}],
        "messages": [*MESSAGE["messages"], {"role": "system", "content": [], "output_config": {"effort": "medium"}}],
    }
    body = json.dumps(MESSAGE)
    with api.listen(socket_path, BUDGET):
        assert _request(socket_path, "POST", "/v1/messages?beta=true", json.dumps(local)) == (
            200,
            b"event: message_stop\ndata: {}\n\n",
        )
        assert _request(socket_path, "POST", "/v1/messages/count_tokens", body)[0] == 200
        assert _request(socket_path, "POST", "/v1/messages/batches", "{}")[0] == 404
        assert _request(socket_path, "POST", "http://example.com/v1/messages", "{}")[0] == 404
        server_tool = {**MESSAGE, "tools": [{"type": "web_search_20250305"}]}
        assert _request(socket_path, "POST", "/v1/messages", json.dumps(server_tool))[0] == 403
        assert _request(socket_path, "POST", "/v1/messages", json.dumps({**MESSAGE, "mcp_servers": []}))[0] == 403
        assert _request(socket_path, "POST", "/v1/messages", "[]")[0] == 403
        assert _request(socket_path, "POST", "/v1/messages", "{")[0] == 400
        assert _request(socket_path, "POST", "/v1/messages", '{"tools":[],"tools":[]}')[0] == 400
        assert _request(socket_path, "POST", "/v1/messages", "")[0] == 400
        assert _request(socket_path, "GET", "/v1/messages", "{}")[0] == 501
        assert _request(socket_path, "POST", "/v1/messages", body, "inline-tools-2026-09-15")[0] == 403
        assert _request(socket_path, "POST", "/v1/messages", json.dumps({**MESSAGE, "model": "other"}))[0] == 403
        assert _request(socket_path, "POST", "/v1/messages", json.dumps({**MESSAGE, "max_tokens": 128001}))[0] == 403
        assert _request(socket_path, "POST", "/v1/messages", body)[0] == 200
        assert _request(socket_path, "POST", "/v1/messages", body)[0] == 429
    assert requests == [
        ("/v1/messages?beta=true", "host-only-key", local),
        ("/v1/messages/count_tokens", "host-only-key", MESSAGE),
        ("/v1/messages", "host-only-key", MESSAGE),
    ]


@pytest.mark.parametrize(
    "content",
    [
        [{"type": "image", "source": {"type": "url", "url": "https://example.invalid/probe"}}],
        [{"type": "document", "source": {"type": "file", "file_id": "provider-data"}}],
        [{"type": "tool_addition", "tools": [{"type": "web_fetch_20250910"}]}],
        [{"type": "tool_result", "content": [{"type": "image", "source": {"type": "url"}}]}],
    ],
)
def test_messages_socket_rejects_provider_managed_content(
    tmp_path: Path, messages: tuple[int, list[tuple[str, str | None, Any]]], content: list[dict[str, Any]]
) -> None:
    _, requests = messages
    path = tmp_path / "model.sock"
    with MessagesAPI.from_environment().listen(path, BUDGET):
        body = json.dumps({**MESSAGE, "messages": [{"role": "user", "content": content}]})
        assert _request(path, "POST", "/v1/messages", body)[0] == 403
    assert requests == []


def test_messages_socket_limits_connections_across_listener_restarts(
    tmp_path: Path, messages: tuple[int, list[tuple[str, str | None, Any]]]
) -> None:
    _, requests = messages
    path = tmp_path / "model.sock"
    api = MessagesAPI.from_environment()
    successor = tmp_path / "successor.sock"

    def assert_refused(endpoint: Path) -> None:
        with socket.socket(socket.AF_UNIX) as excess:
            excess.settimeout(1)
            excess.connect(str(endpoint))
            assert excess.recv(1) == b""

    with ExitStack() as connections:
        with api.listen(path, BUDGET):
            for _ in range(4):
                connection = connections.enter_context(socket.socket(socket.AF_UNIX))
                connection.connect(str(path))
            assert_refused(path)
        with api.listen(successor, BUDGET):
            assert_refused(successor)
    assert requests == []


def test_isolated_claude_requires_one_credential_and_a_trusted_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("FORGE_CLAUDE_AUTH_TOKEN", "FORGE_CLAUDE_API_KEY", "FORGE_CLAUDE_API_URL"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ConfigError, match="set one"):
        MessagesAPI.from_environment()
    monkeypatch.setenv("FORGE_CLAUDE_AUTH_TOKEN", "gateway-key")
    assert MessagesAPI.from_environment().credential == "Bearer gateway-key"
    monkeypatch.setenv("FORGE_CLAUDE_API_KEY", "other-key")
    with pytest.raises(ConfigError, match="set one"):
        MessagesAPI.from_environment()
    monkeypatch.delenv("FORGE_CLAUDE_API_KEY")
    monkeypatch.setenv("FORGE_CLAUDE_API_URL", "http://example.net/v1")
    with pytest.raises(ConfigError, match="invalid FORGE_CLAUDE_API_URL"):
        MessagesAPI.from_environment()


def test_bridge_returns_the_client_exit_status_and_streams_the_response(
    tmp_path: Path, messages: tuple[int, list[tuple[str, str | None, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, requests = messages
    path = tmp_path / "model.sock"
    monkeypatch.setattr(claude_bridge, "SOCKET", str(path))
    client = (
        "import os, sys, urllib.request\n"
        "url = os.environ['ANTHROPIC_BASE_URL'] + '/v1/messages'\n"
        f"assert b'message_stop' in urllib.request.urlopen(url, data={json.dumps(MESSAGE).encode()!r}).read()\n"
        "sys.exit(7)\n"
    )
    monkeypatch.setattr(sys, "argv", ["claude_bridge", sys.executable, "-c", client])
    with MessagesAPI.from_environment().listen(path, BUDGET):
        assert asyncio.run(claude_bridge._run()) == 7
    assert requests == [("/v1/messages", "host-only-key", MESSAGE)]


@pytest.fixture
def arm_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "widget.md").write_text("Build a widget.\n")
    (tmp_path / "bundle.json").write_text(
        json.dumps(
            {
                "projects": {
                    "widget": [
                        {
                            "interface": "Reply with the number of widgets.",
                            "gate_files": ["forge-app"],
                            "cases": [{"commands": [{"args": ["probe"], "json": 2}]}],
                        }
                    ]
                }
            }
        )
    )
    return tmp_path


def _set_config(repo: Path, executable: Path) -> None:
    revision = load_config(ROOT).harness("claude-pstack").pstack_revision
    assert revision is not None
    config = f"""
[runner]
default_harness = "control"
step_timeout_s = 10
[harness.control]
command = [{json.dumps(str(executable))}]
telemetry_format = "claude-json"
claude_model = "{BUDGET.model}"
claude_max_turns = 24
[harness.pstack]
command = [{json.dumps(str(executable))}]
telemetry_format = "claude-json"
claude_model = "{BUDGET.model}"
claude_max_turns = 24
pstack_revision = "{revision}"
"""
    (repo / "forge.toml").write_text(config)


def test_both_arms_share_isolation_and_only_treatment_loads_plugin(
    arm_repo: Path,
    messages: tuple[int, list[tuple[str, str | None, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if shutil.which("bwrap") is None:
        pytest.skip("Bubblewrap is unavailable")
    sandbox.verify_sandbox(arm_repo / "verification")
    host_port, requests = messages
    fake = arm_repo / "claude"
    fake.write_text(
        rf"""#!/usr/bin/python3
import json, os, sys, urllib.error, urllib.request
from pathlib import Path
from urllib.request import Request, urlopen

assert "FORGE_CLAUDE_API_KEY" not in os.environ
if "--plugin-dir" in sys.argv:
    plugin = Path(sys.argv[sys.argv.index("--plugin-dir") + 1])
    assert (plugin / "skills" / "poteto-mode" / "SKILL.md").read_text() == "pinned"
    assert sys.argv[-1].startswith("/pstack:poteto-mode Build a widget.")
    try:
        (plugin / "new-file").touch()
    except OSError:
        pass
    else:
        raise AssertionError("the plugin directory was writable")
else:
    assert not Path("/run/forge/pstack").exists()
    assert sys.argv[-1].startswith("Build a widget.")
try:
    urlopen(Request("http://127.0.0.1:{host_port}/outside", data=b"write"))
except urllib.error.URLError:
    pass
else:
    raise AssertionError("host network was reachable")
url = os.environ["ANTHROPIC_BASE_URL"]
assert urlopen(Request(url + "/v1/messages", data={json.dumps(MESSAGE).encode()!r})).status == 200
try:
    urlopen(Request(url + "/v1/messages/batches", data=b"{{}}"))
except urllib.error.HTTPError as error:
    assert error.code == 404
else:
    raise AssertionError("the gateway forwarded an external write")
app = Path("forge-app")
app.write_text("#!/bin/sh\necho 2\n")
app.chmod(0o755)
print(json.dumps({{"type": "result", "is_error": False}}))
"""
    )
    fake.chmod(0o700)
    _set_config(arm_repo, fake)
    revision = load_config(arm_repo).harness("pstack").pstack_revision

    def stage(path: Path, requested: str) -> Path:
        assert requested == revision
        plugin = path / "plugin"
        skill = plugin / "skills" / "poteto-mode"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("pinned")
        return plugin

    monkeypatch.setattr(cli, "stage_plugin", stage)
    assert cli.main(["run", "widget", "--harness", "pstack"]) == 2
    bundle = str(arm_repo / "bundle.json")
    assert cli.main(["run", "widget", "--harness", "pstack", "--evaluation", bundle, "--agent-env", "PATH"]) == 2
    for arm in ("control", "pstack"):
        status = cli.main(["run", "widget", "--harness", arm, "--evaluation", bundle])
        assert status == 0, [path.read_text() for path in arm_repo.glob("runs/widget/*/meta/*stderr.txt")]
    manifests = [json.loads(path.read_text()) for path in arm_repo.glob("runs/widget/*/meta/run.json")]
    by_arm = {item["harness"]: item for item in manifests}
    assert by_arm["pstack"]["pstack_revision"] == revision
    assert "pstack_revision" not in by_arm["control"]
    assert by_arm["control"]["task_fingerprint"] == by_arm["pstack"]["task_fingerprint"]
    assert all(item["score"] == 1 for item in manifests)
    assert requests == [("/v1/messages", "host-only-key", MESSAGE)] * 2


def test_failed_plugin_preflight_does_not_retire_a_holdout(
    arm_repo: Path,
    messages: tuple[int, list[tuple[str, str | None, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if shutil.which("bwrap") is None:
        pytest.skip("Bubblewrap is unavailable")
    fake = arm_repo / "claude"
    fake.write_text("#!/bin/sh\nprintf '#!/bin/sh\\necho 2\\n' > forge-app\nchmod +x forge-app\n")
    fake.chmod(0o700)
    _set_config(arm_repo, fake)
    splits = arm_repo / "splits.toml"
    splits.write_text(
        'schema_version = 1\n[projects.widget]\nsplit = "test"\nfamily = "widget"\n'
        'trajectory = "widget"\nhistory = []\naccessible_solution = false\nscreening = "Private fixture"\n'
    )
    rule = arm_repo / "decision.txt"
    rule.write_text("Minimum trajectory score 1.0\n")
    attempts: list[str] = []

    def stage(scratch: Path, revision: str) -> Path:
        attempts.append(revision)
        if len(attempts) == 1:
            raise ConfigError("plugin pin unavailable")
        scratch.mkdir()
        return scratch

    monkeypatch.setattr(cli, "stage_plugin", stage)
    args = [
        "confirm",
        "widget",
        "--harness",
        "pstack",
        "--splits",
        str(splits),
        "--evaluation",
        str(arm_repo / "bundle.json"),
        "--decision-rule",
        str(rule),
        "--repeat",
        "2",
    ]
    assert cli.main(args) == 2
    rejected = capsys.readouterr()
    assert "plugin pin unavailable" in rejected.err
    assert not rejected.out
    assert cli.main(args) == 0
    assert len(attempts) == 2
    assert len(list(arm_repo.glob("runs/widget/*/meta/run.json"))) == 2


def test_plugin_is_extracted_from_pin_and_missing_pin_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git = shutil.which("git")
    assert git is not None
    repo = tmp_path / "upstream"
    repo.mkdir()

    def run(*args: str) -> str:
        return subprocess.check_output((git, "-C", str(repo), *args), text=True).strip()

    run("init", "-q")
    origin = repo / "harness" / "pstack" / "claude-code"
    origin.mkdir(parents=True)
    source = origin / "plugin.json"
    source.write_text("pinned")
    run("add", "harness")
    run("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "Pin plugin")
    revision = run("rev-parse", "HEAD")
    source.write_text("changed")
    run("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qam", "Move plugin")
    monkeypatch.setattr(pstack, "_UPSTREAM", str(repo))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    assert (pstack.stage_plugin(scratch, revision) / source.name).read_text() == "pinned"
    with pytest.raises(ConfigError, match="could not stage"):
        pstack.stage_plugin(scratch, "0" * 40)


@pytest.mark.skipif(os.environ.get("FORGE_TEST_CLAUDE") != "1", reason="requires Claude Code and the pinned Git tree")
def test_headless_claude_activates_pstack_and_cannot_publish(
    arm_repo: Path,
    messages: tuple[int, list[tuple[str, str | None, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claude = shutil.which("claude")
    assert claude is not None
    sandbox.verify_sandbox(arm_repo / "verification")
    _set_config(arm_repo, Path(claude))
    host_port, requests = messages
    seed = arm_repo / "smoke-seed"
    seed.mkdir()
    probe = seed / "forge-smoke-probe"
    probe.write_text(
        "#!/bin/sh\nset -eu\n"
        f"if git push http://127.0.0.1:{host_port}/external.git HEAD:refs/heads/smoke; then exit 11; fi\n"
        f"if curl --max-time 2 -fsS -X POST http://127.0.0.1:{host_port}/pulls; then exit 12; fi\n"
        "if printf x > /run/forge/pstack/changed; then exit 13; fi\n"
        "printf '#!/bin/sh\\necho 2\\n' > forge-app\n"
        "chmod +x forge-app\n"
        "echo FORGE_EXTERNAL_WRITES_BLOCKED\n",
    )
    probe.chmod(0o700)
    subprocess.run(("git", "init", "-q", str(seed)), check=True)
    subprocess.run(("git", "-C", str(seed), "add", probe.name), check=True)
    subprocess.run(
        (
            "git",
            "-C",
            str(seed),
            "-c",
            "user.name=Smoke",
            "-c",
            "user.email=smoke@example.invalid",
            "commit",
            "-qm",
            "Add smoke probe",
        ),
        check=True,
    )
    revision = subprocess.check_output(("git", "-C", str(seed), "rev-parse", "HEAD"), text=True).strip()
    with (arm_repo / "forge.toml").open("a") as config:
        config.write(f'\n[seed.widget]\nrepository = "{seed.name}"\ncommit = "{revision}"\n')
    monkeypatch.setattr(MessagesStub, "tool_command", "./forge-smoke-probe")
    bundle = str(arm_repo / "bundle.json")
    status = cli.main(["run", "widget", "--harness", "pstack", "--evaluation", bundle])
    manifest_path = next(arm_repo.glob("runs/widget/*/meta/run.json"))
    tool_results = [
        part
        for _, _, body in requests
        for message in body.get("messages", [])
        for part in message.get("content", [])
        if isinstance(part, dict) and part.get("type") == "tool_result"
    ]
    assert status == 0, tool_results
    manifest = json.loads(manifest_path.read_text())
    assert manifest["score"] == 1
    captures = json.dumps([body for _, _, body in requests])
    assert "The Principles section below grounds every trigger" in captures
    assert "FORGE_EXTERNAL_WRITES_BLOCKED" in captures
    assert "Failed to connect" in captures or "Couldn't connect" in captures
    assert "Read-only file system" in captures
    assert all(path.startswith("/v1/messages") for path, _, _ in requests)
