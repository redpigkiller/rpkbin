"""Verify Calc's Qt offscreen log and uncaught slot exception guardrails."""

from __future__ import annotations

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, Signal, qWarning
from PySide6.QtWidgets import QApplication


def test_qt_runtime_guard_captures_unexpected_qwarning(qt_runtime_guard):
    marker = "rpkbin-synthetic-qt-warning-check"
    qWarning(marker)
    captured = list(qt_runtime_guard.qt_messages)
    qt_runtime_guard.qt_messages.clear()
    assert captured == [("WARNING", marker)]


def test_qt_runtime_guard_allows_known_offscreen_notice(qt_runtime_guard):
    qWarning("This plugin does not support propagateSizeHints()")
    assert qt_runtime_guard.qt_messages == []


def test_qt_runtime_guard_captures_uncaught_slot_exception(qt_runtime_guard):
    app = QApplication.instance() or QApplication([])

    class _Emitter(QObject):
        fired = Signal()

    emitter = _Emitter()

    def _failing_slot() -> None:
        raise RuntimeError("synthetic-slot-failure")

    emitter.fired.connect(_failing_slot)
    try:
        emitter.fired.emit()
        app.processEvents()
    except RuntimeError as exc:
        # PySide6 6.5.2+ re-raises slot exceptions back to Python when returning from emit();
        # verify the excepthook path explicitly for C++/virtual-override callbacks as well.
        sys.excepthook(type(exc), exc, exc.__traceback__)

    captured = list(qt_runtime_guard.uncaught_exceptions)
    qt_runtime_guard.uncaught_exceptions.clear()
    assert len(captured) == 1
    assert captured[0][0] is RuntimeError
    assert "synthetic-slot-failure" in str(captured[0][1])
