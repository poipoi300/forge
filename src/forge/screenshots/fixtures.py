"""Fixtures: files a scenario downloads once, verifies by sha256, and lays out for its shots."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from forge.screenshots.scenario import Fixture

Opener = Callable[[urllib.request.Request], BinaryIO]
USER_AGENT = "forge-screenshots (+https://github.com/poipoi300/forge)"


class FixtureError(RuntimeError):
    """A fixture could not be downloaded or did not match its checksum."""


def _digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            sha.update(chunk)
    return sha.hexdigest()


def _open(request: urllib.request.Request) -> BinaryIO:
    response: BinaryIO = urllib.request.urlopen(request, timeout=60)
    return response


def fetch(fixture: Fixture, cache: Path, opener: Opener = _open) -> Path:
    """The cached copy of `fixture`, downloading and verifying it first when needed."""
    cache.mkdir(parents=True, exist_ok=True)
    blob: Path = cache / fixture.sha256
    if blob.exists() and _digest(blob) == fixture.sha256:
        return blob
    request = urllib.request.Request(fixture.url, headers={"User-Agent": USER_AGENT})
    # A name of its own, so runs sharing the cache never write into each other's download.
    with tempfile.NamedTemporaryFile(dir=cache, prefix=f".{fixture.sha256}.", suffix=".part", delete=False) as out:
        partial = Path(out.name)
    try:
        with opener(request) as response, partial.open("wb") as out:
            shutil.copyfileobj(response, out)
    except OSError as e:
        partial.unlink(missing_ok=True)
        raise FixtureError(f"cannot download {fixture.url}: {e}") from e
    actual = _digest(partial)
    if actual != fixture.sha256:
        partial.unlink()
        raise FixtureError(f"{fixture.url} has sha256 {actual}, expected {fixture.sha256}")
    partial.replace(blob)
    return blob


def lay_out(fixtures: tuple[Fixture, ...], cache: Path, root: Path, opener: Opener = _open) -> None:
    """Place every fixture at `root/<dest>` (a hard link to the cache when the filesystem allows)."""
    for fixture in fixtures:
        blob = fetch(fixture, cache, opener)
        dest = root / fixture.dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.unlink(missing_ok=True)
        try:
            os.link(blob, dest)
        except OSError:
            shutil.copyfile(blob, dest)
