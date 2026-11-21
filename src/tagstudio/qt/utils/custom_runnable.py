# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations


from collections.abc import Callable
from typing import override

from PySide6.QtCore import QObject, QRunnable, Signal


import traceback


class CustomRunnable(QRunnable, QObject):  # pyright: ignore[reportUnsafeMultipleInheritance]
    done = Signal()
    error = Signal(object)

    def __init__(self, function: Callable[..., None]) -> None:
        QRunnable.__init__(self)
        QObject.__init__(self)
        self.setAutoDelete(False)
        self.function = function

    @override
    def run(self):
        try:
            self.function()
        except Exception as exc:
            traceback.print_exc()
            self.error.emit(exc)
        finally:
            self.done.emit()
            self.deleteLater()
