"""Take the images a capture job uploaded into a fresh checkout, trusting none of them.

The capture job builds and runs the project, so a compromised dependency could put anything in
its upload. Only the images the committed scenario names are accepted, and only as image data.
Runs on the standard library alone: `python3 -m forge.screenshots.publish`.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from pathlib import Path

from forge.screenshots.scenario import Scenario, ScenarioError, load

_SIGNATURES: dict[str, Callable[[bytes], bool]] = {
    "png": lambda head: head.startswith(b"\x89PNG\r\n\x1a\n"),
    "webp": lambda head: head[:4] == b"RIFF" and head[8:12] == b"WEBP",
    "jpeg": lambda head: head.startswith(b"\xff\xd8\xff"),
}


class PublishError(ValueError):
    """An upload holds something other than the scenario's images."""


def take_images(scenario: Scenario, uploads: Path) -> list[Path]:
    """Copy every upload into the checkout and return the written paths, relative to its root."""
    extension = scenario.encoding.extension
    output = scenario.output_dir.relative_to(scenario.root)
    expected = {output / f"{shot.name}.{extension}" for shot in scenario.shots}
    accepted: dict[Path, bytes] = {}
    for upload in sorted(uploads.rglob("*")):
        path = upload.relative_to(uploads)
        if upload.is_symlink():
            raise PublishError(f"{path} is a symlink")
        if upload.is_dir():
            continue
        if path not in expected:
            raise PublishError(f"{path} is not an image of this scenario")
        data = upload.read_bytes()
        if not _SIGNATURES[scenario.encoding.format](data[:16]):
            raise PublishError(f"{path} is not a {scenario.encoding.format} image")
        accepted[path] = data
    # Written only once every upload has passed, so a refused upload changes nothing.
    for path, data in accepted.items():
        target = scenario.root / path
        if target.is_symlink() or not target.parent.resolve().is_relative_to(scenario.root.resolve()):
            raise PublishError(f"{path} leaves the repository through a symlink")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return list(accepted)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True, help="checkout to write the images into")
    parser.add_argument("--config", type=Path, required=True, help="scenario, relative to --repo")
    parser.add_argument("--uploads", type=Path, required=True, help="directory the images were downloaded to")
    parser.add_argument("--written-list", type=Path, required=True, help="file to list the written images in")
    args = parser.parse_args(argv)
    try:
        repo = args.repo.resolve()
        written = take_images(load(repo / args.config, repo), args.uploads)
    except (ScenarioError, PublishError) as e:
        print(f"forge screenshots: {e}", file=sys.stderr)
        return 1
    args.written_list.write_text("".join(f"{path.as_posix()}\n" for path in written), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
