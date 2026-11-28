"""Read-only spatial preview in the device's measured pose reference frame."""

from __future__ import annotations

import time
from functools import partial
from typing import TypeAlias

import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPaintEvent, QPen, QPolygonF
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from ...devices.runtime.arm_models import CartesianPose
from ...domain.user_frame import frame_matrix
from ...geometry.pose_compensation import euler_xyz_to_matrix

Vector: TypeAlias = NDArray[np.float64]


def frame_axes(origin: Vector, x_point: Vector, xy_point: Vector) -> Vector:
    """Columns are right-handed X/Y/Z directions in the measurement frame."""
    return np.array(frame_matrix([p.tolist() for p in (origin, x_point, xy_point)]))[:3, :3]


class PreviewCanvas(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.points: dict[int, Vector] = {}
        self.pose: CartesianPose | None = None
        self.axes: Vector | None = None
        self.projection = 0
        self.setMinimumHeight(156)
        self.setAccessibleName("TCP 与用户坐标系空间预览")

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.fillRect(self.rect(), self.palette().base())
            self._draw(painter)
        finally:
            painter.end()

    def _draw(self, painter: QPainter) -> None:
        if not self.pose and not self.points:
            painter.setPen(self.palette().text().color())
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "进入示教后显示实时 TCP")
            return
        # Equal scale on both screen axes (orthographic projection).
        basis = np.array(
            (
                ((0.7071, -0.7071, 0), (0.4082, 0.4082, -0.8165)),
                ((1, 0, 0), (0, -1, 0)),
                ((1, 0, 0), (0, 0, -1)),
            )[self.projection]
        )
        pose = self.pose
        tcp = np.array(pose.to_list()[:3]) if pose else None
        vertices = list(self.points.values())
        if tcp is not None:
            vertices.append(tcp)
        outline: list[Vector] = []
        if self.axes is not None:
            origin, x_point, xy_point = (self.points[i] for i in range(3))
            outline = [origin, x_point, x_point + xy_point - origin, xy_point]
            vertices.extend(outline)
        # Frame the work area, not the (potentially distant) robot base.
        screen = np.array(vertices) @ basis.T
        lo, hi = screen.min(axis=0), screen.max(axis=0)
        mid = (hi + lo) / 2
        area = QRectF(self.rect()).adjusted(12, 8, -12, -8)
        show_legend = area.width() >= 245 or area.height() >= 245
        if self.points and show_legend:
            if area.width() >= area.height():
                area.adjust(76, 0, 0, 0)
            else:
                area.adjust(0, 74, 0, 0)
        side = min(area.width(), area.height())
        axis_size = max(12., side * (.12 if self.points else .32))
        margin = axis_size + 22
        scale = min(max(1., area.width() - 2 * margin) / max(.001, hi[0] - lo[0]),
                    max(1., area.height() - 2 * margin) / max(.001, hi[1] - lo[1]))

        def project(v: Vector) -> QPointF:
            u, w = (basis @ v - mid) * scale
            return area.center() + QPointF(u, w)

        # A faint screen-space grid gives the arrows visual context; it is not a ruler.
        grid = self.palette().text().color()
        grid.setAlpha(17)
        painter.setPen(QPen(grid, 1))
        for x in range(self.width() // 2 % 32, self.width(), 32):
            painter.drawLine(x, 0, x, self.height())
        for y in range(self.height() // 2 % 32, self.height(), 32):
            painter.drawLine(0, y, self.width(), y)
        if outline:
            fill = self.palette().highlight().color()
            painter.setPen(QPen(fill, 1))
            fill.setAlpha(45)
            painter.setBrush(fill)
            painter.drawPolygon(QPolygonF([project(v) for v in outline]))
        if self.axes is not None:
            self._axes_glyph(painter, project(self.points[0]), basis @ self.axes, axis_size, "U")
        for index, point in self.points.items():
            p = project(point)
            painter.setPen(self.palette().text().color())
            painter.setBrush(self.palette().base())
            painter.drawEllipse(p, 4, 4)
            painter.drawText(p + QPointF(6, -7), ("O", "P1", "P2")[index])
        if tcp is not None and pose is not None:
            p = project(tcp)
            if not self.points:
                rotation = np.array(euler_xyz_to_matrix(*pose.to_list()[3:]))
                self._axes_glyph(painter, p, basis @ rotation, axis_size)
            painter.setPen(self.palette().text().color())
            painter.setBrush(self.palette().highlight())
            painter.drawEllipse(p, 4, 4)
            painter.drawText(QRectF(p.x() - 20, p.y() + 8, 40, 20), Qt.AlignmentFlag.AlignCenter, "TCP")

        # Orientation legend only: this inset does not mark the physical origin.
        if not show_legend:
            return
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.palette().base())
        painter.drawRoundedRect(QRectF(5, 5, 76, 73), 6, 6)
        painter.setPen(self.palette().text().color())
        painter.drawText(QRectF(5, 6, 76, 20), Qt.AlignmentFlag.AlignCenter, "设备方向")
        self._axes_glyph(painter, QPointF(42, 53), basis, 17)

    def _axes_glyph(self, painter: QPainter, center: QPointF, vectors: Vector,
                    radius: float, prefix: str = "") -> None:
        dark = self.palette().base().color().lightness() < 128
        colors = ("#ff867b", "#55c99e", "#76adff") if dark else ("#b43c38", "#147657", "#2869b4")
        for axis, color, (dx, dy) in zip("XYZ", colors, vectors.T, strict=True):
            length = float(np.hypot(dx, dy))
            if length * radius < 5:
                continue  # Looking along this axis; no misleading zero-length arrow.
            unit = QPointF(dx / length, dy / length)
            normal = QPointF(-unit.y(), unit.x())
            tip = center + QPointF(dx, dy) * radius
            head = min(10., radius * .20, length * radius * .45)
            base = tip - unit * head
            painter.setPen(QPen(QColor(color), 2 if radius < 24 else 3))
            painter.drawLine(center, base)
            painter.setBrush(QColor(color))
            painter.drawPolygon(QPolygonF([tip, base + normal * head * .45, base - normal * head * .45]))
            label = tip + unit * 10
            painter.drawText(QRectF(label.x() - 14, label.y() - 10, 28, 20),
                             Qt.AlignmentFlag.AlignCenter, prefix + axis)


class CalibrationPreview(QWidget):
    """Session-local inspection only; sampling never moves the robot or writes a frame."""

    def __init__(self) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        header = QHBoxLayout()
        header.addWidget(QLabel("三点标定预览"), 1)
        projections = QComboBox()
        projections.addItems(["等轴测", "俯视 XY", "正视 XZ"])
        header.addWidget(projections)
        self.save_button = QPushButton("保存坐标系…")
        self.save_button.setEnabled(False)
        header.addWidget(self.save_button)
        layout.addLayout(header)
        self.canvas = PreviewCanvas()
        projections.currentIndexChanged.connect(self._project)
        layout.addWidget(self.canvas, 1)
        row = QHBoxLayout()
        self.buttons = []
        for i, title in enumerate(("采原点", "采 +X 点", "采 XY 点")):
            button = QPushButton(title)
            button.clicked.connect(partial(self.capture, i))
            self.buttons.append(button)
            row.addWidget(button)
        layout.addLayout(row)
        self.note = QLabel("用同一 TCP 采点；仅预览，不改变运动坐标系。")
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.allowed = False
        self.sample_time = 0.0
        self.valid_after = 0.0

    def _project(self, index: int) -> None:
        self.canvas.projection = index
        self.canvas.update()

    def clear(self) -> None:
        self.canvas.points.clear()
        self.canvas.axes = self.canvas.pose = None
        self.sample_time = 0.0
        self.note.setText("用同一 TCP 采点；仅预览，不改变运动坐标系。")
        self.save_button.setEnabled(False)
        self.canvas.update()

    def session(self, allowed: bool) -> None:
        # A read submitted during motion must not become eligible just because
        # its future completed after the controls were re-enabled.
        if not allowed or not self.allowed:
            self.valid_after = time.monotonic()
        self.allowed = allowed
        self.save_button.setEnabled(allowed and self.canvas.axes is not None)
        for button in self.buttons:
            button.setEnabled(self._fresh())

    def _fresh(self) -> bool:
        return (
            self.allowed
            and self.valid_after < self.sample_time
            and time.monotonic() - self.sample_time < 2
        )

    def capture(self, index: int) -> None:
        if not self._fresh() or self.canvas.pose is None:
            return
        points = self.canvas.points
        points[index] = np.array(self.canvas.pose.to_list()[:3])
        self.canvas.axes = None
        message = f"已采 {len(points)}/3 点，可点击同一按钮重采。"
        if len(points) == 3:
            try:
                self.canvas.axes = frame_axes(*(points[i] for i in range(3)))
                message = "UX / UY / UZ 为用户轴；阴影为三点推算的架面，仅预览。"
            except ValueError as exc:
                message = str(exc)
        self.note.setText(message)
        self.save_button.setEnabled(self.allowed and self.canvas.axes is not None)
        self.canvas.update()
