"""Top-level ``python -m rpkbin`` CLI (standard library only)."""

from __future__ import annotations

import argparse
import importlib.resources
import os
from pathlib import Path
import shutil
import stat
import sys

from . import __version__

_AGENT_DESTS: dict[str, tuple[str, ...]] = {
    "antigravity": (".gemini", "config", "skills", "rpkbin"),
    "claude": (".claude", "skills", "rpkbin"),
    "codex": (".codex", "skills", "rpkbin"),
    "cursor": (".cursor", "skills", "rpkbin"),
}


def _bundled_skill_dir() -> Path:
    """Return the resolved path to the bundled ``rpkbin/_skill`` directory."""
    resource = importlib.resources.files("rpkbin").joinpath("_skill")
    raw_path = os.fspath(resource) if isinstance(resource, os.PathLike) else str(resource)
    skill_dir = Path(raw_path)
    if not (skill_dir / "SKILL.md").is_file():
        raise FileNotFoundError(
            f"Bundled skill directory is missing SKILL.md: {skill_dir}"
        )
    return skill_dir.resolve()


def _force_remove_dir(path: Path) -> None:
    """Remove a directory tree, clearing read-only attributes if needed."""
    def _on_exc(func, target_path, _exc):
        os.chmod(target_path, stat.S_IWRITE)
        func(target_path)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_exc)
    else:
        shutil.rmtree(path, onerror=lambda func, target_path, exc: _on_exc(func, target_path, exc[1]))


def _resolve_dest(agent: str | None, dest: Path | None) -> Path:
    if agent is not None:
        return Path.home().joinpath(*_AGENT_DESTS[agent])
    assert dest is not None
    return dest.expanduser()


def _cmd_skill_path() -> int:
    try:
        skill_dir = _bundled_skill_dir()
    except (FileNotFoundError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(skill_dir)
    return 0


def _cmd_skill_install(agent: str | None, dest_arg: Path | None, force: bool) -> int:
    try:
        src = _bundled_skill_dir()
    except (FileNotFoundError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    dest = _resolve_dest(agent, dest_arg)

    if not dest.is_symlink():
        resolved_dest = dest.resolve(strict=False)
        if resolved_dest == src or resolved_dest.is_relative_to(src):
            print(
                f"error: destination cannot overlap bundled skill directory: {dest}",
                file=sys.stderr,
            )
            return 1

    if dest.is_symlink() or dest.exists():
        if not force:
            print(
                f"error: destination already exists: {dest} (pass --force to overwrite)",
                file=sys.stderr,
            )
            return 1
        try:
            if dest.is_symlink() or dest.is_file():
                dest.unlink()
            else:
                _force_remove_dir(dest)
        except OSError as exc:
            print(f"error: failed to remove existing destination {dest}: {exc}", file=sys.stderr)
            return 1

    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            src,
            dest,
            dirs_exist_ok=False,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    except OSError as exc:
        print(f"error: failed to install skill to {dest}: {exc}", file=sys.stderr)
        return 1

    print(dest.resolve())
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rpkbin",
        description="rpkbin toolkit CLI.",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"rpkbin {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    skill_parser = subparsers.add_parser(
        "skill",
        help="Locate or install the bundled rpkbin AI agent skill.",
    )
    skill_subparsers = skill_parser.add_subparsers(dest="skill_command", required=True)

    skill_subparsers.add_parser(
        "path",
        help="Print the filesystem path to the bundled skill directory.",
    )

    install_parser = skill_subparsers.add_parser(
        "install",
        help="Copy the bundled skill directory into an agent or custom directory.",
    )
    target_group = install_parser.add_mutually_exclusive_group(required=True)
    target_group.add_argument(
        "--agent",
        choices=tuple(_AGENT_DESTS),
        help="Target agent preset directory under the user's home directory.",
    )
    target_group.add_argument(
        "--dest",
        type=Path,
        help="Explicit destination directory path (e.g. ~/.claude/skills/rpkbin).",
    )
    install_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing destination file, symlink, or directory.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "skill":
        if args.skill_command == "path":
            return _cmd_skill_path()
        if args.skill_command == "install":
            return _cmd_skill_install(args.agent, args.dest, args.force)
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
