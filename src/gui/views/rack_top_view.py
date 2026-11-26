"""Interactive, rack-local plan view of a rectangular tube rack."""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil, floor

from PySide6.QtCore import (
    QAbstractTableModel,
    QEvent,
    QPointF,
    QRectF,
    Qt,
    Signal,
    QVariantAnimation,
)
from PySide6.QtGui import (
    QColor,
    QHelpEvent,
    QKeyEvent,
    QMouseEvent,
    QPaintEvent,
    QPainter,
    QPalette,
    QPen,
)
from PySide6.QtWidgets import QScrollArea, QToolTip, QWidget


@dataclass(frozen=True)
class FaceLayout:
    plate: QRectF
    dx: float
    dy: float
    radius: float

    def center(self, row: int, column: int) -> QPointF:
        return QPointF(
            self.plate.left() + 34 + (column + 0.5) * self.dx,
            self.plate.top() + 27 + (row + 0.5) * self.dy,
        )


class RackTopView(QWidget):
    """One painted surface, even for a 100 × 100 rack. Only holes accept clicks."""

    hole_requested = Signal(int, int)
    hover_label = Signal(str)
    DEFAULT_PITCH_PX = 48.0

    def __init__(self, model: QAbstractTableModel, scroll: QScrollArea) -> None:
        super().__init__()
        self.model = model
        self.scroll_area = scroll
        self.current = (0, 0)
        self._aspect = 1.0
        self.hovered: tuple[int, int] | None = None
        self.setMouseTracking(True)
        self._halo = QVariantAnimation(self)
        self._halo.setDuration(140)
        self._halo.setStartValue(0.0)
        self._halo.setEndValue(1.0)
        self._halo.valueChanged.connect(self._refresh_halo)
        self._pitch_px: float | None = self.DEFAULT_PITCH_PX
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName("试管架俯视图")
        self.setAccessibleDescription("A1 在左上角。方向键选择孔位，空格切换库存。")
        model.modelReset.connect(self._reset)
        model.dataChanged.connect(self.update)
        scroll.setWidgetResizable(True)
        scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        scroll.setWidget(self)

    def set_pitch(self, row_mm: float, column_mm: float) -> None:
        # Schematic: keep radically different pitches legible without huge canvases.
        self._aspect = min(3.0, max(1 / 3, column_mm / row_mm))

    def _steps(self) -> tuple[float, float]:
        return max(1.0, self._aspect), max(1.0, 1 / self._aspect)

    def _reset(self) -> None:
        self.current = (0, 0)
        self._resize_canvas()
        self.scroll_area.ensureVisible(0, 0)

    def fit_window(self) -> None:
        self._pitch_px = None
        self._resize_canvas()

    def zoom(self, factor: float) -> None:
        sx, _ = self._steps()
        self._set_pitch_px(max(1.0, min(144.0, self.face_layout().dx / sx * factor)))

    def restore_default_zoom(self) -> None:
        self._set_pitch_px(self.DEFAULT_PITCH_PX)

    def _set_pitch_px(self, pitch: float) -> None:
        self._pitch_px = pitch
        self._resize_canvas()
        center = self.face_layout().center(*self.current)
        self.scroll_area.ensureVisible(round(center.x()), round(center.y()))

    def _resize_canvas(self) -> None:
        self._set_hover(None)
        sx, sy = self._steps()
        pitch = self._pitch_px or 0
        self.setMinimumSize(
            ceil(60 + self.model.columnCount() * pitch * sx),
            ceil(52 + self.model.rowCount() * pitch * sy),
        )
        self.update()

    def face_layout(self) -> FaceLayout:
        sx, sy = self._steps()
        cols, rows = max(1, self.model.columnCount()), max(1, self.model.rowCount())
        scale = self._pitch_px or max(
            0.01, min((self.width() - 60) / (cols * sx), (self.height() - 52) / (rows * sy))
        )
        dx, dy = scale * sx, scale * sy
        w, h = 44 + cols * dx, 36 + rows * dy
        return FaceLayout(
            QRectF((self.width() - w) / 2, (self.height() - h) / 2, w, h), dx, dy, scale * 0.33
        )

    def _hole_at(self, point: QPointF) -> tuple[int, int] | None:
        layout = self.face_layout()
        origin = layout.center(0, 0)
        row = floor((point.y() - origin.y()) / layout.dy + 0.5)
        col = floor((point.x() - origin.x()) / layout.dx + 0.5)
        if self.model.hasIndex(row, col):
            offset = point - layout.center(row, col)
            if QPointF.dotProduct(offset, offset) <= (layout.radius + 2) ** 2:
                return row, col
        return None

    def _refresh_halo(self) -> None:
        if self.hovered is not None:
            layout = self.face_layout()
            center = layout.center(*self.hovered)
            r = layout.radius + 7
            self.update(QRectF(center.x() - r, center.y() - r, 2 * r, 2 * r).toAlignedRect())

    def _set_hover(self, hole: tuple[int, int] | None) -> None:
        if hole == self.hovered:
            return
        self._halo.stop()
        self.hovered = hole
        label = ""
        if hole is not None:
            label = self.model.index(*hole).data(Qt.ItemDataRole.ToolTipRole)
            self._halo.start()
        self.hover_label.emit(label)
        self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self._set_hover(self._hole_at(event.position()))
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: QEvent) -> None:  # noqa: N802
        self._set_hover(None)
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        hole = self._hole_at(event.position())
        if event.button() == Qt.MouseButton.LeftButton and hole is not None:
            self.current = hole
            self.hole_requested.emit(*hole)
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def event(self, event: QEvent) -> bool:
        if isinstance(event, QHelpEvent) and event.type() == QEvent.Type.ToolTip:
            hole = self._hole_at(QPointF(event.pos()))
            if hole is not None:
                idx = self.model.index(*hole)
                QToolTip.showText(
                    event.globalPos(),
                    f"{idx.data(Qt.ItemDataRole.ToolTipRole)} · {idx.data()}",
                    self,
                )
            else:
                QToolTip.hideText()
            return True
        return super().event(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        row, col = self.current
        moves = {
            Qt.Key.Key_Left: (0, -1),
            Qt.Key.Key_Right: (0, 1),
            Qt.Key.Key_Up: (-1, 0),
            Qt.Key.Key_Down: (1, 0),
        }
        if event.key() == Qt.Key.Key_Space and self.model.hasIndex(row, col):
            if not event.isAutoRepeat():
                self.hole_requested.emit(row, col)
        elif event.key() in moves:
            dr, dc = moves[Qt.Key(event.key())]
            if self.model.hasIndex(row + dr, col + dc):
                self.current = (row + dr, col + dc)
                center = self.face_layout().center(*self.current)
                self.scroll_area.ensureVisible(round(center.x()), round(center.y()))
                self.update()
        else:
            super().keyPressEvent(event)
            return
        event.accept()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        rows, columns = self.model.rowCount(), self.model.columnCount()
        if not rows or not columns:
            return
        layout = self.face_layout()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        palette = self.palette()
        border = palette.color(QPalette.ColorRole.Mid)
        text = palette.color(QPalette.ColorRole.Text)
        base = palette.color(QPalette.ColorRole.Base)
        accent = palette.color(QPalette.ColorRole.Highlight)
        painter.setPen(QPen(border, 1.5))
        painter.setBrush(palette.color(QPalette.ColorRole.AlternateBase))
        painter.drawRoundedRect(layout.plate, 14, 14)
        if self.hovered is not None:
            target = layout.center(*self.hovered)
            tint = QColor(accent)
            tint.setAlpha(36)
            band = min(layout.dx, layout.dy) * 0.8
            painter.fillRect(
                QRectF(
                    layout.plate.left() + 2, target.y() - band / 2, layout.plate.width() - 4, band
                ),
                tint,
            )
            painter.fillRect(
                QRectF(
                    target.x() - band / 2, layout.plate.top() + 2, band, layout.plate.height() - 4
                ),
                tint,
            )
        # Clip iteration to the damaged/visible portion, not the full inventory.
        origin = layout.center(0, 0)
        clip = QRectF(event.rect())
        cols = range(
            max(0, floor((clip.left() - origin.x()) / layout.dx)),
            min(columns, ceil((clip.right() - origin.x()) / layout.dx) + 1),
        )
        visible_rows = range(
            max(0, floor((clip.top() - origin.y()) / layout.dy)),
            min(rows, ceil((clip.bottom() - origin.y()) / layout.dy) + 1),
        )
        align = Qt.AlignmentFlag.AlignCenter
        for col in cols:
            x = layout.center(0, col).x()
            painter.setPen(text)
            painter.drawText(
                QRectF(x - layout.dx / 2, layout.plate.top() + 4, layout.dx, 24),
                align,
                str(col + 1),
            )
        for row in visible_rows:
            y = layout.center(row, 0).y()
            painter.setPen(text)
            painter.drawText(
                QRectF(layout.plate.left() + 3, y - 12, 31, 24),
                align,
                str(self.model.headerData(row, Qt.Orientation.Vertical)),
            )
            for col in cols:
                center = layout.center(row, col)
                value = self.model.index(row, col).data(Qt.ItemDataRole.UserRole)
                self._paint_hole(painter, center, layout.radius, value, border, base, accent, text)
                if self.hovered == (row, col) or (self.hasFocus() and self.current == (row, col)):
                    painter.setPen(QPen(accent, 2))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    extra = 3 + 2 * self._halo.currentValue() if self.hovered == (row, col) else 3
                    painter.drawEllipse(center, layout.radius + extra, layout.radius + extra)
        painter.end()

    @staticmethod
    def _paint_hole(
        painter: QPainter,
        center: QPointF,
        radius: float,
        occupied: bool | None,
        border: QColor,
        base: QColor,
        accent: QColor,
        text: QColor,
    ) -> None:
        pen = QPen(text if occupied is None else border, 1.6)
        if occupied is None:
            pen.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(pen)
        painter.setBrush(accent if occupied else base)
        painter.drawEllipse(center, radius, radius)
        if occupied:
            painter.setPen(QPen(base, 1.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(center, radius * 0.70, radius * 0.70)
        elif occupied is None:
            painter.drawText(
                QRectF(center.x() - radius, center.y() - radius, 2 * radius, 2 * radius),
                Qt.AlignmentFlag.AlignCenter,
                "?",
            )
