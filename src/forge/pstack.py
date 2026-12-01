"""Stage the pinned upstream Claude Code plugin without running its setup."""

import os
import subprocess
import tarfile
from pathlib import Path

from forge.config import ConfigError

PLUGIN_PATH = "/run/forge/pstack"
_UPSTREAM = "https://github.com/cursor/plugins.git"
_PLUGIN = "harness/pstack/claude-code"


def stage_plugin(directory: Path, revision: str) -> Path:
    """Export exactly the requested Git tree to a clean, operator-owned directory."""
    directory.mkdir(exist_ok=True)
    repository = directory / "upstream.git"
    archive = directory / "pstack.tar"
    commands = (
        ("git", "init", "--bare", "--template=", "-q", str(repository)),
        (
            "git",
            "-C",
            str(repository),
            "fetch",
            "--depth=1",
            "--no-tags",
            "--no-recurse-submodules",
            "--",
            _UPSTREAM,
            revision,
        ),
        ("git", "-C", str(repository), "archive", "-o", str(archive), f"{revision}:{_PLUGIN}"),
    )
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    try:
        for command in commands:
            subprocess.run(command, env=environment, capture_output=True, check=True, timeout=60)
        plugin = directory / "pstack"
        with tarfile.open(archive) as exported:
            exported.extractall(plugin, filter="data")
    except (subprocess.SubprocessError, OSError, tarfile.TarError) as error:
        raise ConfigError(f"could not stage Claude Code pstack at {revision}: {error}") from error
    return plugin
