"""QGraphicsView interaction adapter for mouse, keyboard and touch."""

from __future__ import annotations

import json
from dataclasses import dataclass

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QTransform,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QGestureEvent,
    QFrame,
    QGraphicsView,
    QScroller,
    QWidget,
)

from ....domain.models import ActionDefinition
from .items import InsertionItem, WorkflowNodeItem
from .move_preview import MovePreview
from .tokens import FIT_PADDING, MAX_SCALE, MIN_SCALE


_DRAG_MARGIN = 32
_DRAG_SCROLL_INTERVAL_MS = 24


@dataclass(frozen=True, slots=True)
class ViewportState:
    """Zoom and pan are local to one path in an open document."""

    transform: QTransform
    horizontal: int
    vertical: int


def _edge_step(position: int, extent: int) -> int:
    """Scroll faster as the cursor gets closer to the viewport edge."""
    distance = min(position, extent - 1 - position)
    step = max(0, (_DRAG_MARGIN - distance + 1) // 2)
    return -step if position < extent / 2 else step


class WorkflowCanvasView(QGraphicsView):
    action_dropped = Signal(object, float, float)
    task_dropped = Signal(str, float, float)
    delete_requested = Signal()
    undo_requested = Signal()
    redo_requested = Signal()
    select_all_requested = Signal()
    clear_selection_requested = Signal()
    marquee_started = Signal(bool)
    marquee_changed = Signal(QPointF, QRectF)
    drag_cancel_requested = Signal()
    drag_scrolled = Signal(QPointF)
    external_action_drag_moved = Signal(float, float)
    external_task_drag_moved = Signal(float, float)
    external_drag_finished = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAcceptDrops(True)
        self.setRenderHints(
            self.renderHints()
            | QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.TextAntialiasing
        )
        # Qt's built-in band selects graphics items, including the entire
        # bounding box of a loop. The canvas selects individual headers instead.
        self._marquee_origin: QPointF | None = None
        self._marquee = QFrame(self.viewport())
        self._marquee.setObjectName("workflowMarquee")
        self._marquee.hide()
        self._marquee.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleDescription(
            "左键选择，Shift 左键或从空白处拖框多选同层节点，Ctrl 左键拖动画布，滚轮滚动，Ctrl 滚轮缩放，右键打开操作菜单"
        )
        self._is_panning = False
        self._last_pan_position: QPoint | None = None
        self._drag_cursor = QPoint()
        self.move_preview = MovePreview(self.viewport())
        self._drag_scroll = QTimer(self)
        self._drag_scroll.setInterval(_DRAG_SCROLL_INTERVAL_MS)
        self._drag_scroll.timeout.connect(self._scroll_during_drag)
        self.external_drag_finished.connect(self.stop_drag_scroll)
        self.setViewportUpdateMode(self.ViewportUpdateMode.FullViewportUpdate)
        self.setTransformationAnchor(self.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(self.ViewportAnchor.AnchorViewCenter)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_AcceptTouchEvents)
        QScroller.grabGesture(
            self.viewport(),
            QScroller.ScrollerGestureType.TouchGesture,
        )
        self.grabGesture(Qt.GestureType.PinchGesture)

    def drawForeground(self, painter: QPainter, rect: QRectF) -> None:  # noqa: N802
        super().drawForeground(painter, rect)
        if not self.move_preview.has_layout:
            return
        self.move_preview.paint(painter, rect)
        scene = self.scene()
        source = scene.mouseGrabberItem() if scene else None
        if isinstance(source, WorkflowNodeItem) and source.drag_preview is not None:
            source.drag_preview.paint_above_layout(painter)

    def keep_anchor(self, position: QPointF, anchor: QPoint) -> None:
        """Keep a scene point at its previous viewport pixel after a reflow."""
        delta = self.mapFromScene(position) - anchor
        horizontal, vertical = self.horizontalScrollBar(), self.verticalScrollBar()
        horizontal.setValue(horizontal.value() + delta.x())
        vertical.setValue(vertical.value() + delta.y())

    def track_drag(self, scene_position: QPointF) -> bool:
        """Scroll near an edge and report whether the cursor is still over the canvas."""
        cursor = self.mapFromScene(scene_position)
        area = self.viewport().rect()
        inside = area.contains(cursor)
        if not inside or area.adjusted(_DRAG_MARGIN, _DRAG_MARGIN, -_DRAG_MARGIN, -_DRAG_MARGIN).contains(cursor):
            self.stop_drag_scroll()
            return inside
        self._drag_cursor = cursor
        if not self._drag_scroll.isActive():
            self._drag_scroll.start()
        return True

    def stop_drag_scroll(self) -> None:
        self._drag_scroll.stop()

    def _scroll_during_drag(self) -> None:
        cursor = self._drag_cursor
        before = self.mapToScene(cursor)
        horizontal = self.horizontalScrollBar()
        vertical = self.verticalScrollBar()
        horizontal.setValue(horizontal.value() + _edge_step(cursor.x(), self.viewport().width()))
        vertical.setValue(vertical.value() + _edge_step(cursor.y(), self.viewport().height()))
        after = self.mapToScene(cursor)
        if after == before:
            self.stop_drag_scroll()
        elif self._marquee_origin is not None:
            self._update_marquee(cursor)
        else:
            self.drag_scrolled.emit(after)

    def dragEnterEvent(self, event: QDragEnterEvent | None) -> None:  # noqa: N802
        if self._accept_action_drop(event) and event is not None:
            self._publish_external_drag_position(
                event.position().toPoint(),
                is_action=event.mimeData().hasFormat("application/x-action"),
            )
        else:
            self.external_drag_finished.emit()

    def dragMoveEvent(self, event: QDragMoveEvent | None) -> None:  # noqa: N802
        if self._accept_action_drop(event) and event is not None:
            self._publish_external_drag_position(
                event.position().toPoint(),
                is_action=event.mimeData().hasFormat("application/x-action"),
            )
        else:
            self.external_drag_finished.emit()

    def dragLeaveEvent(self, event: QDragLeaveEvent | None) -> None:  # noqa: N802
        self.external_drag_finished.emit()
        if event is not None:
            event.accept()

    def dropEvent(self, event: QDropEvent | None) -> None:  # noqa: N802
        try:
            if event is None or event.mimeData() is None:
                return
            mime = event.mimeData()
            scene_position = self.mapToScene(event.position().toPoint())
            if mime.hasFormat("application/x-task-name"):
                try:
                    task_name = bytes(mime.data("application/x-task-name")).decode("utf-8")
                except UnicodeDecodeError:
                    event.ignore()
                    return
                self.task_dropped.emit(
                    task_name,
                    scene_position.x(),
                    scene_position.y(),
                )
                event.acceptProposedAction()
                return
            if not mime.hasFormat("application/x-action"):
                event.ignore()
                return
            try:
                payload = bytes(mime.data("application/x-action")).decode("utf-8")
                action = ActionDefinition.from_dict(json.loads(payload))
            except (
                UnicodeDecodeError,
                json.JSONDecodeError,
                KeyError,
                TypeError,
                ValueError,
            ):
                event.ignore()
                return
            self.action_dropped.emit(
                action,
                scene_position.x(),
                scene_position.y(),
            )
            event.acceptProposedAction()
        finally:
            self.external_drag_finished.emit()

    def wheelEvent(self, event: QWheelEvent | None) -> None:  # noqa: N802
        if event is None:
            return
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            factor = 1.12 if event.angleDelta().y() > 0 else 1 / 1.12
            self._scale_by(factor)
            event.accept()
            return
        super().wheelEvent(event)

    def mousePressEvent(self, event: QMouseEvent | None) -> None:  # noqa: N802
        if event is None:
            return
        if event.button() is Qt.MouseButton.RightButton:
            target = self.itemAt(event.position().toPoint())
            if target is not None and target.isSelected():
                # QGraphicsView would clear the selection before the context menu opens.
                event.accept()
                return
        is_ctrl_left_drag = (
            event.button() is Qt.MouseButton.LeftButton
            and event.modifiers() & Qt.KeyboardModifier.ControlModifier
        )
        is_middle_drag = event.button() is Qt.MouseButton.MiddleButton
        if is_ctrl_left_drag or is_middle_drag:
            self.cancel_marquee()
            self._is_panning = True
            self._last_pan_position = event.position().toPoint()
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        point = event.position().toPoint()
        if event.button() is Qt.MouseButton.LeftButton and self._is_blank(point):
            self._marquee_origin = self.mapToScene(point)
            self.marquee_started.emit(bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier))
            event.accept()
            return
        super().mousePressEvent(event)

    def _is_blank(self, point: QPoint) -> bool:
        item = self.itemAt(point)
        if isinstance(item, WorkflowNodeItem):
            return not item.handles_press_at(item.mapFromScene(self.mapToScene(point)))
        return not isinstance(item, InsertionItem)

    def _update_marquee(self, point: QPoint) -> None:
        origin = self._marquee_origin
        if origin is None:
            return
        start = self.mapFromScene(origin)
        distance = (point - start).manhattanLength()
        if self._marquee.isHidden() and distance < QApplication.startDragDistance():
            return
        area = QRect(start, point).normalized()
        self._marquee.setGeometry(area)
        self._marquee.show()
        self.marquee_changed.emit(origin, self.mapToScene(area).boundingRect())

    def cancel_marquee(self) -> None:
        if self._marquee_origin is not None:
            self._marquee_origin = None
            self._marquee.hide()
            self.stop_drag_scroll()

    def viewportEvent(self, event: QEvent | None) -> bool:  # noqa: N802
        if event is not None and event.type() in (QEvent.Type.UngrabMouse, QEvent.Type.Hide):
            self.cancel_marquee()
        return super().viewportEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent | None) -> None:  # noqa: N802
        if event is None:
            return
        if self._is_panning and self._last_pan_position is not None:
            position = event.position().toPoint()
            delta = position - self._last_pan_position
            self._last_pan_position = position
            horizontal = self.horizontalScrollBar()
            vertical = self.verticalScrollBar()
            horizontal.setValue(horizontal.value() - delta.x())
            vertical.setValue(vertical.value() - delta.y())
            event.accept()
            return
        if self._marquee_origin is not None:
            if not event.buttons() & Qt.MouseButton.LeftButton:
                self.cancel_marquee()
                return
            point = event.position().toPoint()
            self._update_marquee(point)
            if self._marquee.isVisible():
                self.track_drag(self.mapToScene(point))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent | None) -> None:  # noqa: N802
        if event is None:
            return
        point = event.position().toPoint()
        if self._is_panning and event.button() in {
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.MiddleButton,
        }:
            self._stop_panning()
            event.accept()
        elif self._marquee_origin is not None and event.button() is Qt.MouseButton.LeftButton:
            self._update_marquee(point)
            self.cancel_marquee()
            event.accept()
        else:
            scene_point = self.mapToScene(point)
            super().mouseReleaseEvent(event)
            if self.mapToScene(point) == scene_point:
                return
        # Pan and marquee bypass Qt hover handling. A drop or fold may also
        # recenter the scene. Re-hit-test once at the stationary pointer.
        if not event.buttons() and self.viewport().rect().contains(point):
            hover = QMouseEvent(
                QEvent.Type.MouseMove, event.position(), event.globalPosition(),
                Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, event.modifiers(),
            )
            super().mouseMoveEvent(hover)

    def keyPressEvent(self, event: QKeyEvent | None) -> None:  # noqa: N802
        if event is None:
            return
        if event.matches(QKeySequence.StandardKey.Undo):
            self.undo_requested.emit()
            event.accept()
            return
        if event.matches(QKeySequence.StandardKey.Redo):
            self.redo_requested.emit()
            event.accept()
            return
        if event.matches(QKeySequence.StandardKey.SelectAll):
            self.select_all_requested.emit()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape:
            self._stop_panning()
            self.cancel_marquee()
            self.drag_cancel_requested.emit()
            self.clear_selection_requested.emit()
            event.accept()
            return
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier and event.key() == Qt.Key.Key_0:
            self.reset_zoom()
            event.accept()
            return
        if event.key() in {Qt.Key.Key_Delete, Qt.Key.Key_Backspace}:
            self.delete_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def _stop_panning(self) -> None:
        self._is_panning = False
        self._last_pan_position = None
        self.viewport().unsetCursor()

    def event(self, event: QEvent | None) -> bool:
        if event is not None and event.type() is QEvent.Type.WindowDeactivate:
            self._cancel_transient_interactions()
        if isinstance(event, QGestureEvent):
            pinch = event.gesture(Qt.GestureType.PinchGesture)
            if pinch is not None:
                change_flags = pinch.changeFlags()
                if change_flags & pinch.ChangeFlag.ScaleFactorChanged:
                    self._scale_by(float(pinch.scaleFactor()))
                return True
        return super().event(event)

    def _cancel_transient_interactions(self) -> None:
        self.cancel_marquee()
        self._stop_panning()
        self.drag_cancel_requested.emit()
        self.external_drag_finished.emit()

    def viewport_state(self) -> ViewportState:
        return ViewportState(
            self.transform(), self.horizontalScrollBar().value(), self.verticalScrollBar().value(),
        )

    def restore_viewport(self, state: ViewportState | None, anchor: QRectF | None = None) -> None:
        """Restore the previous view, revealing only the header if it moved off screen."""
        self.setTransform(state.transform if state is not None else QTransform())
        # A zoom change can add/remove scrollbars. Settle this view's geometry
        # before restoring offsets, otherwise AnchorViewCenter shifts them again.
        QCoreApplication.sendPostedEvents(self, QEvent.Type.LayoutRequest)
        if state is None:
            self.centerOn(self.sceneRect().center())
            self.verticalScrollBar().setValue(self.verticalScrollBar().minimum())
        else:
            self.horizontalScrollBar().setValue(state.horizontal)
            self.verticalScrollBar().setValue(state.vertical)
        # A zoomed header can be wider than the viewport even when centered.
        if anchor is not None and not self.viewport().rect().contains(self.mapFromScene(anchor.center())):
            self.ensureVisible(anchor, 12, 12)

    def fit_workflow(self) -> None:
        scene = self.scene()
        if scene is None or scene.itemsBoundingRect().isEmpty():
            return
        self.fitInView(
            scene.itemsBoundingRect().adjusted(
                -FIT_PADDING,
                -FIT_PADDING,
                FIT_PADDING,
                FIT_PADDING,
            ),
            Qt.AspectRatioMode.KeepAspectRatio,
        )

    def reset_zoom(self) -> None:
        self.resetTransform()

    @staticmethod
    def _accept_action_drop(
        event: QDragEnterEvent | QDragMoveEvent | None,
    ) -> bool:
        if event is None or event.mimeData() is None:
            return False
        if event.mimeData().hasFormat("application/x-action") or event.mimeData().hasFormat(
            "application/x-task-name"
        ):
            event.acceptProposedAction()
            return True
        else:
            event.ignore()
            return False

    def _publish_external_drag_position(
        self,
        view_position: QPoint,
        *,
        is_action: bool,
    ) -> None:
        scene_position = self.mapToScene(view_position)
        self.track_drag(scene_position)
        signal = (
            self.external_action_drag_moved
            if is_action
            else self.external_task_drag_moved
        )
        signal.emit(
            scene_position.x(),
            scene_position.y(),
        )

    def _scale_by(self, factor: float) -> None:
        current = self.transform().m11()
        target = current * factor
        if target < MIN_SCALE or target > MAX_SCALE:
            return
        self.scale(factor, factor)
