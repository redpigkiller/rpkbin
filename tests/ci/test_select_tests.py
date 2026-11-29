"""Tests for tools/ci/select_tests.py selective CI & local test routing."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import pytest

_SPEC = importlib.util.spec_from_file_location(
    "select_tests",
    Path(__file__).resolve().parents[2] / "tools" / "ci" / "select_tests.py",
)
assert _SPEC is not None and _SPEC.loader is not None
select_tests = importlib.util.module_from_spec(_SPEC)
sys.modules["select_tests"] = select_tests
_SPEC.loader.exec_module(select_tests)

ALL_GROUPS = set(select_tests.GROUPS)


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (["rpkbin/app/calc/ui/app.py"], {"calc", "package"}),
        (["tests/calc/test_rc_calc_ui.py"], {"calc"}),
        (["docs/zh/calc/README.md"], {"calc"}),
        (["tests/isasim_gui/test_isasim_gui.py"], {"isasim"}),
        (["rpkbin/app/isasim_gui/server.py"], {"isasim", "package"}),
        (["rpkbin/isasim/sim.py"], {"isasim", "mcucc", "package"}),
        (["rpkbin/mcucc/compiler.py"], {"mcucc", "package"}),
        (["docs/en/mcucc/README.md"], {"mcucc"}),
        (["rpkbin/jobcore/manager.py"], {"core", "wave", "package"}),
        (["rpkbin/flow/_session.py"], {"core", "wave", "package"}),
        (["rpkbin/mapbv.py"], {"core", "package"}),
        (["rpkbin/tablepack/codec.py"], {"core", "package"}),
        (["rpkbin/wave/archive.py"], {"wave", "package"}),
        (["tests/wave/test_rc_wave_backend.py"], {"wave"}),
        (["scripts/sync_to_public.py"], {"core", "package"}),
        (["README.md"], ALL_GROUPS),
        (["pyproject.toml"], ALL_GROUPS),
        ([".github/workflows/ci.yml"], ALL_GROUPS),
        (["tools/ci/select_tests.py"], ALL_GROUPS),
        (["rpkbin/new_future_pkg/mod.py"], ALL_GROUPS),
        (["tests/new_future_pkg/test_mod.py"], ALL_GROUPS),
        (["skills/rpkbin/SKILL.md"], {"core", "package"}),
        (["rpkbin/_skill/SKILL.md"], {"core", "package"}),
        (["rpkbin/__main__.py"], {"core", "package"}),
        (["llms.txt"], set()),
        (["playground/isasim_demo/test_demo.py"], set()),
    ],
)
def test_select_for_files_mapping(files, expected):
    selection = select_tests.select_for_files(files)
    assert set(selection.selected_groups) == expected
    assert selection.any_selected is bool(expected)


def test_explicit_scopes():
    assert set(select_tests.select_for_files((), scope="all").selected_groups) == ALL_GROUPS
    assert set(select_tests.select_for_files((), scope="mcucc").selected_groups) == {"mcucc"}


def test_zero_sha_fails_safe_to_all(tmp_path):
    selection = select_tests.select_from_repo(tmp_path, base="0" * 40, head="abc123")
    assert set(selection.selected_groups) == ALL_GROUPS
    assert "Initial branch push" in selection.reason


def test_github_output_writer(tmp_path):
    out = tmp_path / "github_output.txt"
    selection = select_tests.select_for_files(["rpkbin/wave/web.py"])
    select_tests.write_github_output(out, selection)
    text = out.read_text(encoding="utf-8")
    assert "wave=true\n" in text
    assert "package=true\n" in text
    assert "mcucc=false\n" in text
    assert "any=true\n" in text
