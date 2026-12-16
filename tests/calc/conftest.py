"""Qt offscreen runtime guardrails for Calc tests.

Captures unexpected Qt Warning/Critical/Fatal log messages via
``qInstallMessageHandler`` and uncaught Python exceptions raised inside Qt
slots or virtual overrides via ``sys.excepthook``, failing the test when either
occurs.
"""

from __future__ import annotations

import os
import re
import sys
import traceback
from collections.abc import Iterator
from types import TracebackType

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# Explicit allowlist of known harmless Qt offscreen plugin notices (never wildcard `.*`).
QT_LOG_ALLOWLIST: tuple[re.Pattern[str], ...] = (
    re.compile(r"This plugin does not support propagateSizeHints\(\)"),
    re.compile(r"This plugin does not support raise\(\)"),
    re.compile(r"QFontDatabase: Cannot find font directory "),
)


class QtRuntimeGuard:
    """Per-test collector for unexpected Qt logs and uncaught slot exceptions."""

    def __init__(self, *, allowlist: tuple[re.Pattern[str], ...] = QT_LOG_ALLOWLIST) -> None:
        self.allowlist = allowlist
        self.qt_messages: list[tuple[str, str]] = []
        self.uncaught_exceptions: list[tuple[type[BaseException], BaseException, TracebackType | None]] = []

    def is_allowed_qt_message(self, message: str) -> bool:
        return any(pattern.search(message) for pattern in self.allowlist)

    def record_qt_message(self, level_name: str, message: str) -> None:
        if not self.is_allowed_qt_message(message):
            self.qt_messages.append((level_name, message))

    def record_exception(
        self,
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> None:
        self.uncaught_exceptions.append((exc_type, exc_value, exc_tb))

    def format_failures(self) -> list[str]:
        failures: list[str] = []
        for exc_type, exc_value, exc_tb in self.uncaught_exceptions:
            formatted = "".join(traceback.format_exception(exc_type, exc_value, exc_tb)).strip()
            failures.append(f"Uncaught Qt slot/callback exception:\n{formatted}")
        for level_name, message in self.qt_messages:
            failures.append(f"Unexpected Qt {level_name}: {message}")
        return failures


@pytest.fixture(autouse=True)
def qt_runtime_guard() -> Iterator[QtRuntimeGuard]:
    """Fail any Calc test that emits unexpected Qt warnings or uncaught slot exceptions."""
    guard = QtRuntimeGuard()
    try:
        from PySide6.QtCore import QtMsgType, qInstallMessageHandler
        from PySide6.QtWidgets import QApplication
    except ImportError:
        yield guard
        return

    fail_levels = {
        QtMsgType.QtWarningMsg: "WARNING",
        QtMsgType.QtCriticalMsg: "CRITICAL",
        QtMsgType.QtFatalMsg: "FATAL",
    }

    prev_handler = None

    def _message_handler(msg_type: QtMsgType, context: object, message: str) -> None:
        level_name = fail_levels.get(msg_type)
        if level_name is not None:
            guard.record_qt_message(level_name, message)

    prev_excepthook = sys.excepthook

    def _excepthook(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> None:
        guard.record_exception(exc_type, exc_value, exc_tb)

    prev_handler = qInstallMessageHandler(_message_handler)
    sys.excepthook = _excepthook
    try:
        yield guard
        app = QApplication.instance()
        if app is not None:
            app.processEvents()
    finally:
        qInstallMessageHandler(prev_handler)
        sys.excepthook = prev_excepthook

    failures = guard.format_failures()
    if failures:
        pytest.fail("\n\n".join(failures), pytrace=False)
