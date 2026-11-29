"""Tests for the bundled AI agent skill and ``python -m rpkbin skill`` CLI."""

from __future__ import annotations

import importlib.resources
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILLS_DIR = REPO_ROOT / "skills" / "rpkbin"
BUNDLED_DIR = REPO_ROOT / "rpkbin" / "_skill"

_FORBIDDEN_IMPORTS = (
    "rpkbin.wave",
    "rpkbin.flow",
    "rpkbin.jobcore",
    "rpkbin.isasim",
    "rpkbin.mcucc",
    "rpkbin.app",
    "rpkbin.mapbv",
    "rpkbin.tablepack",
    "numpy",
    "regex",
)


def _collect_files(root: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if "__pycache__" in rel.parts or path.suffix == ".pyc":
            continue
        files[rel.as_posix()] = path.read_bytes()
    return files


def _run_rpkbin(*args: str, env_overrides: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["PYTHONUTF8"] = "1"
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-B", "-m", "rpkbin", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


def test_skill_bundle_parity():
    assert SKILLS_DIR.is_dir(), SKILLS_DIR
    assert (SKILLS_DIR / "SKILL.md").is_file()
    assert BUNDLED_DIR.is_dir(), BUNDLED_DIR
    assert (BUNDLED_DIR / "SKILL.md").is_file()
    assert not (BUNDLED_DIR / "__init__.py").exists()
    assert not list(BUNDLED_DIR.rglob("*.py"))

    source_files = _collect_files(SKILLS_DIR)
    bundled_files = _collect_files(BUNDLED_DIR)
    assert sorted(bundled_files) == sorted(source_files)
    for rel, content in source_files.items():
        assert bundled_files[rel] == content, f"Mismatch in {rel}"


def test_skill_markdown_has_no_repo_escape_links():
    text = (SKILLS_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert "../.." not in text
    assert "python -m rpkbin skill path" in text
    assert "python -m rpkbin skill install" in text


def test_cli_skill_path_and_module_isolation():
    proc = _run_rpkbin("skill", "path")
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.strip().splitlines()
    assert len(lines) == 1
    assert Path(lines[0]).resolve() == BUNDLED_DIR.resolve()

    probe = (
        "import sys; "
        "import rpkbin.__main__ as m; "
        "rc = m.main(['skill', 'path']); "
        "assert rc == 0; "
        "print('\\n'.join(sorted(sys.modules)))"
    )
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT), PYTHONUTF8="1")
    isolated = subprocess.run(
        [sys.executable, "-X", "utf8", "-B", "-c", probe],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert isolated.returncode == 0, isolated.stderr
    loaded = set(isolated.stdout.splitlines())
    for forbidden in _FORBIDDEN_IMPORTS:
        assert not any(
            mod == forbidden or mod.startswith(forbidden + ".") for mod in loaded
        ), f"Unexpected import {forbidden} in {sorted(loaded)}"


def test_cli_skill_install_dest_and_overwrite_guard(tmp_path):
    dest = tmp_path / "nested" / "rpkbin"
    expected_files = _collect_files(BUNDLED_DIR)

    first = _run_rpkbin("skill", "install", "--dest", str(dest))
    assert first.returncode == 0, first.stderr
    assert Path(first.stdout.strip()).resolve() == dest.resolve()
    assert _collect_files(dest) == expected_files
    assert not list(dest.rglob("__pycache__"))
    assert not list(dest.rglob("*.pyc"))

    second = _run_rpkbin("skill", "install", "--dest", str(dest))
    assert second.returncode != 0
    assert "--force" in second.stderr

    stale = dest / "stale.txt"
    stale.write_text("stale", encoding="utf-8")
    readonly = dest / "readonly.txt"
    readonly.write_text("ro", encoding="utf-8")
    readonly.chmod(stat.S_IREAD)

    forced = _run_rpkbin("skill", "install", "--dest", str(dest), "--force")
    assert forced.returncode == 0, forced.stderr
    assert not stale.exists()
    assert not readonly.exists()
    assert _collect_files(dest) == expected_files


def test_cli_skill_install_file_and_symlink_guards(tmp_path):
    expected_files = _collect_files(BUNDLED_DIR)

    file_dest = tmp_path / "file_dest"
    file_dest.write_text("keep", encoding="utf-8")
    no_force = _run_rpkbin("skill", "install", "--dest", str(file_dest))
    assert no_force.returncode != 0
    assert file_dest.read_text(encoding="utf-8") == "keep"

    with_force = _run_rpkbin("skill", "install", "--dest", str(file_dest), "--force")
    assert with_force.returncode == 0, with_force.stderr
    assert file_dest.is_dir()
    assert _collect_files(file_dest) == expected_files

    target_dir = tmp_path / "target_dir"
    target_dir.mkdir()
    sentinel = target_dir / "sentinel.txt"
    sentinel.write_text("preserve", encoding="utf-8")
    link_dest = tmp_path / "link_dest"
    try:
        os.symlink(target_dir, link_dest, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Symbolic links are unavailable in this environment")

    link_no_force = _run_rpkbin("skill", "install", "--dest", str(link_dest))
    assert link_no_force.returncode != 0
    assert link_dest.is_symlink()
    assert sentinel.read_text(encoding="utf-8") == "preserve"

    link_force = _run_rpkbin("skill", "install", "--dest", str(link_dest), "--force")
    assert link_force.returncode == 0, link_force.stderr
    assert not link_dest.is_symlink()
    assert _collect_files(link_dest) == expected_files
    assert sentinel.read_text(encoding="utf-8") == "preserve"

    broken_link = tmp_path / "broken_link"
    os.symlink(tmp_path / "missing_target", broken_link, target_is_directory=True)
    broken_no_force = _run_rpkbin("skill", "install", "--dest", str(broken_link))
    assert broken_no_force.returncode != 0
    assert broken_link.is_symlink()

    broken_force = _run_rpkbin("skill", "install", "--dest", str(broken_link), "--force")
    assert broken_force.returncode == 0, broken_force.stderr
    assert not broken_link.is_symlink()
    assert _collect_files(broken_link) == expected_files


def test_cli_skill_install_requires_explicit_target(tmp_path):
    missing_target = _run_rpkbin("skill", "install")
    assert missing_target.returncode != 0

    both_targets = _run_rpkbin(
        "skill", "install", "--agent", "claude", "--dest", str(tmp_path / "out")
    )
    assert both_targets.returncode != 0


@pytest.mark.parametrize(
    ("agent", "rel_parts"),
    [
        ("antigravity", (".gemini", "config", "skills", "rpkbin")),
        ("claude", (".claude", "skills", "rpkbin")),
        ("codex", (".codex", "skills", "rpkbin")),
        ("cursor", (".cursor", "skills", "rpkbin")),
    ],
)
def test_cli_skill_install_agent_presets(tmp_path, agent, rel_parts):
    proc = _run_rpkbin(
        "skill",
        "install",
        "--agent",
        agent,
        env_overrides={"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
    )
    assert proc.returncode == 0, proc.stderr
    expected_dest = tmp_path.joinpath(*rel_parts)
    assert Path(proc.stdout.strip()).resolve() == expected_dest.resolve()
    assert _collect_files(expected_dest) == _collect_files(BUNDLED_DIR)


def test_cli_skill_missing_bundle_returns_error(monkeypatch, tmp_path, capsys):
    import rpkbin.__main__ as rpkbin_main

    monkeypatch.setattr(importlib.resources, "files", lambda _pkg: tmp_path / "missing")
    assert rpkbin_main.main(["skill", "path"]) == 1
    assert "SKILL.md" in capsys.readouterr().err

    assert rpkbin_main.main(["skill", "install", "--dest", str(tmp_path / "out")]) == 1
    assert "SKILL.md" in capsys.readouterr().err
