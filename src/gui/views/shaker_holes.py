"""Ordered, labelled inventory tiles for individually taught holes, not a physical map."""

from __future__ import annotations

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QKeyEvent, QPainter, QPalette, QPen
from PySide6.QtWidgets import QListView, QStyle, QStyledItemDelegate, QStyleOptionViewItem

from .rack_top_view import RackTopView


class _HoleTile(QStyledItemDelegate):
    def sizeHint(  # noqa: N802
        self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> QSize:
        height = option.fontMetrics.height()
        return QSize(max(148, 52 + 6 * height), max(68, 28 + 2 * height))

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(option.rect).adjusted(4, 4, -4, -4)
        colors = option.palette
        border = colors.color(QPalette.ColorRole.Mid)
        text = colors.color(QPalette.ColorRole.Text)
        accent = colors.color(QPalette.ColorRole.Highlight)
        active = option.state & (QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_HasFocus)
        painter.setPen(QPen(accent if active else border, 1.5 if active else 1))
        painter.setBrush(colors.color(QPalette.ColorRole.AlternateBase))
        painter.drawRoundedRect(rect, 8, 8)
        value = index.data(Qt.ItemDataRole.UserRole)
        RackTopView.paint_hole(
            painter,
            QPointF(rect.left() + 24, rect.center().y()),
            12,
            value,
            border,
            colors.color(QPalette.ColorRole.Base),
            accent,
            text,
        )
        label = index.data(Qt.ItemDataRole.DisplayRole)
        status = "待核对" if value is None else ("有管" if value else "空孔")
        line = option.fontMetrics.height() + 2
        area = QRectF(rect.left() + 46, rect.center().y() - line, rect.width() - 52, line)
        painter.setPen(text)
        painter.drawText(
            area,
            Qt.AlignmentFlag.AlignVCenter,
            option.fontMetrics.elidedText(label, Qt.TextElideMode.ElideRight, int(area.width())),
        )
        painter.setPen(colors.color(QPalette.ColorRole.PlaceholderText))
        painter.drawText(
            area.translated(0, line),
            Qt.AlignmentFlag.AlignVCenter,
            f"{index.row() + 1:02d} · {status}",
        )
        painter.restore()


class ShakerHoleView(QListView):
    def __init__(self) -> None:
        super().__init__()
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setMovement(QListView.Movement.Static)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setSelectionMode(QListView.SelectionMode.SingleSelection)
        self.setMouseTracking(True)
        self.setUniformItemSizes(True)
        self.setItemDelegate(_HoleTile(self))
        self.setFrameShape(QListView.Shape.NoFrame)
        self.setAccessibleName("振荡仪孔位，按自动选孔顺序排列")
        self.setAccessibleDescription("方向键选择孔位，空格切换库存。")

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Space and self.currentIndex().isValid():
            if not event.isAutoRepeat():
                self.clicked.emit(self.currentIndex())
            event.accept()
            return
        super().keyPressEvent(event)
