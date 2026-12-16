"""Unit tests for tools/ci/ruff_diff.py and tools/ci/check_baseline_ratchet.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path


def _load_tool(name: str):
    path = Path(__file__).resolve().parents[2] / "tools" / "ci" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ruff_diff = _load_tool("ruff_diff")
baseline_ratchet = _load_tool("check_baseline_ratchet")


def test_parse_changed_lines_handles_single_and_multi_line_hunks():
    diff = "\n".join([
        "diff --git a/rpkbin/foo.py b/rpkbin/foo.py",
        "--- a/rpkbin/foo.py",
        "+++ b/rpkbin/foo.py",
        "@@ -10,0 +11 @@",
        "+x = 1",
        "@@ -20,2 +21,3 @@",
        "+a = 1",
        "+b = 2",
        "+c = 3",
        "@@ -30,2 +33,0 @@",
        "-deleted = True",
    ])
    parsed = ruff_diff.parse_changed_lines(diff)
    assert parsed == {"rpkbin/foo.py": {11, 21, 22, 23}}


def test_filter_new_violations_freezes_untouched_legacy_and_catches_new(tmp_path):
    diags = [
        {
            "filename": str(tmp_path / "rpkbin" / "legacy.py"),
            "code": "C901",
            "message": "too complex",
            "location": {"row": 5, "column": 5},
            "end_location": {"row": 5, "column": 12},
        },
        {
            "filename": str(tmp_path / "rpkbin" / "legacy.py"),
            "code": "BLE001",
            "message": "blind except",
            "location": {"row": 42, "column": 1},
            "end_location": {"row": 42, "column": 17},
        },
        {
            "filename": str(tmp_path / "rpkbin" / "brand_new.py"),
            "code": "S110",
            "message": "try-except-pass",
            "location": {"row": 3, "column": 1},
            "end_location": {"row": 4, "column": 9},
        },
    ]
    new_v, frozen = ruff_diff.filter_new_violations(
        diags,
        repo_root=tmp_path,
        changed_lines={"rpkbin/legacy.py": {42}},
        untracked_files={"rpkbin/brand_new.py"},
    )
    assert frozen == 1
    assert [v["code"] for v in new_v] == ["BLE001", "S110"]


def test_baseline_ratchet_allows_shrink_and_blocks_growth():
    base = json.dumps({"files": {"./rpkbin/a.py": [{"code": "e1"}, {"code": "e2"}]}})
    shrunk = json.dumps({"files": {"./rpkbin/a.py": [{"code": "e1"}]}})
    grown_same_file = json.dumps(
        {"files": {"./rpkbin/a.py": [{"code": "e1"}, {"code": "e2"}, {"code": "e3"}]}}
    )
    grown_new_file = json.dumps({
        "files": {
            "./rpkbin/a.py": [{"code": "e1"}],
            "./rpkbin/b.py": [{"code": "e1"}],
        }
    })

    ok_initial, _ = baseline_ratchet.check_baseline_ratchet(None, base)
    assert ok_initial

    ok_same, _ = baseline_ratchet.check_baseline_ratchet(base, base)
    assert ok_same

    ok_shrunk, msg_shrunk = baseline_ratchet.check_baseline_ratchet(base, shrunk)
    assert ok_shrunk and "-1" in msg_shrunk

    ok_grown, msg_grown = baseline_ratchet.check_baseline_ratchet(base, grown_same_file)
    assert not ok_grown and "./rpkbin/a.py: 2 -> 3" in msg_grown

    ok_shift, msg_shift = baseline_ratchet.check_baseline_ratchet(base, grown_new_file)
    assert not ok_shift and "./rpkbin/b.py: 0 -> 1" in msg_shift


def test_ruff_diff_bootstrap_detects_base_without_ratchet(monkeypatch, tmp_path):
    monkeypatch.setattr(ruff_diff, "_ref_exists", lambda root, ref: ref == "old_base")
    monkeypatch.setattr(
        ruff_diff,
        "_ref_has_path",
        lambda root, ref, rel: ref == "new_base" and rel == "tools/ci/ruff_diff.py",
    )
    assert ruff_diff.is_ratchet_bootstrap(tmp_path, base="old_base", head="HEAD") is True
    assert ruff_diff.is_ratchet_bootstrap(tmp_path, base="old_base", head=None) is False
    monkeypatch.setattr(ruff_diff, "_ref_exists", lambda root, ref: True)
    assert ruff_diff.is_ratchet_bootstrap(tmp_path, base="new_base", head="HEAD") is False
