import re
from pathlib import Path

_REPO_ROOT = Path(__file__).parents[2]
_WEB_ROOTS = (
    _REPO_ROOT / "rpkbin" / "wave",
    _REPO_ROOT / "rpkbin" / "app" / "isasim_gui",
)

_UNSUPPORTED_ESR_102 = re.compile(
    r":has\s*\(|"
    r"<[a-zA-Z][^>]*\s+popover(?:\s*=|\s|>|/)|"
    r":popover-open\b|"
    r"\b(?:popovertarget(?:action)?|showPopover|hidePopover|togglePopover)\b|"
    r"\b(?:anchor-name|anchor-scope|position-anchor|position-area|view-transition[\w-]*|"
    r"startViewTransition|subgrid|backdrop-filter)\b|"
    r"\b(?:toSorted|toReversed|toSpliced|findLast|findLastIndex|Object\.groupBy|color-mix)\s*\(|"
    r"@(?:starting-style|scope|position-try|container)\b",
    re.I,
)

# Calling .select() on an input overwrites the Linux X11 PRIMARY middle-click selection buffer.
# Prefer focus() + setSelectionRange(len, len); explicit copy fallbacks must declare x11-allow-select.
_INPUT_SELECT_CALL = re.compile(r"\.select\s*\(\s*\)")


def _collect_web_assets() -> list[Path]:
    assets: list[Path] = []
    for root in _WEB_ROOTS:
        assets.extend(
            sorted(
                asset
                for asset in root.rglob("*")
                if asset.suffix in {".css", ".html", ".js"}
            )
        )
    return assets


def test_frontend_avoids_syntax_unsupported_by_firefox_esr_102():
    assets = _collect_web_assets()
    assert _REPO_ROOT / "rpkbin" / "wave" / "charts.js" in assets
    assert _REPO_ROOT / "rpkbin" / "wave" / "static" / "index.html" in assets
    assert _REPO_ROOT / "rpkbin" / "app" / "isasim_gui" / "static" / "index.html" in assets

    violations: list[str] = []
    for asset in assets:
        rel = asset.relative_to(_REPO_ROOT).as_posix()
        for line_no, source in enumerate(asset.read_text(encoding="utf-8").splitlines(), 1):
            if match := _UNSUPPORTED_ESR_102.search(source):
                violations.append(f"{rel}:{line_no}: {match[0]}")
    assert not violations, "\n".join(violations)


def test_frontend_avoids_x11_clobbering_input_select():
    assets = [a for a in _collect_web_assets() if a.suffix in {".html", ".js"}]
    violations: list[str] = []
    for asset in assets:
        rel = asset.relative_to(_REPO_ROOT).as_posix()
        for line_no, source in enumerate(asset.read_text(encoding="utf-8").splitlines(), 1):
            if _INPUT_SELECT_CALL.search(source) and "x11-allow-select:" not in source:
                violations.append(f"{rel}:{line_no}: {source.strip()}")
    assert not violations, (
        "Avoid calling .select() on inputs (clobbers Linux X11 PRIMARY selection); "
        "use setSelectionRange(len, len) or mark intentional copy fallbacks with "
        "`/* x11-allow-select: <reason> */`:\n" + "\n".join(violations)
    )
