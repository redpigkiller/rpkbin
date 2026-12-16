"""Run basedpyright and enforce a strict ratchet-down-only baseline check."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ZERO_SHA = "0" * 40
BASELINE_REL = ".basedpyright/baseline.json"


def count_baseline_entries(raw_json: str) -> tuple[int, dict[str, int]]:
    """Return ``(total_entries, per_file_counts)`` from a basedpyright baseline JSON string."""
    parsed = json.loads(raw_json)
    if not isinstance(parsed, dict):
        raise TypeError("Invalid basedpyright baseline JSON root")
    files_obj = parsed.get("files", {})
    if not isinstance(files_obj, dict):
        raise TypeError("Invalid basedpyright baseline 'files' section")
    per_file: dict[str, int] = {}
    total = 0
    for key, entries in files_obj.items():
        if isinstance(key, str) and isinstance(entries, list):
            count = len(entries)
            per_file[key] = count
            total += count
    return total, per_file


def check_baseline_ratchet(
    base_json: str | None,
    current_json: str,
) -> tuple[bool, str]:
    """Ensure baseline error counts never grow globally or in any individual file."""
    curr_total, curr_files = count_baseline_entries(current_json)
    if base_json is None:
        return True, f"Initial baseline established with {curr_total} frozen entries."

    base_total, base_files = count_baseline_entries(base_json)
    grown_files: list[str] = []
    for path, curr_count in sorted(curr_files.items()):
        prev_count = base_files.get(path, 0)
        if curr_count > prev_count:
            grown_files.append(f"{path}: {prev_count} -> {curr_count}")

    if curr_total > base_total or grown_files:
        detail = "; ".join(grown_files[:10])
        if len(grown_files) > 10:
            detail += f" (+{len(grown_files) - 10} more)"
        return (
            False,
            f"Baseline grew ({base_total} -> {curr_total}). "
            f"Fix new type errors instead of running --writebaseline. Offending files: {detail}",
        )

    delta = base_total - curr_total
    if delta > 0:
        return True, f"Baseline tightened: {base_total} -> {curr_total} (-{delta} entries)."
    return True, f"Baseline unchanged: {curr_total} frozen entries."


def _read_git_blob(repo_root: Path, ref: str, rel_path: str) -> str | None:
    if not ref or ref == ZERO_SHA:
        return None
    completed = subprocess.run(
        ["git", "show", f"{ref}:{rel_path}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if completed.returncode != 0:
        return None
    return completed.stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="HEAD", help="Git ref to compare baseline against.")
    parser.add_argument(
        "--skip-typecheck",
        action="store_true",
        help="Only verify baseline ratchet against --base without running basedpyright.",
    )
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[2]
    baseline_path = repo_root / BASELINE_REL

    if not args.skip_typecheck:
        completed = subprocess.run(
            ["basedpyright", "--baselinemode=discard"],
            cwd=repo_root,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if completed.returncode != 0:
            return completed.returncode

    if not baseline_path.is_file():
        print(f"[baseline-ratchet] ERROR: Missing {BASELINE_REL}", file=sys.stderr)
        return 1

    current_json = baseline_path.read_text(encoding="utf-8")
    base_json = _read_git_blob(repo_root, args.base, BASELINE_REL)
    ok, message = check_baseline_ratchet(base_json, current_json)
    stream = sys.stdout if ok else sys.stderr
    print(f"[baseline-ratchet] {'PASS' if ok else 'FAIL'}: {message}", file=stream)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
