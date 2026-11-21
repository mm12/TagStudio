# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations


from pathlib import Path
from typing import override

import structlog
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QGuiApplication, QMouseEvent
from PySide6.QtWidgets import QLabel, QWidget

from tagstudio.core.utils.types import unwrap
from tagstudio.qt.utils.file_opener import FileOpenerHelper

logger = structlog.get_logger(__name__)


class FileOpenerLabel(QLabel):
    def __init__(self, parent: QWidget | None = None) -> None:
        """Initialize the FileOpenerLabel.

        Args:
            parent (QWidget, optional): The parent widget. Defaults to None.
        """
        self.filepath: Path | None = None
        self._press_pos: QPoint | None = None

        super().__init__(parent)

    def set_file_path(self, filepath: Path) -> None:
        """Set the filepath to open.

        Args:
            filepath (Path): The path to the file to open.
        """
        self.filepath = filepath

    @override
    def mousePressEvent(self, ev: QMouseEvent) -> None:
        """Track press position and allow native label selection behavior."""
        if ev.button() == Qt.MouseButton.LeftButton:
            self._press_pos = ev.pos()
        super().mousePressEvent(ev)

    @override
    def mouseReleaseEvent(self, ev: QMouseEvent) -> None:
        """Handle mouse release events.

        On a left click without dragging, open the file in the default file explorer.
        On a right click, show a context menu.

        Args:
            ev (QMouseEvent): The mouse release event.
        """
        super().mouseReleaseEvent(ev)

        if ev.button() == Qt.MouseButton.LeftButton:
            moved = False
            if self._press_pos is not None:
                moved = (
                    (ev.pos() - self._press_pos).manhattanLength()
                    > QGuiApplication.styleHints().startDragDistance()
                )

            if not moved and not self.hasSelectedText() and self.filepath is not None:
                opener = FileOpenerHelper(unwrap(self.filepath))
                opener.open_explorer()
        elif ev.button() == Qt.MouseButton.RightButton:
            # Show context menu
            pass

        self._press_pos = None
