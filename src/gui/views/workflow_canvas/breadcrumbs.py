"""A single-row, keyboard-accessible path above the workflow canvas."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, Signal
from PySide6.QtGui import QAction, QHideEvent, QKeySequence, QResizeEvent, QShowEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QHBoxLayout,
    QLabel,
    QMenu,
    QSizePolicy,
    QToolButton,
    QWidget,
)

from ...shortcuts import WORKFLOW_UP
from ...toolbars import TOOL_BUTTON_HIT_SIZE


class _PathButton(QToolButton):
    def sizeHint(self) -> QSize:  # noqa: N802
        # Some desktop styles reserve two extra full-width glyphs on a tool
        # button. Keep the padding proportional to the path, not the font size.
        size = super().sizeHint()
        text_width = self.fontMetrics().size(Qt.TextFlag.TextShowMnemonic, self.text()).width()
        size.setWidth(min(size.width(), text_width + 16))
        return size


def _button(text: str) -> QToolButton:
    button = _PathButton()
    button.setObjectName("workflowBreadcrumb")
    button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
    button.setAutoRaise(True)
    button.setText(text)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    button.setMinimumSize(TOOL_BUTTON_HIT_SIZE, TOOL_BUTTON_HIT_SIZE)
    button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    return button


def _separator() -> QLabel:
    label = QLabel("›")
    label.setObjectName("workflowPathSeparator")
    label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    label.setMinimumWidth(12)
    label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
    return label


def _literal(text: str) -> str:
    # A user-supplied '&' must not create a Qt mnemonic.
    return text.replace("&", "&&")


class WorkflowBreadcrumb(QWidget):
    """Show the root and current location even when intermediate links overflow."""

    level_requested = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(0)
        self._labels: tuple[str, ...] = ()
        self._links: list[tuple[QToolButton, QLabel]] = []
        self._levels = QButtonGroup(self)
        self._levels.idClicked.connect(self.level_requested)
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(0)

        self.back_action = QAction(WORKFLOW_UP.label, self)
        self.back_action.setShortcut(QKeySequence(WORKFLOW_UP.default_sequence))
        self.back_action.setAutoRepeat(False)
        self.back_action.setEnabled(False)
        self.addAction(self.back_action)
        self.back_button = _button("←")
        self.back_button.setAccessibleName(WORKFLOW_UP.label)
        self.back_button.clicked.connect(self.back_action.trigger)
        self.back_action.changed.connect(self._update_back_tooltip)
        self._update_back_tooltip()
        self.root_button = _button("主流程")
        self.root_button.setToolTip("返回主流程")
        self._levels.addButton(self.root_button, 0)
        self._root_separator = _separator()
        self.overflow_button = _button("…")
        self.overflow_button.clicked.connect(self._open_overflow)
        self._overflow_separator = _separator()
        self.menu = QMenu(self)
        self.menu.setObjectName("workflowPathMenu")
        self.menu.triggered.connect(self._choose_hidden)
        self.menu.setToolTipsVisible(True)
        self.current = QLabel()
        self.current.setObjectName("workflowPathCurrent")
        self.current.setIndent(8)
        self.current.setTextFormat(Qt.TextFormat.PlainText)
        self.current.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        for widget in (
            self.back_button,
            self.root_button,
            self._root_separator,
            self.overflow_button,
            self._overflow_separator,
            self.current,
        ):
            self._row.addWidget(widget)
        self._row.setStretch(self._row.count() - 1, 1)
        self._hidden_count = 0
        self.hide()

    def _update_back_tooltip(self) -> None:
        shortcut = self.back_action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
        self.back_button.setToolTip(f"{WORKFLOW_UP.label} ({shortcut})")

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802
        super().showEvent(event)
        self.back_action.setEnabled(bool(self._labels))

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802
        self.menu.close()
        self.back_action.setEnabled(False)
        super().hideEvent(event)

    def set_path(self, labels: tuple[str, ...]) -> None:
        """Labels exclude the root; their indices are visual levels, not ID offsets."""
        if self._labels == labels:
            return
        self.menu.close()
        self._labels = labels
        if not labels:
            self.hide()
            return
        while len(self._links) < len(labels) - 1:
            link, separator = _button(""), _separator()
            self._row.insertWidget(self._row.count() - 1, link)
            self._row.insertWidget(self._row.count() - 1, separator)
            self._links.append((link, separator))
            self._levels.addButton(link, len(self._links))
        for level, (link, separator) in enumerate(self._links, 1):
            if level >= len(labels):
                link.hide()
                separator.hide()
                continue
            label = labels[level - 1]
            link.setText(_literal(label))
            link.setAccessibleName(f"返回第 {level} 层：{label}")
            link.setToolTip(f"返回：{label}")
        path = " › ".join(("主流程", *labels))
        self.current.setAccessibleName(f"当前位置：{labels[-1]}")
        self.current.setToolTip(f"主流程下 {len(labels)} 层：{path}")
        self.setAccessibleName(f"流程路径：{path}")
        self.show()
        self._reflow()

    def _open_overflow(self) -> None:
        self.menu.clear()
        for level, label in enumerate(self._labels[: self._hidden_count], 1):
            display = self.menu.fontMetrics().elidedText(label, Qt.TextElideMode.ElideMiddle, 280)
            action = QAction(f"{level}  ·  {_literal(display)}", self.menu)
            action.setToolTip(f"返回：{label}")
            action.setData(level)
            self.menu.addAction(action)
        self.menu.popup(self.overflow_button.mapToGlobal(QPoint(0, self.overflow_button.height())))

    def _choose_hidden(self, action: QAction) -> None:
        self.level_requested.emit(action.data())

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._reflow()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._reflow()

    def _reflow(self) -> None:
        if not self._labels:
            return

        def width(widget: QWidget) -> int:
            return max(widget.sizeHint().width(), widget.minimumWidth())

        available = self.width() - sum(
            width(widget) for widget in (self.back_button, self.root_button, self._root_separator)
        )
        links = self._links[: len(self._labels) - 1]
        widths = [width(link) + width(separator) for link, separator in links]
        metrics = self.current.fontMetrics()
        title = self._labels[-1]
        margin = self.current.indent() + 4
        required = metrics.horizontalAdvance(title) + margin
        remaining = available - sum(widths)
        hidden = 0
        self.overflow_button.setText("…")
        if links and remaining < required:
            remaining -= width(self.overflow_button) + width(self._overflow_separator)
            for link_width in widths:
                remaining += link_width
                hidden += 1
                if remaining >= required:
                    break
        # On very narrow screens the parent is still in the menu (or the root).
        # Reserve enough space for the current location before showing a second way back.
        compact = remaining < min(required, metrics.horizontalAdvance("名…") + margin)
        self.back_button.setVisible(not compact)
        if compact:
            remaining += width(self.back_button)
        if hidden > 1:
            bare = width(self.overflow_button)
            self.overflow_button.setText(f"… {hidden} 层")
            extra = width(self.overflow_button) - bare
            if remaining - extra >= required:
                remaining -= extra
            else:
                self.overflow_button.setText("…")
        if self._hidden_count != hidden:
            self.menu.close()
        self._hidden_count = hidden
        for index, (link, separator) in enumerate(links):
            link.setVisible(index >= hidden)
            separator.setVisible(index >= hidden)
        self.overflow_button.setVisible(hidden > 0)
        self._overflow_separator.setVisible(hidden > 0)
        hint = f"查看隐藏的 {hidden} 个上级"
        self.overflow_button.setToolTip(hint)
        self.overflow_button.setAccessibleName(hint)
        self.current.setText(
            metrics.elidedText(title, Qt.TextElideMode.ElideMiddle, max(0, remaining - margin))
        )
