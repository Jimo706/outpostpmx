# widgets/link_text_edit.py
# #160, 261124
"""
QTextEdit subclass providing clickable HTTP and HTTPS URLs
within plain-text messages.

Link formatting is presentation-only and does not modify
the underlying document.

Link activation is controlled by the calling application.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from PySide6 import QtCore, QtGui, QtWidgets


class LinkTextEdit(QtWidgets.QTextEdit):
    """
    Plain-text editor with optional clickable URL support.

    Responsibilities:
    - Detect HTTP and HTTPS URLs.
    - Visually identify recognized URLs.
    - Provide mouse-hover feedback.
    - Emit a signal when a URL is clicked.
    - Preserve the original document contents.
    """

    link_clicked = QtCore.Signal(str)

    # Match HTTP/HTTPS URLs up to whitespace or common delimiters.
    _URL_PATTERN = re.compile(
        r"""https?://[^\s<>"']+""",
        re.IGNORECASE,
    )

    def __init__(self, parent=None) -> None:
        super().__init__(parent)

        self._links_enabled = False

        # Each entry contains:
        # (start position, end position, URL)
        self._links: list[tuple[int, int, str]] = []

        self._pressed_url = ""
        self._press_position = QtCore.QPoint()
        self._dragged = False

        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)

        self.textChanged.connect(self._refresh_links)

    # --------------------------------------------------
    # Public interface
    # --------------------------------------------------

    def set_links_enabled(self, enabled: bool) -> None:
        """Enable or disable URL recognition and activation."""

        self._links_enabled = bool(enabled)
        self._pressed_url = ""
        self._dragged = False

        self.viewport().unsetCursor()
        self.viewport().setToolTip("")
        self._refresh_links()

    def links_enabled(self) -> bool:
        """Return the current link-handling state."""

        return self._links_enabled

    # --------------------------------------------------
    # URL recognition
    # --------------------------------------------------

    @staticmethod
    def _trim_url(url: str) -> str:
        """
        Remove common trailing sentence punctuation.

        Preserve balanced parentheses, brackets, and braces
        that may legitimately be part of a URL.
        """

        while url:
            last = url[-1]

            if last in ".,;:!?":
                url = url[:-1]
                continue

            pairs = {
                ")": "(",
                "]": "[",
                "}": "{",
            }

            if last in pairs:
                opening = pairs[last]

                if url.count(last) > url.count(opening):
                    url = url[:-1]
                    continue

            break

        return url

    @staticmethod
    def _is_valid_url(url: str) -> bool:
        """Perform basic HTTP/HTTPS URL validation."""

        try:
            parsed = urlsplit(url)

            if parsed.scheme.lower() not in ("http", "https"):
                return False

            if not parsed.hostname:
                return False

            if any(
                c.isspace() or ord(c) < 32 or ord(c) == 127
                for c in url
            ):
                return False

            # Validate an explicitly supplied port number.
            _ = parsed.port

            return True

        except ValueError:
            return False

    @staticmethod
    def _qt_position(text: str, position: int) -> int:
        """
        Convert a Python string offset to a Qt document offset.

        Qt uses UTF-16 code units for document positions.
        """

        return len(text[:position].encode("utf-16-le")) // 2

    def _refresh_links(self) -> None:
        """
        Rebuild recognized URLs and their visual formatting.

        ExtraSelection formatting does not modify the
        underlying QTextDocument.
        """

        self._links.clear()
        selections = []

        if not self._links_enabled:
            self.setExtraSelections(selections)
            return

        text = self.toPlainText()

        for match in self._URL_PATTERN.finditer(text):

            url = self._trim_url(match.group())

            if not self._is_valid_url(url):
                continue

            start = self._qt_position(text, match.start())
            end = self._qt_position(
                text,
                match.start() + len(url),
            )

            self._links.append((start, end, url))

            cursor = QtGui.QTextCursor(self.document())
            cursor.setPosition(start)
            cursor.setPosition(
                end,
                QtGui.QTextCursor.MoveMode.KeepAnchor,
            )

            selection = QtWidgets.QTextEdit.ExtraSelection()
            selection.cursor = cursor

            selection.format.setForeground(
                self.palette().color(
                    QtGui.QPalette.ColorRole.Link
                )
            )

            selection.format.setFontUnderline(True)

            selections.append(selection)

        self.setExtraSelections(selections)

    # --------------------------------------------------
    # Mouse position handling
    # --------------------------------------------------

    def _url_at(self, pos: QtCore.QPoint) -> str:
        """Return the URL located at the mouse position."""

        # these 2 lines make the function usable only for READONLY forms
        # if not self._links_enabled or not self.isReadOnly():
        #    return ""

        # #160, 261125: Recognize URLs in editable modes.
        if not self._links_enabled:
            return ""

        layout = self.document().documentLayout()

        # Convert viewport coordinates to document coordinates.
        document_pos = QtCore.QPointF(
            pos.x() + self.horizontalScrollBar().value(),
            pos.y() + self.verticalScrollBar().value(),
        )

        position = layout.hitTest(
            document_pos,
            QtCore.Qt.HitTestAccuracy.ExactHit,
        )

        if position < 0:
            return ""

        for start, end, url in self._links:
            if start <= position < end:
                return url

        return ""

    def _can_activate_link(
        self,
        modifiers: QtCore.Qt.KeyboardModifier,
    ) -> bool:
        """
        #160, 261125
        Determine whether URL activation is permitted.

        Read-only mode: Normal left-click.
        Editable mode: Ctrl+Click.

            Essentially, centralizes our activation rules. We can use it 
            from the mouse-move, mouse-press, and mouse-release events 
            without duplicating the logic.
        """

        if not self._links_enabled:
            return False

        if self.isReadOnly():
            return True

        return bool(
            modifiers & QtCore.Qt.KeyboardModifier.ControlModifier
        )

    def _update_link_hover(
        self,
        pos: QtCore.QPoint,
        modifiers: QtCore.Qt.KeyboardModifier,
    ) -> None:
        """
        #160, 261125
        Update mouse cursor and tooltip based on the URL
        under the mouse and the current keyboard modifiers.

            Essemtially, centralizes our visual feedback. We can call it 
            whenever the mouse moves or the Ctrl key changes state.
        """

        url = self._url_at(pos)

        if url and self._can_activate_link(modifiers):
            self.viewport().setCursor(
                QtCore.Qt.CursorShape.PointingHandCursor
            )
        else:
            self.viewport().unsetCursor()

        # Provide activation instructions in editable modes.
        tooltip = ""

        if url and not self.isReadOnly():
            tooltip = "Ctrl+Click to follow link"

        if self.viewport().toolTip() != tooltip:
            self.viewport().setToolTip(tooltip)


    # --------------------------------------------------
    # Mouse events
    # --------------------------------------------------

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        """
        Provide hover feedback and detect text selection.

        Ensures
        | Mouse position        | VIEW          | Editable              |
        |-----------------------|---------------|-----------------------|
        | Ordinary text         | Normal cursor | Normal cursor         |
        | URL                   | Pointing hand | Normal editing cursor |
        | URL with Ctrl pressed | Pointing hand | Pointing hand         |
        """

        super().mouseMoveEvent(event)

        pos = event.position().toPoint()

        if self._pressed_url:
            distance = (
                pos - self._press_position
            ).manhattanLength()

            if distance >= QtWidgets.QApplication.startDragDistance():
                self._dragged = True

        # #160, 261125: Modifier-aware hover feedback.
        self._update_link_hover(pos, event.modifiers())


    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        """
        Remember a possible URL activation.

        When composing a message, a normal left-click on a URL will not populate 
        _pressed_url. Instead, the existing QTextEdit mouse handler will process 
        the click normally, allowing the operator to position the editing cursor 
        anywhere within the URL.

        """

        self._pressed_url = ""
        self._dragged = False

        # #160, 261125: Check activation rules at mouse press.
        if (
            event.button() == QtCore.Qt.MouseButton.LeftButton
            and self._can_activate_link(event.modifiers())
        ):
            self._press_position = event.position().toPoint()
            self._pressed_url = self._url_at(
                self._press_position
            )

        super().mousePressEvent(event)


    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        """Activate a URL after a deliberate mouse click."""

        super().mouseReleaseEvent(event)

        # #160, 261125: Check activation rules at mouse release.
        if (
            event.button() == QtCore.Qt.MouseButton.LeftButton
            and self._can_activate_link(event.modifiers())
            and self._pressed_url
            and not self._dragged
            and not self.textCursor().hasSelection()
        ):
            url = self._url_at(event.position().toPoint())

            if url and url == self._pressed_url:
                self._pressed_url = ""
                self._dragged = False
                self.link_clicked.emit(url)
                return

        self._pressed_url = ""
        self._dragged = False


    # --------------------------------------------------
    # Keyboard events
    # --------------------------------------------------

    def _refresh_hover_from_cursor(self) -> None:
        """
        #160, 261125
        Refresh hover feedback using the current mouse
        position and keyboard modifiers.
        """

        pos = self.viewport().mapFromGlobal(
            QtGui.QCursor.pos()
        )

        if self.viewport().rect().contains(pos):
            self._update_link_hover(
                pos,
                QtWidgets.QApplication.keyboardModifiers(),
            )
        else:
            self.viewport().unsetCursor()
            self.viewport().setToolTip("")

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        """Refresh URL hover feedback when Ctrl is pressed."""

        super().keyPressEvent(event)

        if event.key() == QtCore.Qt.Key.Key_Control:
            self._refresh_hover_from_cursor()

    def keyReleaseEvent(self, event: QtGui.QKeyEvent) -> None:
        """Refresh URL hover feedback when Ctrl is released."""

        super().keyReleaseEvent(event)

        if event.key() == QtCore.Qt.Key.Key_Control:
            self._refresh_hover_from_cursor()

    def focusOutEvent(self, event: QtGui.QFocusEvent) -> None:
        """Reset pending URL activation when focus is lost."""

        self._pressed_url = ""
        self._dragged = False

        self.viewport().unsetCursor()
        self.viewport().setToolTip("")

        super().focusOutEvent(event)
            