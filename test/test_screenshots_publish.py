"""The commit job accepts nothing from the capture job but the scenario's images."""

import subprocess
import sys
from pathlib import Path

import pytest

from forge.screenshots.publish import PublishError, main, take_images
from forge.screenshots.scenario import Scenario, load

PNG = b"\x89PNG\r\n\x1a\n" + b"pixels"
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 "
SCENARIO = """format = "{format}"
[desk]
width = 1
height = 1
[[shots]]
name = "hero"
app = {{ argv = ["app"] }}
[[shots]]
name = "detail"
app = {{ argv = ["app"] }}
"""


def checkout(root: Path, image_format: str = "png") -> Scenario:
    directory = root / "docs/screenshots"
    directory.mkdir(parents=True)
    config = directory / "screenshots.toml"
    config.write_text(SCENARIO.format(format=image_format), encoding="utf-8")
    return load(config, root)


def upload(uploads: Path, name: str, data: bytes) -> None:
    path = uploads / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


@pytest.mark.parametrize(
    ("image_format", "name", "data"),
    [("png", "hero.png", PNG), ("webp", "detail.webp", WEBP), ("jpeg", "hero.jpg", b"\xff\xd8\xff\xe0")],
)
def test_the_scenarios_images_are_taken(tmp_path: Path, image_format: str, name: str, data: bytes) -> None:
    scenario = checkout(tmp_path / "repo", image_format)
    upload(tmp_path / "up", f"docs/screenshots/{name}", data)
    assert take_images(scenario, tmp_path / "up") == [Path("docs/screenshots") / name]
    assert (tmp_path / "repo/docs/screenshots" / name).read_bytes() == data


@pytest.mark.parametrize(
    ("name", "data", "message"),
    [
        (".github/workflows/ci.yml", PNG, "not an image of this scenario"),
        ("docs/screenshots/screenshots.toml", PNG, "not an image of this scenario"),
        ("docs/screenshots/other.png", PNG, "not an image of this scenario"),
        ("hero.png", PNG, "not an image of this scenario"),
        ("docs/screenshots/hero.webp", WEBP, "not an image of this scenario"),
        ("docs/screenshots/hero.png", b"#!/bin/sh", "not a png image"),
    ],
)
def test_anything_else_is_refused_and_nothing_is_written(tmp_path: Path, name: str, data: bytes, message: str) -> None:
    scenario = checkout(tmp_path / "repo")
    upload(tmp_path / "up", "docs/screenshots/detail.png", PNG)
    upload(tmp_path / "up", name, data)
    with pytest.raises(PublishError, match=message):
        take_images(scenario, tmp_path / "up")
    assert [p.name for p in (tmp_path / "repo/docs/screenshots").iterdir()] == ["screenshots.toml"]


@pytest.mark.skipif(sys.platform == "win32", reason="creating symlinks needs a privilege on Windows")
def test_symlinks_are_refused_on_both_sides(tmp_path: Path) -> None:
    scenario = checkout(tmp_path / "repo")
    secret = tmp_path / "secret"
    secret.write_bytes(PNG)
    link = tmp_path / "up/docs/screenshots/hero.png"
    link.parent.mkdir(parents=True)
    link.symlink_to(secret)
    with pytest.raises(PublishError, match="is a symlink"):
        take_images(scenario, tmp_path / "up")
    link.unlink()
    link.write_bytes(PNG + b"new")
    (tmp_path / "repo/docs/screenshots/hero.png").symlink_to(secret)
    with pytest.raises(PublishError, match="leaves the repository"):
        take_images(scenario, tmp_path / "up")
    assert secret.read_bytes() == PNG


@pytest.mark.skipif(sys.platform == "win32", reason="creating symlinks needs a privilege on Windows")
def test_a_linked_directory_cannot_lead_outside_the_repository(tmp_path: Path) -> None:
    scenario = checkout(tmp_path / "repo")
    outside = tmp_path / "outside"
    (tmp_path / "repo/docs/screenshots").rename(outside)
    (tmp_path / "repo/docs/screenshots").symlink_to(outside, target_is_directory=True)
    upload(tmp_path / "up", "docs/screenshots/hero.png", PNG)
    with pytest.raises(PublishError, match="leaves the repository"):
        take_images(scenario, tmp_path / "up")
    assert not (outside / "hero.png").exists()


def test_command_lists_what_it_wrote_and_fails_on_a_bad_upload(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    checkout(repo)
    upload(tmp_path / "up", "docs/screenshots/hero.png", PNG)
    written = tmp_path / "written"
    argv = ["--repo", str(repo), "--config", "docs/screenshots/screenshots.toml"]
    argv += ["--uploads", str(tmp_path / "up"), "--written-list", str(written)]
    assert main(argv) == 0
    assert written.read_text(encoding="utf-8") == "docs/screenshots/hero.png\n"
    written.unlink()
    upload(tmp_path / "up", "README.md", PNG)
    assert main(argv) == 1
    assert "README.md is not an image" in capsys.readouterr().err
    assert not written.exists()


def test_it_runs_on_the_standard_library_alone() -> None:
    source = Path(__file__).parent.parent / "src"
    code = f"import sys; sys.path.insert(0, {str(source)!r}); import forge.screenshots.publish"
    subprocess.run([sys.executable, "-I", "-S", "-c", code], check=True)
