"""Give isolated Claude Code access to an operator-selected Messages API."""

import http.client
import json
import os
import socketserver
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socket import socket
from threading import BoundedSemaphore, Lock, Thread
from urllib.parse import urlsplit

from forge.config import ClaudeBudget, ConfigError

_ROUTES = {"/v1/messages", "/v1/messages?beta=true", "/v1/messages/count_tokens", "/v1/messages/count_tokens?beta=true"}
_FORWARD_HEADERS = ("anthropic-beta", "user-agent", "x-app")
_BETAS = {
    "claude-code-20250219",
    "context-management-2025-06-27",
    "effort-2025-11-24",
    "interleaved-thinking-2025-05-14",
    "per-turn-control-2026-07-01",
    "thinking-token-count-2026-05-13",
}
_REQUEST_FIELDS = {
    "context_management",
    "max_tokens",
    "messages",
    "metadata",
    "model",
    "output_config",
    "stop_sequences",
    "stream",
    "system",
    "temperature",
    "thinking",
    "tool_choice",
    "tools",
    "top_k",
    "top_p",
}
_INLINE_BLOCKS = {"text", "thinking", "redacted_thinking", "tool_use"}
_MAX_BODY_BYTES = 16 * 1024 * 1024
_MAX_OUTPUT_TOKENS = 128_000
# An upstream response can outlive the listener that accepted its request.
_HOST_WORKERS = BoundedSemaphore(4)


@dataclass(frozen=True)
class MessagesAPI:
    scheme: str
    host: str
    port: int | None
    credential_header: str
    credential: str = field(repr=False)

    @classmethod
    def from_environment(cls) -> "MessagesAPI":
        """Read host credentials that are never mounted into the sandbox."""
        key = os.environ.get("FORGE_CLAUDE_API_KEY")
        token = os.environ.get("FORGE_CLAUDE_AUTH_TOKEN")
        if bool(key) == bool(token):
            raise ConfigError("set one of FORGE_CLAUDE_API_KEY or FORGE_CLAUDE_AUTH_TOKEN for isolated Claude runs")
        try:
            url = urlsplit(os.environ.get("FORGE_CLAUDE_API_URL", "https://api.anthropic.com"))
            if (
                not url.hostname
                or url.username is not None
                or url.path not in {"", "/"}
                or url.query
                or url.fragment
                or not (url.scheme == "https" or (url.scheme == "http" and url.hostname == "127.0.0.1"))
            ):
                raise ValueError("expected a bare HTTPS origin or an HTTP origin on 127.0.0.1")
            return cls(
                url.scheme, url.hostname, url.port, "x-api-key" if key else "authorization", key or f"Bearer {token}"
            )
        except ValueError as error:
            raise ConfigError(f"invalid FORGE_CLAUDE_API_URL: {error}") from error

    @contextmanager
    def listen(self, path: Path, budget: ClaudeBudget) -> Iterator[None]:
        """Expose only the Messages API on a socket mounted into the agent."""
        with _MessagesServer(path, self, budget) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            try:
                yield
            finally:
                server.shutdown()
                thread.join()


class _MessagesServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path: Path, api: MessagesAPI, budget: ClaudeBudget) -> None:
        self.api = api
        self.model = budget.model
        self._remaining = {False: budget.max_turns, True: budget.max_turns}
        self._lock = Lock()
        super().__init__(str(path), _MessagesRequest)

    def process_request(self, request: socket | tuple[bytes, socket], client_address: object) -> None:
        if not _HOST_WORKERS.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            _HOST_WORKERS.release()
            raise

    def process_request_thread(self, request: socket | tuple[bytes, socket], client_address: object) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            _HOST_WORKERS.release()

    def take_request(self, count_tokens: bool) -> bool:
        with self._lock:
            if self._remaining[count_tokens] == 0:
                return False
            self._remaining[count_tokens] -= 1
            return True


def _local_content(content: object) -> bool:
    if isinstance(content, str):
        return True
    if not isinstance(content, list):
        return False
    for block in content:
        if not isinstance(block, dict):
            return False
        match block.get("type"):
            case "image" | "document":
                source = block.get("source")
                if not isinstance(source, dict) or source.get("type") not in ("base64", "text"):
                    return False
            case "tool_result":
                if not _local_content(block.get("content", "")):
                    return False
            case str(kind) if kind in _INLINE_BLOCKS:
                pass
            case _:
                return False
    return True


def _client_tools_only(body: object) -> bool:
    if not isinstance(body, dict) or body.keys() - _REQUEST_FIELDS:
        return False
    messages = body.get("messages")
    if (
        not isinstance(messages, list)
        or not all(
            isinstance(message, dict)
            and message.keys() <= {"role", "content", "output_config"}
            and message.get("role") in ("assistant", "user", "system")
            and _local_content(message.get("content"))
            for message in messages
        )
        or not _local_content(body.get("system", ""))
    ):
        return False
    tools = body.get("tools", [])
    return isinstance(tools, list) and all(
        isinstance(tool, dict) and tool.get("type", "custom") == "custom" for tool in tools
    )


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


class _MessagesRequest(BaseHTTPRequestHandler):
    server: _MessagesServer
    timeout = 30

    def log_message(self, *_args: object) -> None:
        # The request path and payload come from the untrusted agent.
        return

    def do_POST(self) -> None:
        if self.path not in _ROUTES:
            self.send_error(404)
            return
        length = self.headers.get("Content-Length", "")
        if not length.isascii() or not length.isdecimal() or len(length) > 8 or not 0 < int(length) <= _MAX_BODY_BYTES:
            self.send_error(400, "Expected a bounded Messages request body")
            return
        payload = self.rfile.read(int(length))
        try:
            body = json.loads(payload, object_pairs_hook=_unique_keys)
        except (ValueError, RecursionError):
            self.send_error(400, "Expected a JSON object")
            return
        betas = self.headers.get("anthropic-beta")
        if (
            betas is not None and any(beta.strip() not in _BETAS for beta in betas.split(","))
        ) or not _client_tools_only(body):
            self.send_error(403, "Only local content and client-side tools are allowed")
            return
        count_tokens = self.path.startswith("/v1/messages/count_tokens")
        assert isinstance(body, dict)
        tokens = body.get("max_tokens", 0)
        if body.get("model") != self.server.model or not (
            count_tokens or (type(tokens) is int and 0 < tokens <= _MAX_OUTPUT_TOKENS)
        ):
            self.send_error(403, "Model or output-token limit is outside the configured budget")
            return
        if not self.server.take_request(count_tokens):
            self.send_error(429, "Claude request budget exhausted")
            return
        api = self.server.api
        headers = {name: self.headers[name] for name in _FORWARD_HEADERS if name in self.headers}
        headers.update({"anthropic-version": "2023-06-01", "content-type": "application/json"})
        headers[api.credential_header] = api.credential
        connection_type = http.client.HTTPSConnection if api.scheme == "https" else http.client.HTTPConnection
        connection = connection_type(api.host, api.port, timeout=90)
        try:
            try:
                connection.request("POST", self.path, payload, headers)
                response = connection.getresponse()
            except (OSError, ValueError, http.client.HTTPException):
                self.send_error(502, "Messages API unavailable")
                return
            self.send_response(response.status)
            self.send_header("Content-Type", response.headers.get("Content-Type", "application/json"))
            self.end_headers()
            while data := response.read1(65536):
                self.wfile.write(data)
        except (OSError, http.client.HTTPException):
            self.close_connection = True
        finally:
            connection.close()
