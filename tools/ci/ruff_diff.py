"""Pure-Python Ruff diff-line ratchet for local gates and CI.

Freezes untouched legacy Ruff violations while enforcing every rule configured
in ``pyproject.toml`` with zero tolerance on newly added or modified Python lines
and untracked Python files.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ZERO_SHA = "0" * 40
DEFAULT_TARGETS: tuple[str, ...] = ("rpkbin", "tests", "tools", "scripts")
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def _normalize_rel(raw: str, repo_root: Path) -> str:
    path = Path(raw)
    if path.is_absolute():
        try:
            path = path.resolve().relative_to(repo_root.resolve())
        except ValueError:
            return raw.replace("\\", "/")
    text = path.as_posix()
    while text.startswith("./"):
        text = text[2:]
    return text


def parse_changed_lines(diff_text: str) -> dict[str, set[int]]:
    """Parse ``git diff -U0`` output into ``{repo_relative_posix_path: {1-based added/modified lines}}``."""
    changed: dict[str, set[int]] = {}
    current_file: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            continue
        if line.startswith("+++ "):
            current_file = None
            continue
        if current_file is None or not line.startswith("@@ "):
            continue
        match = _HUNK_HEADER_RE.match(line)
        if not match:
            continue
        start = int(match.group(1))
        count = 1 if match.group(2) is None else int(match.group(2))
        if count <= 0:
            continue
        changed.setdefault(current_file, set()).update(range(start, start + count))
    return changed


def _git_output(repo_root: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return completed.stdout


def _ref_has_path(repo_root: Path, ref: str, rel_path: str) -> bool:
    if not ref or ref == ZERO_SHA:
        return False
    completed = subprocess.run(
        ["git", "cat-file", "-e", f"{ref}:{rel_path}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return completed.returncode == 0


def is_ratchet_bootstrap(repo_root: Path, *, base: str | None, head: str | None) -> bool:
    """Return True when CI compares against a base commit predating this ratchet script."""
    if head is None or not base or base == ZERO_SHA:
        return False
    if not _ref_exists(repo_root, base):
        return False
    return not _ref_has_path(repo_root, base, "tools/ci/ruff_diff.py")


def _ref_exists(repo_root: Path, ref: str) -> bool:
    if not ref or ref == ZERO_SHA:
        return False
    completed = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return completed.returncode == 0


def collect_changed_python_lines(
    repo_root: Path,
    *,
    base: str | None,
    head: str | None,
    targets: tuple[str, ...],
) -> tuple[dict[str, set[int]], set[str]]:
    """Return ``(changed_lines_by_file, untracked_full_files)``."""
    target_paths = [t for t in targets if (repo_root / t).exists()]
    if not target_paths:
        return {}, set()

    if head is not None:
        effective_base = base if (base and _ref_exists(repo_root, base)) else None
        if effective_base is None:
            if _ref_exists(repo_root, f"{head}~1"):
                effective_base = f"{head}~1"
            else:
                return {}, set()
        diff_text = _git_output(
            repo_root,
            "diff",
            "-U0",
            "--no-color",
            "--diff-filter=ACMR",
            effective_base,
            head,
            "--",
            *target_paths,
        )
        changed = {
            path: lines
            for path, lines in parse_changed_lines(diff_text).items()
            if path.endswith(".py")
        }
        return changed, set()

    effective_base = base if (base and _ref_exists(repo_root, base)) else "HEAD"
    diff_text = _git_output(
        repo_root,
        "diff",
        "-U0",
        "--no-color",
        "--diff-filter=ACMR",
        effective_base,
        "--",
        *target_paths,
    )
    changed = {
        path: lines
        for path, lines in parse_changed_lines(diff_text).items()
        if path.endswith(".py")
    }
    untracked_raw = _git_output(
        repo_root,
        "ls-files",
        "--others",
        "--exclude-standard",
        "--",
        *target_paths,
    )
    untracked = {
        line.strip().replace("\\", "/")
        for line in untracked_raw.splitlines()
        if line.strip().endswith(".py")
    }
    return changed, untracked


def _extract_row(entry: dict[str, object], key: str, default: int) -> int:
    loc = entry.get(key)
    if isinstance(loc, dict):
        row = loc.get("row")
        if isinstance(row, int):
            return row
    return default


def _extract_col(entry: dict[str, object]) -> int:
    loc = entry.get("location")
    if isinstance(loc, dict):
        col = loc.get("column")
        if isinstance(col, int):
            return col
    return 1


def filter_new_violations(
    diagnostics: list[dict[str, object]],
    *,
    repo_root: Path,
    changed_lines: dict[str, set[int]],
    untracked_files: set[str],
) -> tuple[list[dict[str, object]], int]:
    """Split diagnostics into ``(new_violations, frozen_legacy_count)``."""
    new_violations: list[dict[str, object]] = []
    frozen_count = 0

    for item in diagnostics:
        raw_filename = item.get("filename")
        if not isinstance(raw_filename, str):
            continue
        rel = _normalize_rel(raw_filename, repo_root)
        if rel in untracked_files:
            new_violations.append(item)
            continue
        file_lines = changed_lines.get(rel)
        if not file_lines:
            frozen_count += 1
            continue
        start_row = _extract_row(item, "location", 0)
        end_row = max(start_row, _extract_row(item, "end_location", start_row))
        if any(row in file_lines for row in range(start_row, end_row + 1)):
            new_violations.append(item)
        else:
            frozen_count += 1

    return new_violations, frozen_count


def run_ruff_json(repo_root: Path, targets: list[str]) -> list[dict[str, object]]:
    cmd = ["ruff", "check", "--no-cache", "--output-format", "json", *targets]
    completed = subprocess.run(
        cmd,
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if completed.returncode not in (0, 1):
        raise RuntimeError(
            f"ruff check failed with exit code {completed.returncode}:\n{completed.stderr.strip()}"
        )
    stdout = completed.stdout.strip()
    if not stdout:
        return []
    parsed = json.loads(stdout)
    if not isinstance(parsed, list):
        raise TypeError("Unexpected JSON output from ruff check")
    return [entry for entry in parsed if isinstance(entry, dict)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="HEAD", help="Git base ref/SHA (default: HEAD).")
    parser.add_argument(
        "--head",
        default=None,
        help="Optional Git head ref/SHA (CI mode compares base..head; omit for working tree).",
    )
    parser.add_argument(
        "--targets",
        nargs="*",
        default=list(DEFAULT_TARGETS),
        help="Repo-relative directories to scan.",
    )
    parser.add_argument("--json-out", type=Path, default=None, help="Optional JSON report path.")
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[2]
    existing_targets = [t for t in args.targets if (repo_root / t).exists()]
    if not existing_targets:
        print("[ruff-diff] No target directories found; skipping.")
        return 0

    if is_ratchet_bootstrap(repo_root, base=args.base, head=args.head):
        summary = {
            "passed": True,
            "bootstrap": True,
            "new_violations": 0,
            "frozen_legacy": None,
            "changed_files": 0,
            "untracked_files": 0,
        }
        if args.json_out is not None:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(
            "[ruff-diff] PASS: Initial Ruff diff ratchet established "
            "(base commit predates tools/ci/ruff_diff.py)."
        )
        return 0

    changed_lines, untracked = collect_changed_python_lines(
        repo_root,
        base=args.base,
        head=args.head,
        targets=tuple(existing_targets),
    )

    if not changed_lines and not untracked:
        summary = {
            "passed": True,
            "new_violations": 0,
            "frozen_legacy": None,
            "changed_files": 0,
            "untracked_files": 0,
        }
        if args.json_out is not None:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print("[ruff-diff] No changed or untracked Python files; PASS (0 new violations).")
        return 0

    diagnostics = run_ruff_json(repo_root, existing_targets)
    new_violations, frozen_count = filter_new_violations(
        diagnostics,
        repo_root=repo_root,
        changed_lines=changed_lines,
        untracked_files=untracked,
    )

    formatted_violations: list[str] = []
    for item in new_violations:
        raw_filename = str(item.get("filename", ""))
        rel = _normalize_rel(raw_filename, repo_root)
        row = _extract_row(item, "location", 1)
        col = _extract_col(item)
        code = str(item.get("code", "RUFF"))
        message = str(item.get("message", ""))
        formatted_violations.append(f"{rel}:{row}:{col}: {code} {message}")

    summary = {
        "passed": len(new_violations) == 0,
        "new_violations": len(new_violations),
        "frozen_legacy": frozen_count,
        "changed_files": len(changed_lines),
        "untracked_files": len(untracked),
        "violations": formatted_violations,
    }
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    if formatted_violations:
        print(
            f"[ruff-diff] FAIL: {len(formatted_violations)} new Ruff violation(s) "
            f"({frozen_count} frozen legacy findings untouched):",
            file=sys.stderr,
        )
        for line in formatted_violations:
            print(f"  {line}", file=sys.stderr)
        return 1

    print(
        f"[ruff-diff] PASS: 0 new violations across {len(changed_lines)} modified and "
        f"{len(untracked)} untracked file(s) ({frozen_count} frozen legacy findings untouched)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
