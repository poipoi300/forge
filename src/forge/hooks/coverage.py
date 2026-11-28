"""Run the tests under coverage, merge every platform's reports, and gate changed lines.

The hook's command is the same everywhere; the environment chooses the mode:

- By default it collects this platform's coverage, then gates it.
- `FORGE_COVERAGE_COLLECT=<dir>` only collects into `<dir>`. Each CI lane does
  this on its own platform.
- `FORGE_COVERAGE_REPORTS=<dir>` runs no tests. It merges the lanes' reports,
  one subdirectory per lane, and gates the merge, so a line counts as covered
  when any platform runs it.

`DIFF_COVER_COMPARE_BRANCH` names the base (default `origin/main`), fetched
from `origin` when it is missing locally. `FORGE_DIFF_RANGE_NOTATION` is `...`
(changes since the merge base, the default) or `..` (the two tips, for a push
that may have replaced history).
"""

from __future__ import annotations

import argparse
import glob
import json
import ntpath
import os
import posixpath
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Sequence
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any, TextIO

from forge.hooks.pushed_tree import require_pushing_head

FAIL_UNDER = 90
PYTHON_DATA = "python.coverage"
RUST_DIR = "rust"
BUN_TRACE = "bun.info"


def project_tool(*argv: str) -> list[str]:
    """The command running a tool from the project's own locked environment."""
    return ["uv", "run", "--locked", *argv]


def _env() -> dict[str, str]:
    # pre-commit activates the hook's own virtualenv; the project's tools run in the project's.
    return {name: value for name, value in os.environ.items() if name != "VIRTUAL_ENV"}


def _run(argv: Sequence[str], *, cwd: Path | None = None, **env: str) -> int:
    return subprocess.run(argv, cwd=cwd, env={**_env(), **env}, check=False).returncode


_READ_COVERAGE_CONFIG = """
import json
import coverage
config = coverage.Coverage().config
print(json.dumps({name: getattr(config, name, None) for name in (
    "relative_files", "source", "source_pkgs", "source_dirs", "include_namespace_packages"
)}))
"""


