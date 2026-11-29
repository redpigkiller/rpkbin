"""Single-source-of-truth selective CI and local regression test selector."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from functools import lru_cache
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
from typing import Iterable

GROUPS: tuple[str, ...] = ("core", "wave", "isasim", "mcucc", "calc", "package")
ZERO_SHA = "0" * 40

FULL_TRIGGER_FILES = frozenset({
    "pyproject.toml",
    "rpkbin/__init__.py",
    ".github/workflows/ci.yml",
    "LICENSE",
    "THIRD_PARTY_NOTICES.md",
    "README.md",
    "README_zh.md",
})

GROUP_TEST_PATHS: dict[str, tuple[str, ...]] = {
    "core": (
        "tests/jobcore",
        "tests/flow",
        "tests/mapbv",
        "tests/tablepack",
        "tests/ci",
    ),
    "wave": ("tests/wave",),
    "isasim": ("tests/isasim", "tests/isasim_gui"),
    "mcucc": ("tests/mcucc",),
    "calc": ("tests/calc",),
}

# Explicit forward/reverse dependency rules: changing a prefix activates these groups.
PREFIX_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # Global tooling/CI scripts -> fail-safe all groups
    ("tools/ci/", GROUPS),
    # Core libraries + reverse deps
    ("rpkbin/mapbv.py", ("core", "package")),
    ("rpkbin/tablepack/", ("core", "package")),
    ("rpkbin/jobcore/", ("core", "wave", "package")),
    ("rpkbin/flow/", ("core", "wave", "package")),
    ("tests/mapbv/", ("core",)),
    ("tests/tablepack/", ("core",)),
    ("tests/jobcore/", ("core",)),
    ("tests/flow/", ("core",)),
    ("tests/ci/", ("core",)),
    ("scripts/", ("core", "package")),
    ("sync_to_public.py", ("core", "package")),
    # Bundled AI agent skill & top-level CLI
    ("skills/", ("core", "package")),
    ("rpkbin/_skill/", ("core", "package")),
    ("rpkbin/__main__.py", ("core", "package")),
    # Wave + tests
    ("rpkbin/wave/", ("wave", "package")),
    ("tests/wave/", ("wave",)),
    # ISA simulator / GUI + mcucc reverse dep
    ("rpkbin/isasim/", ("isasim", "mcucc", "package")),
    ("rpkbin/app/isasim_gui/", ("isasim", "package")),
    ("rpkbin/app/__init__.py", ("isasim", "calc", "package")),
    ("tests/isasim/", ("isasim",)),
    ("tests/isasim_gui/", ("isasim",)),
    # mcucc
    ("rpkbin/mcucc/", ("mcucc", "package")),
    ("tests/mcucc/", ("mcucc",)),
    # calc
    ("rpkbin/app/calc/", ("calc", "package")),
    ("tests/calc/", ("calc",)),
)

DOC_MODULE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("mapbv/", ("core",)),
    ("tablepack/", ("core",)),
    ("jobcore/", ("core",)),
    ("flow/", ("core",)),
    ("wave/", ("wave",)),
    ("isasim/", ("isasim",)),
    ("app/isasim_gui/", ("isasim",)),
    ("mcucc/", ("mcucc",)),
    ("calc/", ("calc",)),
)


@dataclass(frozen=True)
class Selection:
    """Result of mapping changed paths or explicit scope to CI/local groups."""

    groups: dict[str, bool]
    reason: str
    changed_files: tuple[str, ...] = ()

    @property
    def selected_groups(self) -> list[str]:
        return [group for group in GROUPS if self.groups[group]]

    @property
    def any_selected(self) -> bool:
        return any(self.groups.values())


def _normalize_path(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _all_groups(reason: str, files: Iterable[str] = ()) -> Selection:
    return Selection({group: True for group in GROUPS}, reason, tuple(files))


def _match_path(path: str) -> tuple[bool, set[str]]:
    """Return ``(trigger_all, matched_groups)`` for one normalized repo-relative path."""
    if path in FULL_TRIGGER_FILES:
        return True, set(GROUPS)

    for prefix, mapped in PREFIX_RULES:
        if prefix.endswith("/") and path.startswith(prefix):
            return False, set(mapped)
        if not prefix.endswith("/") and path == prefix:
            return False, set(mapped)

    if path.startswith("docs/"):
        parts = PurePosixPath(path).parts
        if len(parts) >= 3 and parts[1] in ("en", "zh"):
            sub = "/".join(parts[2:])
            for doc_prefix, mapped in DOC_MODULE_RULES:
                if sub.startswith(doc_prefix):
                    return False, set(mapped)
        # Other top-level docs (docs/README.md, docs/en/README.md, etc.)
        return False, set()

    # Fail-safe: unknown source or test module paths run everything.
    if path.startswith("rpkbin/") or path.startswith("tests/"):
        return True, set(GROUPS)

    return False, set()


def select_for_files(files: Iterable[str], *, scope: str = "auto") -> Selection:
    """Select groups for changed files or an explicit override scope."""
    if scope == "all":
        return _all_groups("Explicit scope 'all'")
    if scope in GROUPS:
        return Selection({g: g == scope for g in GROUPS}, f"Explicit scope '{scope}'")
    if scope != "auto":
        raise ValueError(f"Unknown scope {scope!r}")

    normalized = tuple(_normalize_path(p) for p in files if p and p.strip())
    if not normalized:
        return Selection({g: False for g in GROUPS}, "No changed files detected", ())

    active: set[str] = set()
    for path in normalized:
        trigger_all, mapped = _match_path(path)
        if trigger_all:
            return _all_groups(f"Full-suite trigger path: {path}", normalized)
        active.update(mapped)

    reason = (
        "Matched changed paths"
        if active
        else "Only non-runtime metadata/docs changed"
    )
    return Selection({g: g in active for g in GROUPS}, reason, normalized)


def _git_lines(repo_root: Path, *args: str) -> list[str]:
    result = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def collect_git_changes(
    repo_root: Path,
    *,
    base: str | None = None,
    head: str | None = None,
) -> tuple[list[str] | None, str | None]:
    """Return ``(files, fallback_reason)``; non-None ``fallback_reason`` triggers full suite."""
    if base is not None:
        if not base or base == ZERO_SHA:
            return None, "Initial branch push or missing base commit"
        target_head = head or "HEAD"
        try:
            files = _git_lines(repo_root, "diff", "--name-only", base, target_head)
        except (OSError, subprocess.CalledProcessError) as exc:
            return None, f"git diff {base}..{target_head} failed ({exc})"
        return files, None

    try:
        tracked = _git_lines(repo_root, "diff", "--name-only", "HEAD")
        untracked = _git_lines(
            repo_root,
            "ls-files",
            "--others",
            "--exclude-standard",
            "--",
            "rpkbin",
            "tests",
            "docs",
            "skills",
            "tools",
            "scripts",
            "pyproject.toml",
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        return None, f"git working tree inspection failed ({exc})"
    return sorted(set(tracked) | set(untracked)), None


def select_from_repo(
    repo_root: Path,
    *,
    scope: str = "auto",
    base: str | None = None,
    head: str | None = None,
    files: Iterable[str] | None = None,
) -> Selection:
    if scope != "auto":
        return select_for_files((), scope=scope)
    if files is not None:
        return select_for_files(files, scope="auto")
    changed, fallback_reason = collect_git_changes(repo_root, base=base, head=head)
    if fallback_reason is not None:
        return _all_groups(f"Fail-safe all: {fallback_reason}")
    assert changed is not None
    return select_for_files(changed, scope="auto")


def write_github_output(output_path: Path, selection: Selection) -> None:
    lines = [f"{group}={'true' if selection.groups[group] else 'false'}" for group in GROUPS]
    lines.append(f"any={'true' if selection.any_selected else 'false'}")
    lines.append(f"selected={' '.join(selection.selected_groups)}")
    with output_path.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


@lru_cache(maxsize=1)
def _has_xdist() -> bool:
    return importlib.util.find_spec("xdist") is not None


def _run_step(cmd: list[str], *, cwd: Path, env: dict[str, str], label: str) -> int:
    print(f"[select_tests] Running {label}: {' '.join(cmd)}", flush=True)
    completed = subprocess.run(cmd, cwd=cwd, env=env)
    return completed.returncode


def run_selected_tests(repo_root: Path, selection: Selection, *, parallel: bool = False) -> int:
    if not selection.any_selected:
        print("[select_tests] No test groups triggered; nothing to run.")
        return 0

    xdist_flags: list[str] = []
    if parallel and _has_xdist():
        xdist_flags = ["-n", "auto", "--dist", "worksteal"]

    base_env = dict(os.environ)
    for group in selection.selected_groups:
        if group == "package":
            continue
        paths = [p for p in GROUP_TEST_PATHS[group] if (repo_root / p).exists()]
        if not paths:
            continue
        env = dict(base_env)
        if group == "calc":
            env.setdefault("QT_QPA_PLATFORM", "offscreen")
        elif group == "mcucc":
            env["PYTHONUTF8"] = ""
        cmd = [sys.executable, "-m", "pytest", *paths]
        if group in ("wave", "mcucc") and xdist_flags:
            cmd.extend(xdist_flags)
        cmd.extend(["-q", "-ra"])
        rc = _run_step(cmd, cwd=repo_root, env=env, label=group)
        if rc != 0:
            return rc

        if group == "core" and (repo_root / "scripts" / "test_sync_to_public.py").is_file():
            rc = _run_step(
                [sys.executable, "-m", "unittest", "discover", "-s", "scripts", "-p", "test_sync_to_public.py"],
                cwd=repo_root,
                env=base_env,
                label="core-sync-tests",
            )
            if rc != 0:
                return rc

    if selection.groups["package"]:
        print(
            "[select_tests] Package metadata/code changed; run "
            "`python -m build && python tools/ci/check_wheel.py dist` before release.",
            flush=True,
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="Base git ref/SHA for CI diff selection.")
    parser.add_argument("--head", help="Head git ref/SHA for CI diff selection.")
    parser.add_argument("--files", nargs="*", help="Explicit list of changed repo-relative paths.")
    parser.add_argument(
        "--scope",
        choices=("auto", "all", *GROUPS),
        default="auto",
        help="Override group selection (default: auto).",
    )
    parser.add_argument("--github-output", type=Path, help="Append GitHub Actions outputs to this file.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON selection summary.")
    parser.add_argument("--run", action="store_true", help="Execute selected pytest groups locally.")
    parser.add_argument("--parallel", action="store_true", help="Pass pytest-xdist flags when installed.")
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[2]
    selection = select_from_repo(
        repo_root,
        scope=args.scope,
        base=args.base,
        head=args.head,
        files=args.files,
    )

    if args.github_output is not None:
        write_github_output(args.github_output, selection)

    if args.as_json:
        pytest_paths = [
            path
            for group in selection.selected_groups
            for path in GROUP_TEST_PATHS.get(group, ())
        ]
        print(json.dumps({
            "groups": selection.groups,
            "selected": selection.selected_groups,
            "any": selection.any_selected,
            "pytest_paths": pytest_paths,
            "reason": selection.reason,
            "changed_files": list(selection.changed_files),
        }, indent=2))
    else:
        print(
            f"[select_tests] {selection.reason} -> groups: "
            f"{', '.join(selection.selected_groups) or '(none)'}"
        )

    if args.run:
        return run_selected_tests(repo_root, selection, parallel=args.parallel)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