def _coverage_settings() -> dict[str, Any]:
    """coverage.py's typed settings, read through its own configuration in the project's environment."""
    report = subprocess.run(
        # -I keeps the project's own files (say a coverage.py at the root) off the import path.
        project_tool("python", "-I", "-c", _READ_COVERAGE_CONFIG),
        env=_env(),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    settings: dict[str, Any] = json.loads(report)
    return settings


def _require_portable_python_config() -> None:
    """Fail unless coverage.py records repository-relative paths and measures first-party directories."""
    settings = _coverage_settings()
    missing = []
    if settings["relative_files"] is not True:
        missing.append("[run] relative_files = true, so lanes from other checkouts and platforms merge")
    # Package names (source_pkgs, or a name in source) skip unimported modules of namespace packages.
    roots = [str(root) for root in [*(settings["source"] or []), *(settings["source_dirs"] or [])]]
    if not roots or settings["source_pkgs"] or not all(Path(root).is_dir() for root in roots):
        missing.append("[run] source = [<first-party directories>], so a module no test imports still counts")
    if settings["include_namespace_packages"] is not True:
        missing.append("[report] include_namespace_packages = true, so directories without __init__.py count")
    if missing:
        raise SystemExit(f"forge-coverage-gate: set coverage.py's {'; '.join(missing)}")


def _check(argv: Sequence[str], *, cwd: Path | None = None, **env: str) -> None:
    if status := _run(argv, cwd=cwd, **env):
        raise SystemExit(status)


def _resolve_bun_dir(requested: Path, *, root: Path) -> Path:
    resolved = (root / requested).resolve()
    if requested.anchor or not resolved.is_relative_to(root):
        raise ValueError("--bun-dir must be a relative path inside the repository")
    if not resolved.is_dir():
        raise ValueError("--bun-dir must be an existing directory")
    return resolved


def collect(languages: Iterable[str], out: Path, *, bun_dir: Path = Path()) -> None:
    """Run each language's tests under coverage, writing this platform's reports into `out`."""
    enabled = set(languages)
    resolved_bun_dir = _resolve_bun_dir(bun_dir, root=Path.cwd().resolve()) if "bun" in enabled else None
    out.mkdir(parents=True, exist_ok=True)
    if "python" in enabled:
        _require_portable_python_config()
        data = (out / PYTHON_DATA).resolve()
        # COVERAGE_FILE, unlike --data-file, also reaches the subprocesses coverage.py measures.
        _check(project_tool("coverage", "run", "-m", "pytest"), COVERAGE_FILE=str(data))
        # `parallel = true` writes suffixed shards; each lane publishes one data file.
        if shards := sorted(out.glob(f"{PYTHON_DATA}.*")):
            _check(project_tool("coverage", "combine", f"--data-file={data}", *(str(shard) for shard in shards)))
    if "rust" in enabled:
        rust = out / RUST_DIR
        rust.mkdir(exist_ok=True)
        manifest = subprocess.check_output(
            ["cargo", "locate-project", "--workspace", "--message-format", "plain"], text=True
        )
        (rust / "manifest.txt").write_text(manifest, encoding="utf-8")
        _check(
            [
                "cargo",
                "llvm-cov",
                "nextest",
                "--workspace",
                "--locked",
                "--lcov",
                "--output-path",
                str(rust / "lcov.info"),
            ]
        )
    if resolved_bun_dir is not None:
        _collect_bun(out, resolved_bun_dir)


def _normalize_bun_lcov(trace: Iterable[str], output: TextIO, *, root: PurePath, bun_dir: PurePath) -> None:
    """Rebase Bun's source records onto repository-relative POSIX paths."""
    windows = isinstance(root, PureWindowsPath)
    flavour: type[PurePath] = PureWindowsPath if windows else PurePosixPath
    normalize = ntpath.normpath if windows else posixpath.normpath
    header: list[str] = []
    in_repo = False
    skipping = False
    for raw in trace:
        line = raw.rstrip("\r\n")
        if line.startswith("SF:"):
            source = flavour(line[3:].replace("\\", "/"))
            path = flavour(normalize(bun_dir / source))
            # Imports can reach outside the checkout, where there are no git diff lines to gate.
            in_repo = path.is_relative_to(root)
            skipping = not in_repo
            if in_repo:
                for prefix in header:
                    print(prefix, file=output)
                print(f"SF:{path.relative_to(root).as_posix()}", file=output)
            header.clear()
        elif skipping:
            if line == "end_of_record":
                skipping = False
        elif in_repo:
            print(line, file=output)
            if line == "end_of_record":
                in_repo = False
        else:
            header.append(line)


def _collect_bun(out: Path, bun_dir: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="forge-bun-coverage-") as scratch:
        _check(["bun", "test", "--coverage", "--coverage-reporter=lcov", f"--coverage-dir={scratch}"], cwd=bun_dir)
        report = Path(scratch) / "lcov.info"
        if not report.is_file():
            raise SystemExit("forge-coverage-gate: bun test did not produce an LCOV report")
        with (
            report.open(encoding="utf-8") as trace,
            (out / BUN_TRACE).open("w", encoding="utf-8") as output,
        ):
            _normalize_bun_lcov(trace, output, root=Path.cwd().resolve(), bun_dir=bun_dir)


def merge_lcov(reports: Iterable[Path], output: TextIO) -> None:
    """Join native LCOV traces under repository-relative source names.

    Each report directory holds `lcov.info` and `manifest.txt`, the workspace
    manifest path on the platform that wrote the trace. diff-cover sums the
    hits of records that share a source name, so a line covered on any
    platform counts, and a line only one platform compiles stays measured.
    """
    for report in reports:
        manifest = (report / "manifest.txt").read_text(encoding="utf-8").rstrip("\r\n")
        flavour: type[PurePath] = PureWindowsPath if PureWindowsPath(manifest).drive else PurePosixPath
        root = flavour(manifest).parent
        with (report / "lcov.info").open(encoding="utf-8") as trace:
            for raw in trace:
                line = raw.removesuffix("\n")
                if line.startswith("SF:"):
                    source = flavour(line[3:])
                    if source.is_relative_to(root):
                        source = source.relative_to(root)
                    line = f"SF:{source.as_posix()}"
                print(line, file=output)


def _python_report(lanes: Sequence[Path], work: Path) -> Path:
    data, xml = work / PYTHON_DATA, work / "python.xml"
    _check(
        project_tool(
            "coverage", "combine", "--keep", f"--data-file={data}", *(str(lane / PYTHON_DATA) for lane in lanes)
        )
    )
    _check(project_tool("coverage", "xml", f"--data-file={data}", "-o", str(xml)))
    return xml


def _rust_report(lanes: Sequence[Path], work: Path) -> Path:
    merged = work / "rust.info"
    with merged.open("w", encoding="utf-8") as output:
        merge_lcov((lane / RUST_DIR for lane in lanes), output)
    return merged


def _bun_report(lanes: Sequence[Path], work: Path) -> Path:
    merged = work / BUN_TRACE
    # Sum hits within one LCOV report so platform-only lines still count when uncovered.
    with merged.open("w", encoding="utf-8") as output:
        for lane in lanes:
            with (lane / BUN_TRACE).open(encoding="utf-8") as trace:
                for line in trace:
                    print(line.rstrip("\r\n"), file=output)
    return merged


def _ensure_base(ref: str) -> None:
    # A commit, or the empty tree that an initial push compares against.
    if subprocess.run(["git", "cat-file", "-e", ref], capture_output=True).returncode:
        _check(["git", "fetch", "--quiet", "origin", ref.removeprefix("origin/")])


def _excluded(globs: Iterable[str]) -> list[str]:
    # diff-cover matches exclusions with fnmatch against a file's basename and its
    # absolute path, and fnmatch's `*` crosses `/`. Expanding the globs here into
    # escaped absolute paths keeps each exemption to exactly the files it names.
    return sorted({glob.escape((Path.cwd() / path).as_posix()) for pattern in globs for path in Path().glob(pattern)})


def gate(
    languages: Iterable[str],
    lanes: Sequence[Path],
    work: Path,
    *,
    fail_under: int,
    excludes: Sequence[str],
) -> int:
    """Merge the lanes' reports per language and hold each to `fail_under` on changed lines."""
    compare = os.environ.get("DIFF_COVER_COMPARE_BRANCH", "origin/main")
    notation = os.environ.get("FORGE_DIFF_RANGE_NOTATION", "...")
    _ensure_base(compare)
    builders = {"python": _python_report, "rust": _rust_report, "bun": _bun_report}
    failed = 0
    # diff-cover requires separate XML and LCOV invocations and passes an empty measured diff.
    for language in languages:
        report = builders[language](lanes, work)
        argv = [
            "diff-cover",
            str(report),
            f"--compare-branch={compare}",
            f"--diff-range-notation={notation}",
            f"--fail-under={fail_under}",
        ]
        if excludes:
            argv += ["--exclude", *excludes]
        failed |= int(bool(_run(project_tool(*argv))))
    return failed


def main(argv: Sequence[str] | None = None) -> int:
    """Collect, gate, or both, as the environment selects."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--python", action="store_true", help="run pytest under coverage.py")
    parser.add_argument("--rust", action="store_true", help="run cargo nextest under cargo-llvm-cov")
    parser.add_argument("--bun", action="store_true", help="run bun test under Bun's coverage reporter")
    parser.add_argument("--bun-dir", help="directory to run bun test in, relative to the repository (default: .)")
    parser.add_argument("--fail-under", type=int, default=FAIL_UNDER, help="changed-line coverage percent (>= 90)")
    parser.add_argument(
        "--exclude-glob",
        action="append",
        default=[],
        help="exempt the paths a glob matches (`*` stays in one directory)",
    )
    args = parser.parse_args(argv)
    if args.bun_dir is not None and not args.bun:
        parser.error("--bun-dir requires --bun")
    languages = [language for language in ("python", "rust", "bun") if getattr(args, language)]
    if not languages:
        parser.error("choose at least one language: --python, --rust, --bun")
    bun_dir = Path(args.bun_dir or ".")
    if args.bun:
        try:
            _resolve_bun_dir(bun_dir, root=Path.cwd().resolve())
        except ValueError as error:
            parser.error(str(error))
    if args.fail_under < FAIL_UNDER:
        parser.error(f"--fail-under {args.fail_under} is below forge's floor of {FAIL_UNDER}")
    if os.environ.get("FORGE_DIFF_RANGE_NOTATION", "...") not in {"..", "..."}:
        parser.error("FORGE_DIFF_RANGE_NOTATION must be '..' or '...'")
    collect_dir, reports_dir = os.environ.get("FORGE_COVERAGE_COLLECT"), os.environ.get("FORGE_COVERAGE_REPORTS")
    if collect_dir and reports_dir:
        parser.error("set FORGE_COVERAGE_COLLECT or FORGE_COVERAGE_REPORTS, not both")
    excludes = _excluded(args.exclude_glob)

    if collect_dir:
        collect(languages, Path(collect_dir), bun_dir=bun_dir)
        return 0
    with tempfile.TemporaryDirectory(prefix="forge-coverage-") as scratch:
        work = Path(scratch)
        if reports_dir:
            lanes = sorted(path for path in Path(reports_dir).iterdir() if path.is_dir())
            if not lanes:
                parser.error(f"no lane reports under {reports_dir}")
        else:
            require_pushing_head(parser)
            lanes = [work / "local"]
            collect(languages, lanes[0], bun_dir=bun_dir)
        return gate(languages, lanes, work, fail_under=args.fail_under, excludes=excludes)


if __name__ == "__main__":
    sys.exit(main())
