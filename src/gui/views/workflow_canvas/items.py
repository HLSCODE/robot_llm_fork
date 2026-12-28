"""Lightweight custom QGraphics items for the constrained workflow canvas."""

from __future__ import annotations

from collections.abc import Mapping, Set

from PySide6.QtCore import (
    QAbstractAnimation,
    QByteArray,
    QEasingCurve,
    QEvent,
    QFile,
    QIODevice,
    QPointF,
    QRectF,
    Qt,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import QBrush, QColor, QFontMetricsF, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsObject,
    QGraphicsPixmapItem,
    QGraphicsSceneHoverEvent,
    QGraphicsSceneMouseEvent,
    QStyleOptionGraphicsItem,
    QWidget,
)

from ....domain.models import (
    LoopBlock,
    ParallelBlock,
    ParallelBranch,
    SequenceEntry,
    SequenceItem,
    SequenceItemStatus,
    SubworkflowBlock,
)
from ...drag_preview_style import (
    DRAG_CARD_OPACITY,
    DRAG_SOURCE_OPACITY,
    bounded_drag_preview_scale,
)
from ...icons import IconName, action_icon
from .layout import BranchLayout, CardLayout, LoopLayout, ParallelLayout, WorkflowLayout
from .placements import InsertionTarget
from .tokens import (
    ACTION_COLORS,
    ControlFlowKind,
    EXECUTION_PULSE_DURATION_MS,
    FOLD_TOGGLE_WIDTH,
    INSERT_TARGET_SIZE,
    INSERT_TARGET_HINT_WIDTH,
    INSERT_HOVER_TRANSITION_MS,
    INSERT_TARGET_PULSE_DURATION_MS,
    LOOP_NODE_WIDTH,
    LOOP_SECTION_GAP,
    PARALLEL_BRANCH_BAR_HEIGHT,
    PARALLEL_BRANCH_LABEL_MAX_WIDTH,
    PARALLEL_BRANCH_LABEL_PADDING,
    PARALLEL_BRANCH_STYLES,
    PARALLEL_BRANCH_TOP,
    PARALLEL_CHILD_HEIGHT,
    PARALLEL_HEADER_HEIGHT,
    PARALLEL_HEADER_ICON_GAP,
    PARALLEL_HEADER_ICON_SIZE,
    PARALLEL_HEADER_PADDING,
    NODE_DRAG_THRESHOLD,
    NODE_HEIGHT,
    NODE_WIDTH,
    STATUS_COLORS,
    STATUS_LABELS,
    NODE_RADIUS,
    canvas_colors,
    canvas_font,
    control_flow_colors,
    contrasting_text,
)


_SVG_RENDERERS: dict[tuple[IconName, str], QSvgRenderer] = {}
_INSERT_ACTION_TOOLTIP = "插入基础动作、循环或并行"


def _draw_svg_icon(
    painter: QPainter,
    icon_name: IconName,
    rect: QRectF,
    color: QColor,
) -> None:
    cache_key = (icon_name, color.name())
    renderer = _SVG_RENDERERS.get(cache_key)
    if renderer is None:
        resource = QFile(f":/icons/{icon_name.value}.svg")
        if not resource.open(QIODevice.OpenModeFlag.ReadOnly):
            return
        try:
            source = bytes(resource.readAll()).replace(
                b"#000000",
                color.name().encode("ascii"),
            )
        finally:
            resource.close()
        renderer = QSvgRenderer(QByteArray(source))
        if not renderer.isValid():
            return
        _SVG_RENDERERS[cache_key] = renderer
    renderer.render(painter, rect)


def _entry_is_running(entry: SequenceEntry) -> bool:
    if isinstance(entry, SequenceItem):
        return entry.status is SequenceItemStatus.RUNNING
    if isinstance(entry, (LoopBlock, SubworkflowBlock)):
        return any(_entry_is_running(child) for child in entry.items)
    return any(
        _entry_is_running(child)
        for branch in entry.branches
        for child in branch.items
    )


def _card_brush(surface: QColor, accent: QColor, emphasized: bool) -> QBrush:
    """Keep selected and hovered cards calm without a thick focus outline."""
    if not emphasized:
        return QBrush(surface)
    # Pre-composite the subtle accent over the card surface. Returning a
    # translucent accent directly lets container-owned connector lines bleed
    # through selected nested cards.
    accent_weight = 24.0 / 255.0
    surface_weight = 1.0 - accent_weight
    highlighted = QColor.fromRgbF(
        surface.redF() * surface_weight + accent.redF() * accent_weight,
        surface.greenF() * surface_weight + accent.greenF() * accent_weight,
        surface.blueF() * surface_weight + accent.blueF() * accent_weight,
        1.0,
    )
    return QBrush(highlighted)


def _parallel_connector(start: QPointF, end: QPointF) -> QPainterPath:
    """Join vertical ports with two cubic bends and a shared horizontal rail."""
    path = QPainterPath(start)
    if start.x() == end.x():
        path.lineTo(end)
        return path
    mid_y = (start.y() + end.y()) / 2.0
    bend = min(abs(end.x() - start.x()) / 2.0, end.y() - start.y())
    if end.x() < start.x():
        bend = -bend
    path.cubicTo(
        QPointF(start.x(), mid_y), QPointF(start.x() + bend / 2, mid_y),
        QPointF(start.x() + bend, mid_y),
    )
    path.lineTo(end.x() - bend, mid_y)
    path.cubicTo(QPointF(end.x() - bend / 2, mid_y), QPointF(end.x(), mid_y), end)
    return path


class NodeDragPreviewItem(QGraphicsPixmapItem):
    """Non-interactive thumbnail used while a workflow node is dragged."""

    def __init__(self, node_id: str, pixmap: QPixmap) -> None:
        super().__init__(pixmap)
        self.node_id = node_id
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.setOpacity(DRAG_CARD_OPACITY)
        self.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self.setZValue(100.0)


class WorkflowNodeItem(QGraphicsObject):
    focused = Signal(str, str, bool)
    fold_requested = Signal(str)
    edit_requested = Signal(str, str)
    loop_insert_requested = Signal(str, int)
    parallel_insert_requested = Signal(str, str, int)
    drag_position_changed = Signal(str, float, float)
    drag_ended = Signal(str, bool)
    subworkflow_open_requested = Signal(str)
    parallel_open_requested = Signal(str, str)

    def __init__(
        self,
        node_id: str,
        entry: SequenceEntry,
        *,
        editing_enabled: bool = True,
        collapsed: bool = False,
        collapsed_children: Set[str] = frozenset(),
        execution_skipped: bool = False,
        parallel_branch_states: Mapping[tuple[str, str], str] | None = None,
        conflict_hints: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__()
        self.node_id = node_id
        self.entry = entry
        self._editing_enabled = editing_enabled
        self._collapsed = collapsed and isinstance(entry, (LoopBlock, ParallelBlock))
        self._fold_hovered: str | None = None
        self._fold_pressed: str | None = None
        self.execution_skipped = execution_skipped
        self._parallel_branch_states = parallel_branch_states or {}
        self._conflicts = conflict_hints or {}
        self._collapsed_ids = set(collapsed_children)
        if self._collapsed:
            self._collapsed_ids.add(node_id)
        self._layout_containers()
        self.setFlag(self.GraphicsItemFlag.ItemIsSelectable, True)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setAcceptedMouseButtons(Qt.MouseButton.LeftButton)
        self.setCacheMode(self.CacheMode.DeviceCoordinateCache)
        self.setAcceptHoverEvents(True)
        # Never query global mouse coordinates during paint: Qt's high-DPI
        # mapping can dereference a missing QScreen during window transitions.
        self._is_hovered = False
        self.setToolTip(self._conflicts.get(node_id) or (
            ("本次执行已跳过\n" if execution_skipped else "") + self._tooltip()
        ))
        self._pressed_insert: InsertionTarget | None = None
        self._press_local_position: QPointF | None = None
        self._is_dragging = False
        self._drag_preview: NodeDragPreviewItem | None = None
        self._drag_preview_anchor = QPointF()
        self._dragged_item_uuid = node_id
        self._selected_children: frozenset[str] = frozenset()
        self._selection_count = 0
        self._defer_single_click = False
        self._drop_target: InsertionTarget | None = None
        self._drop_pulse_phase = 0.0
        self._drop_pulse_animation = QVariantAnimation(self)
        self._drop_pulse_animation.setDuration(INSERT_TARGET_PULSE_DURATION_MS)
        self._drop_pulse_animation.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._drop_pulse_animation.setKeyValueAt(0.0, 0.0)
        self._drop_pulse_animation.setKeyValueAt(0.5, 1.0)
        self._drop_pulse_animation.setKeyValueAt(1.0, 0.0)
        self._drop_pulse_animation.setLoopCount(-1)
        self._drop_pulse_animation.valueChanged.connect(
            self._on_drop_pulse_value_changed
        )
        self._hovered_insert_target: InsertionTarget | None = None
        self._insert_hover_phase = 0.0
        self._insert_hover_animation = QVariantAnimation(self)
        self._insert_hover_animation.setDuration(INSERT_HOVER_TRANSITION_MS)
        self._insert_hover_animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._insert_hover_animation.valueChanged.connect(
            self._on_insert_hover_value_changed
        )
        self._execution_pulse_phase = 0.0
        self._execution_pulse = QVariantAnimation(self)
        self._execution_pulse.setDuration(EXECUTION_PULSE_DURATION_MS)
        self._execution_pulse.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._execution_pulse.setKeyValueAt(0.0, 0.0)
        self._execution_pulse.setKeyValueAt(0.5, 1.0)
        self._execution_pulse.setKeyValueAt(1.0, 0.0)
        self._execution_pulse.setLoopCount(-1)
        self._execution_pulse.valueChanged.connect(
            self._on_execution_pulse_changed
        )
        if _entry_is_running(entry):
            self._execution_pulse.start()

    @property
    def dragged_item_uuid(self) -> str:
        return self._dragged_item_uuid

    @property
    def drag_preview(self) -> NodeDragPreviewItem | None:
        return self._drag_preview

    @property
    def is_dragging(self) -> bool:
        return self._is_dragging

    @property
    def execution_pulse_active(self) -> bool:
        return self._execution_pulse.state() == QAbstractAnimation.State.Running

    @property
    def hovered_insert_target(self) -> InsertionTarget | None:
        return self._hovered_insert_target

    @property
    def is_loop_drop_pulsing(self) -> bool:
        return self._drop_pulse_animation.state() == QAbstractAnimation.State.Running

    def _on_execution_pulse_changed(self, value: object) -> None:
        if not isinstance(value, (int, float)):
            return
        self._execution_pulse_phase = float(value)
        self.update()

    @property
    def collapsed(self) -> bool:
        return self._collapsed

    def _layout_containers(self) -> None:
        self._layout = WorkflowLayout(
            self.entry, self._collapsed_ids, lambda block: self._parallel_header_content(block)[0],
        )
        self._loops = self._layout.loops
        self._parallels = self._layout.parallels

    @property
    def _lanes(self) -> tuple[BranchLayout, ...]:
        root = self._parallels.get(self.node_id)
        return root.lanes if root is not None else ()

    def visible_path(self, uid: str) -> tuple[str, ...] | None:
        card = self._layout.cards.get(uid)
        return card.path if card is not None else None

    def cards_intersecting(self, rect: QRectF) -> list[CardLayout]:
        """Only the visible header of a container represents that container."""
        return [card for card in self._layout.cards.values() if card.header.intersects(rect)]

    def handles_press_at(self, point: QPointF) -> bool:
        return (
            self.context_item_uuid_at(point) is not None
            or self._branch_label_at(point) is not None
            or self._insert_target_at(point) is not None
        )

    def contains_parallel_at(self, position: QPointF) -> bool:
        return any(block.bounds.contains(position) for block in self._parallels.values())

    def foldable_entry(self, node_id: str) -> LoopBlock | ParallelBlock | None:
        card = self._layout.cards.get(node_id)
        if card is not None and isinstance(card.entry, (LoopBlock, ParallelBlock)):
            return card.entry
        return None

    def fold_label_for(self, node_id: str) -> str:
        return "展开" if node_id in self._collapsed_ids else "折叠"

    def set_collapsed(self, collapsed: bool, node_id: str | None = None) -> None:
        target = node_id or self.node_id
        if self.foldable_entry(target) is None:
            return
        self.prepareGeometryChange()
        if collapsed:
            self._collapsed_ids.add(target)
        else:
            self._collapsed_ids.discard(target)
        self._collapsed = self.node_id in self._collapsed_ids
        self._layout_containers()
        self._set_hovered_insert_target(None)
        if self._fold_hovered:
            self.setToolTip(self.tooltip_at(self.fold_toggle_rect(target).center()))
        self.update()

    @property
    def node_height(self) -> float:
        return self._layout.bounds.height()

    @property
    def expanded_height(self) -> float:
        return self._layout.expanded_height

    @property
    def node_width(self) -> float:
        return self._layout.bounds.width()

    def boundingRect(self) -> QRectF:  # noqa: N802
        return QRectF(self._layout.bounds)

    def _parallel_header_content(self, parallel: ParallelBlock) -> tuple[float, str]:
        label = f"并行 · {len(parallel.branches)} 个分支"
        if parallel.uuid in self._conflicts:
            label += " · 资源冲突"
        elif self.execution_skipped:
            label += " · 已跳过"
        text_width = QFontMetricsF(canvas_font(emphasis=True)).horizontalAdvance(label)
        width = (
            PARALLEL_HEADER_PADDING + PARALLEL_HEADER_ICON_SIZE
            + PARALLEL_HEADER_ICON_GAP + text_width + FOLD_TOGGLE_WIDTH
        )
        return width, label

    def navigation_rect(self) -> QRectF:
        """Only reveal the title when navigating back to a tall loop or fork."""
        return self.mapRectToScene(self._header_rect())

    def _header_rect(self) -> QRectF:
        return self._layout.cards[self.entry.uuid].header

    def fold_toggle_rect(self, node_id: str | None = None) -> QRectF:
        target = node_id or self.node_id
        if self.foldable_entry(target) is None:
            return QRectF()
        rect = QRectF(self._layout.cards[target].header)
        rect.setLeft(rect.right() - FOLD_TOGGLE_WIDTH)
        return rect

    def _fold_at(self, point: QPointF) -> str | None:
        for uid, card in self._layout.cards.items():
            if card.header.contains(point) and self.fold_toggle_rect(uid).contains(point):
                return uid
        return None

    def _parallel_branch_label(
        self, index: int, branch: ParallelBranch, layout: ParallelLayout | None = None,
    ) -> tuple[QRectF, str, QColor | None]:
        """Fit the branch name around the full status, independently of the drop lane."""
        layout = layout or self._parallels[self.entry.uuid]
        state = self._parallel_branch_states.get((layout.entry.uuid, branch.branch_id), "pending")
        state_color, status = PARALLEL_BRANCH_STYLES.get(state, PARALLEL_BRANCH_STYLES["pending"])
        metrics = QFontMetricsF(canvas_font(emphasis=True, secondary=True))
        suffix = f" · {status}"
        padding = 2 * PARALLEL_BRANCH_LABEL_PADDING
        available = PARALLEL_BRANCH_LABEL_MAX_WIDTH - padding - metrics.horizontalAdvance(suffix)
        name = branch.name or f"分支 {index + 1}"
        label = metrics.elidedText(name, Qt.TextElideMode.ElideRight, available) + suffix
        width = min(PARALLEL_BRANCH_LABEL_MAX_WIDTH, metrics.horizontalAdvance(label) + padding)
        left = layout.lanes[index].center_x - width / 2
        rect = QRectF(left, layout.branch_top, width, PARALLEL_BRANCH_BAR_HEIGHT)
        return rect, label, state_color

    def _branch_label_at(self, point: QPointF) -> tuple[ParallelLayout, int] | None:
        for layout in self._parallels.values():
            if not layout.branch_top <= point.y() < layout.branch_top + PARALLEL_BRANCH_BAR_HEIGHT:
                continue
            index = layout.branch_at(point.x())
            if index is not None:
                rect, _, _ = self._parallel_branch_label(index, layout.entry.branches[index], layout)
                if rect.contains(point):
                    return layout, index
        return None

    def shape(self) -> QPainterPath:
        if self._collapsed:
            path = QPainterPath()
            path.addRoundedRect(self.boundingRect(), NODE_RADIUS, NODE_RADIUS)
            return path
        if not isinstance(self.entry, ParallelBlock):
            return super().shape()
        # The blank canvas beside the header must not grab a drag or selection.
        header = self._header_rect()
        path = QPainterPath()
        path.addRoundedRect(header, NODE_RADIUS, NODE_RADIUS)
        for index, branch in enumerate(self.entry.branches):
            rect, _, _ = self._parallel_branch_label(index, branch)
            path.addRoundedRect(rect, NODE_RADIUS, NODE_RADIUS)
        body = self.boundingRect()
        body.setTop(PARALLEL_BRANCH_TOP + PARALLEL_BRANCH_BAR_HEIGHT)
        path.addRect(body)
        return path

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionGraphicsItem,
        widget: QWidget | None = None,
    ) -> None:
        del option, widget
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._paint_node(painter)
        if self.node_id in self._conflicts:
            rect = self._header_rect()
            self._outline_conflict(painter, rect)
        if self.isSelected():
            # A resource conflict already uses the outer red border. Draw the
            # selection just inside it rather than hiding either indication.
            painter.save()
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(canvas_colors().accent, 2.0))
            for uid in self._selected_children or (self.entry.uuid,):
                header = self._layout.cards[uid].header
                inset = 4 if uid in self._conflicts else 1
                painter.drawRoundedRect(
                    header.adjusted(inset, inset, -inset, -inset),
                    NODE_RADIUS - inset, NODE_RADIUS - inset,
                )
            painter.restore()

    @staticmethod
    def _outline_conflict(painter: QPainter, rect: QRectF) -> None:
        painter.save()
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(STATUS_COLORS[SequenceItemStatus.FAILED], 2.5))
        painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), NODE_RADIUS, NODE_RADIUS)
        painter.restore()

    def _paint_node(self, painter: QPainter) -> None:
        colors = canvas_colors(QApplication.palette())
        if isinstance(self.entry, LoopBlock):
            self._paint_loop(painter, self._loops[self.entry.uuid])
            return
        if isinstance(self.entry, SubworkflowBlock):
            self._paint_subworkflow(
                painter,
                colors.text,
                colors.secondary_text,
                emphasized=self.isSelected() or self._is_hovered,
            )
            return
        if isinstance(self.entry, ParallelBlock):
            self._paint_parallel(painter, self._parallels[self.entry.uuid])
            return
        is_emphasized = self.isSelected() or self._is_hovered
        self._paint_action(
            painter,
            self.entry,
            colors.text,
            colors.secondary_text,
            emphasized=is_emphasized,
        )

    def mousePressEvent(self, event: QGraphicsSceneMouseEvent) -> None:  # noqa: N802
        self._fold_pressed = self._fold_at(event.pos())
        if self._fold_pressed is not None:
            event.accept()
            return
        self._pressed_insert = self._insert_target_at(event.pos())
        if self._pressed_insert is not None:
            event.accept()
            return
        item_uuid = self.context_item_uuid_at(event.pos())
        if item_uuid is None:
            # Neither a loop return path nor a join is a draggable parent card.
            if (scene := self.scene()) is not None:
                scene.clearSelection()
            event.accept()
            return
        self._dragged_item_uuid = item_uuid
        additive = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        # Pressing one of several selected cards may start a group drag.
        self._defer_single_click = (
            not additive and self._selection_count > 1 and self._card_selected(item_uuid)
        )
        if not self._defer_single_click:
            self.focused.emit(self.node_id, item_uuid, additive)
        if self._editing_enabled and not additive:
            self._press_local_position = QPointF(event.pos())
        event.accept()

    def mouseMoveEvent(self, event: QGraphicsSceneMouseEvent) -> None:  # noqa: N802
        if (
            self._press_local_position is None
            or not self._editing_enabled
            or not event.buttons() & Qt.MouseButton.LeftButton
            or event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        ):
            event.accept()
            return
        offset = event.pos() - self._press_local_position
        if not self._is_dragging and offset.manhattanLength() < NODE_DRAG_THRESHOLD:
            event.accept()
            return
        if not self._is_dragging:
            self._begin_drag_preview()
        self.update_drag_position(event.scenePos())
        event.accept()

    def mouseReleaseEvent(self, event: QGraphicsSceneMouseEvent) -> None:  # noqa: N802
        if self._fold_pressed is not None:
            target_id, self._fold_pressed = self._fold_pressed, None
            event.accept()
            if self._fold_at(event.pos()) == target_id:
                self.fold_requested.emit(target_id)
            return
        if self._pressed_insert is not None:
            target, self._pressed_insert = self._pressed_insert, None
            event.accept()
            if self._insert_target_at(event.pos()) == target and target.container_id is not None:
                if target.branch_id is None:
                    self.loop_insert_requested.emit(target.container_id, target.index)
                else:
                    self.parallel_insert_requested.emit(target.container_id, target.branch_id, target.index)
            return
        was_dragging = self._is_dragging
        if self._defer_single_click and not was_dragging:
            self.focused.emit(self.node_id, self._dragged_item_uuid, False)
        if was_dragging:
            # The last move event can be coalesced; commit at the release position.
            self.update_drag_position(event.scenePos())
        self._reset_drag_state()
        event.accept()
        if was_dragging:
            self.drag_ended.emit(self.node_id, True)

    def mouseDoubleClickEvent(self, event: QGraphicsSceneMouseEvent) -> None:  # noqa: N802
        self._reset_drag_state()
        if self._fold_at(event.pos()) is not None or self._insert_target_at(event.pos()) is not None:
            event.accept()
            return
        if label := self._branch_label_at(event.pos()):
            layout, index = label
            event.accept()
            self.parallel_open_requested.emit(
                layout.entry.uuid, layout.entry.branches[index].branch_id,
            )
            return
        if isinstance(self.entry, SubworkflowBlock):
            self.subworkflow_open_requested.emit(self.entry.uuid)
            event.accept()
            return
        item_uuid = self.context_item_uuid_at(event.pos())
        event.accept()
        if item_uuid is not None:
            self.edit_requested.emit(self.node_id, item_uuid)

    def _reset_drag_state(self) -> None:
        self._fold_pressed = None
        self._pressed_insert = None
        self._press_local_position = None
        self._defer_single_click = False
        self._is_dragging = False
        preview = self._drag_preview
        if preview is not None:
            preview_scene = preview.scene()
            if preview_scene is not None:
                preview_scene.removeItem(preview)
        self._drag_preview = None
        self._drag_preview_anchor = QPointF()
        self._dragged_item_uuid = self.node_id
        self.setCursor(Qt.CursorShape.PointingHandCursor if self._fold_hovered else Qt.CursorShape.OpenHandCursor)
        self.setOpacity(1.0)
        self.setZValue(0.0)
        self.update()

    @property
    def _active_child_uuid(self) -> str:
        return next(iter(self._selected_children)) if len(self._selected_children) == 1 else ""

    def set_active_child_uuid(self, item_uuid: str) -> None:
        ids = frozenset((item_uuid,)) if item_uuid and item_uuid != self.node_id else frozenset()
        self.set_card_selection(ids, len(ids))

    def set_card_selection(self, children: frozenset[str], count: int) -> None:
        self._selection_count = count
        if children != self._selected_children:
            self._selected_children = children
            self.update()

    def _card_selected(self, uid: str) -> bool:
        if not self.isSelected():
            return False
        return uid in self._selected_children if self._selected_children else uid == self.entry.uuid

    def set_drop_target(self, target: InsertionTarget | None) -> None:
        if self._drop_target == target:
            return
        self._drop_target = target
        if target is None:
            self._drop_pulse_animation.stop()
            self._drop_pulse_phase = 0.0
        elif self._drop_pulse_animation.state() != QAbstractAnimation.State.Running:
            self._drop_pulse_animation.start()
        self.update()

    def _on_drop_pulse_value_changed(self, value: object) -> None:
        if isinstance(value, (int, float)):
            self._drop_pulse_phase = float(value)
            self.update()

    def cancel_drag(self) -> None:
        """Restore the stationary node and discard transient drag feedback."""
        was_dragging = self._is_dragging
        self._reset_drag_state()
        if was_dragging:
            self.drag_ended.emit(self.node_id, False)

    def refresh_theme(self) -> None:
        """Discard the device-coordinate cache after a palette change."""
        cache_mode = self.cacheMode()
        self.setCacheMode(self.CacheMode.NoCache)
        self.update()
        self.setCacheMode(cache_mode)
        self.update()

    def sceneEvent(self, event: QEvent) -> bool:  # noqa: N802
        if event.type() is QEvent.Type.UngrabMouse:
            self.cancel_drag()
        return super().sceneEvent(event)

    def _begin_drag_preview(self) -> None:
        point = self._press_local_position or self.boundingRect().center()
        preview_entry, preview_rect = self._card_at(point)
        preview_scale = bounded_drag_preview_scale(
            preview_rect.width(),
            preview_rect.height(),
        )
        preview_width = max(1, round(preview_rect.width() * preview_scale))
        preview_height = max(1, round(preview_rect.height() * preview_scale))
        pixmap = QPixmap(preview_width, preview_height)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            painter.scale(preview_scale, preview_scale)
            if preview_entry is self.entry and isinstance(
                preview_entry,
                (LoopBlock, ParallelBlock),
            ):
                self.paint(painter, QStyleOptionGraphicsItem(), None)
            elif isinstance(preview_entry, (LoopBlock, ParallelBlock)):
                painter.translate(-preview_rect.topLeft())
                self._paint_nested_card(painter, preview_entry, preview_rect)
            else:
                colors = canvas_colors(QApplication.palette())
                self._paint_compact_entry_card(
                    painter,
                    preview_entry,
                    QRectF(0.0, 0.0, preview_rect.width(), preview_rect.height()),
                    colors.text,
                    colors.secondary_text,
                )
            if self._selection_count > 1:
                painter.resetTransform()
                painter.setFont(canvas_font(emphasis=True, secondary=True))
                label = f"{self._selection_count} 个节点"
                metrics = painter.fontMetrics()
                width = metrics.horizontalAdvance(label) + 16
                badge = QRectF(preview_width - width, 0, width, metrics.height() + 6)
                accent = canvas_colors().accent
                painter.setBrush(accent)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawRoundedRect(badge, 6, 6)
                painter.setPen(contrasting_text(accent))
                painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, label)
        finally:
            painter.end()

        preview = NodeDragPreviewItem(self._dragged_item_uuid, pixmap)
        scene = self.scene()
        if scene is not None:
            scene.addItem(preview)
        self._drag_preview = preview
        press_position = self._press_local_position or preview_rect.center()
        self._drag_preview_anchor = QPointF(
            (press_position.x() - preview_rect.left()) * preview_scale,
            (press_position.y() - preview_rect.top()) * preview_scale,
        )
        self._is_dragging = True
        self.setCursor(Qt.CursorShape.ClosedHandCursor)
        if self._dragged_item_uuid == self.node_id:
            self.setOpacity(DRAG_SOURCE_OPACITY)
        self.update()

    def update_drag_position(self, scene_position: QPointF) -> None:
        """Keep the preview and the target together during pointer moves and scrolling."""
        if self._drag_preview is None:
            return
        self._drag_preview.setPos(scene_position - self._drag_preview_anchor)
        self.drag_position_changed.emit(self.node_id, scene_position.x(), scene_position.y())

    def _paint_action(
        self,
        painter: QPainter,
        item: SequenceItem,
        foreground: QColor,
        secondary_text: QColor,
        *,
        emphasized: bool = False,
    ) -> None:
        self._paint_action_card(
            painter,
            item,
            QRectF(0.0, 0.0, NODE_WIDTH, NODE_HEIGHT),
            foreground,
            secondary_text,
            emphasized=emphasized,
        )

    def _paint_subworkflow(
        self,
        painter: QPainter,
        foreground: QColor,
        secondary_text: QColor,
        *,
        emphasized: bool,
    ) -> None:
        subworkflow = self.entry
        if not isinstance(subworkflow, SubworkflowBlock):
            return
        colors = canvas_colors()
        rect = QRectF(0.0, 0.0, NODE_WIDTH, NODE_HEIGHT)
        painter.setBrush(_card_brush(colors.surface, colors.accent, emphasized))
        border = STATUS_COLORS[SequenceItemStatus.RUNNING] if _entry_is_running(subworkflow) else colors.border
        border_width = 1.5 + self._execution_pulse_phase * 1.5
        painter.setPen(QPen(border, border_width))
        painter.drawRoundedRect(rect, NODE_RADIUS, NODE_RADIUS)
        _draw_svg_icon(
            painter,
            IconName.WORKFLOW,
            QRectF(14.0, 17.0, 22.0, 22.0),
            QColor("#3b82f6"),
        )
        painter.setPen(foreground)
        painter.setFont(canvas_font(emphasis=True))
        subworkflow_name_rect = QRectF(46.0, 5.0, NODE_WIDTH - 58.0, 25.0)
        painter.drawText(
            subworkflow_name_rect,
            Qt.AlignmentFlag.AlignVCenter,
            painter.fontMetrics().elidedText(
                subworkflow.name,
                Qt.TextElideMode.ElideRight,
                int(subworkflow_name_rect.width()),
            ),
        )
        painter.setPen(secondary_text)
        painter.setFont(canvas_font(secondary=True))
        painter.drawText(
            QRectF(46.0, 29.0, NODE_WIDTH - 58.0, 21.0),
            Qt.AlignmentFlag.AlignVCenter,
            "已跳过" if self.execution_skipped else f"{len(subworkflow.items)} 个节点",
        )

    def _paint_action_card(
        self,
        painter: QPainter,
        item: SequenceItem,
        rect: QRectF,
        foreground: QColor,
        secondary_text: QColor,
        *,
        emphasized: bool = False,
    ) -> None:
        del secondary_text
        colors = canvas_colors()
        painter.setBrush(_card_brush(colors.surface, colors.accent, emphasized))
        is_running = item.status is SequenceItemStatus.RUNNING
        border = STATUS_COLORS[item.status] if is_running else colors.border
        border_width = 1.5 + self._execution_pulse_phase * 1.5 if is_running else 1.5
        painter.setPen(QPen(border, border_width))
        painter.drawRoundedRect(rect, NODE_RADIUS, NODE_RADIUS)
        color = ACTION_COLORS.get(item.definition.type, QColor("#64748b"))
        _draw_svg_icon(
            painter,
            action_icon(item.definition),
            QRectF(rect.left() + 14.0, rect.top() + 18.0, 22.0, 22.0),
            color,
        )
        painter.setPen(foreground)
        painter.setFont(canvas_font(emphasis=True))
        action_name_rect = QRectF(
            rect.left() + 46.0,
            rect.top() + 13.0,
            rect.width() - 124.0,
            30.0,
        )
        painter.drawText(
            action_name_rect,
            Qt.AlignmentFlag.AlignVCenter,
            painter.fontMetrics().elidedText(
                item.definition.name,
                Qt.TextElideMode.ElideRight,
                int(action_name_rect.width()),
            ),
        )
        status_color = STATUS_COLORS[SequenceItemStatus.PENDING if self.execution_skipped else item.status]
        painter.setBrush(status_color)
        painter.setPen(Qt.PenStyle.NoPen)
        status_rect = QRectF(
            rect.right() - 72.0,
            rect.top() + 18.0,
            60.0,
            22.0,
        )
        painter.drawRoundedRect(
            status_rect,
            10.0,
            10.0,
        )
        painter.setPen(contrasting_text(status_color))
        painter.drawText(
            status_rect,
            Qt.AlignmentFlag.AlignCenter,
            "已跳过" if self.execution_skipped else STATUS_LABELS[item.status],
        )

    def _paint_fold_toggle(
        self, painter: QPainter, header: QRectF, color: QColor, node_id: str, collapsed: bool,
    ) -> None:
        painter.save()
        painter.translate(header.right() - FOLD_TOGGLE_WIDTH / 2, header.center().y())
        if self._fold_hovered == node_id:
            fill = QColor(color)
            fill.setAlpha(36)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawRoundedRect(QRectF(-13, -13, 26, 26), 7, 7)
        if collapsed:
            painter.rotate(-90)
        pen = QPen(color, 2.0)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        arrow = QPainterPath(QPointF(-5, -2.5))
        arrow.lineTo(0, 2.5)
        arrow.lineTo(5, -2.5)
        painter.drawPath(arrow)
        painter.restore()

    def _paint_loop(self, painter: QPainter, layout: LoopLayout) -> None:
        loop = layout.loop
        colors = canvas_colors()
        accent = colors.accent
        root = loop is self.entry
        hovered = self._is_hovered if root else self._fold_hovered == loop.uuid
        header_rect = layout.header
        card_left = header_rect.left()
        control = control_flow_colors(ControlFlowKind.LOOP)
        painter.setBrush(control.header)
        loop_running = _entry_is_running(loop)
        if loop_running:
            loop_border = STATUS_COLORS[SequenceItemStatus.RUNNING]
            loop_border_width = 1.5 + self._execution_pulse_phase * 1.5
        elif self._card_selected(loop.uuid):
            loop_border = accent
            loop_border_width = 2.0
        else:
            loop_border = QColor(control.accent)
            loop_border.setAlpha(180 if hovered else 96)
            loop_border_width = 1.5 if hovered else 1.0
        painter.setPen(QPen(loop_border, loop_border_width))
        painter.drawRoundedRect(header_rect, NODE_RADIUS, NODE_RADIUS)

        badge_rect = QRectF(card_left + 14.0, layout.top + 12.0, 24.0, 24.0)
        badge_fill = QColor(control.accent)
        badge_fill.setAlpha(48 if control.header.lightnessF() < 0.5 else 28)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(badge_fill)
        painter.drawRoundedRect(badge_rect, 6.0, 6.0)
        _draw_svg_icon(
            painter,
            IconName.LOOP,
            QRectF(card_left + 17.0, layout.top + 15.0, 18.0, 18.0),
            control.accent,
        )
        painter.setPen(control.header_text)
        painter.setFont(canvas_font(emphasis=True))
        text_width = header_rect.width() - 48.0 - FOLD_TOGGLE_WIDTH
        painter.drawText(
            QRectF(card_left + 48.0, layout.top + 7.0, text_width, 26.0),
            Qt.AlignmentFlag.AlignVCenter,
            "循环",
        )
        detail_font = canvas_font(secondary=True)
        painter.setFont(detail_font)
        progress = (
            f"第 {loop.current_iteration}/{loop.repeat_count} 轮"
            if loop.current_iteration
            else f"{loop.repeat_count} 次"
        )
        detail = "已跳过" if self.execution_skipped else f"{progress} · {len(loop.items)} 个节点"
        painter.drawText(
            QRectF(card_left + 48.0, layout.top + 31.0, text_width, 22.0),
            Qt.AlignmentFlag.AlignVCenter,
            QFontMetricsF(detail_font).elidedText(detail, Qt.TextElideMode.ElideRight, text_width),
        )
        self._paint_fold_toggle(painter, header_rect, control.accent, loop.uuid, layout.collapsed)
        if layout.collapsed:
            return

        footer_rect = layout.footer
        painter.setPen(control.path)
        painter.drawText(
            QRectF(layout.center_x + 24.0, header_rect.bottom() + 6.0, 90.0, LOOP_SECTION_GAP - 12.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            "循环体",
        )
        painter.setPen(QPen(colors.edge, 1.5))
        previous = header_rect.bottom()
        for row in layout.rows:
            painter.drawLine(QPointF(layout.center_x, previous), QPointF(layout.center_x, row.top()))
            previous = row.bottom()
        painter.drawLine(QPointF(layout.center_x, previous), QPointF(layout.center_x, footer_rect.top()))
        if self._editing_enabled:
            for index in range(len(loop.items) + 1):
                target = InsertionTarget(index, loop.uuid)
                self._paint_insert_marker(
                    painter, layout.marker_y(index), accent, center_x=layout.center_x,
                    active=self._drop_target == target,
                    active_phase=self._drop_pulse_phase,
                    hover_phase=self._insert_hover_for(target),
                )
        for index, child in enumerate(loop.items):
            self._paint_nested_card(painter, child, layout.child_rect(index))
        if not loop.items:
            hint = layout.child_rect(0)
            painter.fillRect(hint, colors.canvas)
            painter.setPen(colors.secondary_text)
            painter.drawText(hint, Qt.AlignmentFlag.AlignCenter, "循环体为空")

        painter.setBrush(control.footer)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(footer_rect, 20.0, 20.0)
        painter.setPen(control.footer_text)
        painter.setFont(detail_font)
        painter.drawText(footer_rect, Qt.AlignmentFlag.AlignCenter, "循环完成")
        self._paint_loop_paths(painter, layout, control.path)

    def _paint_parallel(self, painter: QPainter, layout: ParallelLayout) -> None:
        parallel = layout.entry
        colors = canvas_colors()
        accent = colors.accent
        control = control_flow_colors(ControlFlowKind.PARALLEL)
        header_rect = layout.header
        _, title = self._parallel_header_content(parallel)
        selected = self._card_selected(parallel.uuid)
        painter.setBrush(control.header)
        if parallel.uuid in self._conflicts:
            # The caller supplies the conflict outline; don't leave a second rim.
            painter.setPen(Qt.PenStyle.NoPen)
        elif _entry_is_running(parallel):
            painter.setPen(QPen(
                STATUS_COLORS[SequenceItemStatus.RUNNING],
                1.5 + self._execution_pulse_phase * 1.5,
            ))
        else:
            painter.setPen(QPen(accent if selected else control.accent, 1.5))
        painter.drawRoundedRect(header_rect, NODE_RADIUS, NODE_RADIUS)
        icon_rect = QRectF(
            header_rect.left() + PARALLEL_HEADER_PADDING,
            layout.top + (PARALLEL_HEADER_HEIGHT - PARALLEL_HEADER_ICON_SIZE) / 2,
            PARALLEL_HEADER_ICON_SIZE, PARALLEL_HEADER_ICON_SIZE,
        )
        _draw_svg_icon(painter, IconName.WORKFLOW, icon_rect, control.accent)
        painter.setPen(control.header_text)
        painter.setFont(canvas_font(emphasis=True))
        title_rect = QRectF(header_rect)
        title_rect.setLeft(icon_rect.right() + PARALLEL_HEADER_ICON_GAP)
        title_rect.setRight(header_rect.right() - FOLD_TOGGLE_WIDTH)
        painter.drawText(title_rect, Qt.AlignmentFlag.AlignVCenter, title)
        self._paint_fold_toggle(painter, header_rect, control.accent, parallel.uuid, layout.collapsed)
        if layout.collapsed:
            return

        footer_rect = layout.footer
        self._paint_parallel_paths(painter, layout)
        for branch_index, branch in enumerate(parallel.branches):
            lane = layout.lanes[branch_index]
            rect, label, state_color = self._parallel_branch_label(branch_index, branch, layout)
            painter.setBrush(state_color or control.header)
            painter.setPen(QPen(state_color or control.accent, 1.0))
            painter.drawRoundedRect(rect, NODE_RADIUS, NODE_RADIUS)
            painter.setPen(contrasting_text(state_color) if state_color else control.header_text)
            painter.setFont(canvas_font(emphasis=True, secondary=True))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)
            if self._editing_enabled:
                for index in range(len(branch.items) + 1):
                    target = InsertionTarget(index, parallel.uuid, branch.branch_id)
                    self._paint_insert_marker(
                        painter,
                        lane.marker_y(index),
                        accent,
                        center_x=lane.center_x,
                        active=self._drop_target == target,
                        active_phase=self._drop_pulse_phase,
                        hover_phase=self._insert_hover_for(target),
                    )
            if not branch.items:
                area = QRectF(
                    lane.left, lane.body_top, lane.width, PARALLEL_CHILD_HEIGHT,
                )
                painter.setFont(canvas_font(secondary=True))
                painter.setPen(colors.secondary_text)
                painter.drawText(area, Qt.AlignmentFlag.AlignCenter, "点击 + 或拖入节点")
            for child, rect in zip(branch.items, lane.rows, strict=True):
                self._paint_nested_card(painter, child, rect)

        painter.setBrush(control.footer)
        painter.setPen(QPen(control.accent, 1.0))
        painter.drawRoundedRect(footer_rect, NODE_RADIUS, NODE_RADIUS)
        painter.setPen(control.footer_text)
        painter.setFont(canvas_font(emphasis=True, secondary=True))
        painter.drawText(footer_rect, Qt.AlignmentFlag.AlignCenter, "并行汇合")

    def _paint_nested_card(
        self, painter: QPainter, child: SequenceEntry, rect: QRectF,
    ) -> None:
        painter.save()
        if self._is_dragging and self._card_selected(child.uuid):
            self._paint_drag_source_backdrop(painter, rect)
            painter.setOpacity(DRAG_SOURCE_OPACITY)
        if isinstance(child, LoopBlock):
            self._paint_loop(painter, self._loops[child.uuid])
        elif isinstance(child, ParallelBlock):
            self._paint_parallel(painter, self._parallels[child.uuid])
        else:
            colors = canvas_colors()
            self._paint_compact_entry_card(
                painter, child, rect, colors.text, colors.secondary_text,
                emphasized=self._card_selected(child.uuid),
            )
        if child.uuid in self._conflicts:
            self._outline_conflict(painter, self._layout.cards[child.uuid].header)
        painter.restore()

    def _paint_compact_entry_card(
        self,
        painter: QPainter,
        entry: SequenceItem | SubworkflowBlock,
        rect: QRectF,
        foreground: QColor,
        secondary_text: QColor,
        *,
        emphasized: bool = False,
    ) -> None:
        if isinstance(entry, SequenceItem):
            self._paint_action_card(
                painter,
                entry,
                rect,
                foreground,
                secondary_text,
                emphasized=emphasized,
            )
            return
        colors = canvas_colors()
        painter.setBrush(_card_brush(colors.canvas, colors.accent, emphasized))
        painter.setPen(QPen(colors.accent if emphasized else colors.border, 1.5))
        painter.drawRoundedRect(rect, NODE_RADIUS, NODE_RADIUS)
        painter.setPen(foreground)
        painter.setFont(canvas_font(emphasis=True, secondary=True))
        label = f"子流程 · {entry.name}"
        count = f"{len(entry.items)} 个节点"
        painter.drawText(
            QRectF(rect.left() + 12.0, rect.top() + 6.0, rect.width() - 24.0, 24.0),
            Qt.AlignmentFlag.AlignVCenter,
            painter.fontMetrics().elidedText(
                label, Qt.TextElideMode.ElideRight, int(rect.width() - 24)
            ),
        )
        painter.setPen(secondary_text)
        painter.setFont(canvas_font(secondary=True))
        painter.drawText(
            QRectF(rect.left() + 12.0, rect.top() + 32.0, rect.width() - 24.0, 22.0),
            Qt.AlignmentFlag.AlignVCenter,
            count,
        )

    @staticmethod
    def _paint_drag_source_backdrop(painter: QPainter, rect: QRectF) -> None:
        """Occlude container paths before painting a faded nested drag source."""
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(canvas_colors().canvas)
        painter.drawRoundedRect(rect, NODE_RADIUS, NODE_RADIUS)
        painter.restore()

    @staticmethod
    def _paint_parallel_paths(painter: QPainter, layout: ParallelLayout) -> None:
        header_rect, footer_rect = layout.header, layout.footer
        lane_bottom = layout.lane_bottom
        paths = QPainterPath()
        for branch, lane in zip(layout.entry.branches, layout.lanes, strict=True):
            branch_center = lane.center_x
            paths.addPath(_parallel_connector(
                QPointF(header_rect.center().x(), header_rect.bottom()),
                QPointF(branch_center, layout.branch_top),
            ))
            # Leave the empty-branch hint clear without painting a background.
            if not branch.items:
                paths.lineTo(branch_center, lane.body_top)
                paths.moveTo(branch_center, lane.body_top + PARALLEL_CHILD_HEIGHT)
            # Draw only the gaps. Every nested control owns its internal paths.
            for rect in lane.rows:
                paths.lineTo(branch_center, rect.top())
                paths.moveTo(branch_center, rect.bottom())
            paths.lineTo(branch_center, lane_bottom)
            paths.addPath(_parallel_connector(
                QPointF(branch_center, lane_bottom),
                QPointF(footer_rect.center().x(), footer_rect.top()),
            ))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        color = control_flow_colors(ControlFlowKind.PARALLEL).path
        color.setAlphaF(0.72)
        pen = QPen(color, 1.8)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawPath(paths)

    @staticmethod
    def _paint_insert_marker(
        painter: QPainter,
        center_y: float,
        accent: QColor,
        *,
        center_x: float = LOOP_NODE_WIDTH / 2.0,
        active: bool = False,
        active_phase: float = 0.0,
        hover_phase: float = 0.0,
    ) -> None:
        if active:
            glow = QColor("#16a34a")
            glow.setAlphaF(0.20 + active_phase * 0.16)
            painter.setBrush(glow)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(
                QPointF(center_x, center_y),
                20.0 + active_phase * 3.0,
                20.0 + active_phase * 3.0,
            )
        if hover_phase > 0.0 and not active:
            glow = QColor(accent)
            glow.setAlphaF(0.10 + hover_phase * 0.10)
            painter.setBrush(glow)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(
                QPointF(center_x, center_y),
                18.0 + hover_phase * 3.0,
                18.0 + hover_phase * 3.0,
            )
        painter.setBrush(QColor("#16a34a") if active else accent)
        painter.setPen(Qt.PenStyle.NoPen)
        radius = 17.0 + active_phase * 2.0 if active else 15.0 + hover_phase * 2.0
        painter.drawEllipse(QPointF(center_x, center_y), radius, radius)
        painter.setPen(QPen(QColor("#ffffff"), 2.0))
        painter.drawLine(
            QPointF(center_x - 6.0, center_y),
            QPointF(center_x + 6.0, center_y),
        )
        painter.drawLine(
            QPointF(center_x, center_y - 6.0),
            QPointF(center_x, center_y + 6.0),
        )

    @staticmethod
    def _paint_loop_paths(painter: QPainter, layout: LoopLayout, color: QColor) -> None:
        header, footer = layout.header, layout.footer
        top, bottom = header.center().y(), footer.center().y()
        # Keep bends near the ports: one long cubic crosses the last few cards
        # when a loop grows to many rows.
        widest = max((rect.width() for rect in layout.rows), default=header.width())
        wide = widest > header.width()
        bend = 36.0 if wide else min(80.0, (bottom - top) / 2)
        gutter = (layout.bounds.width() - header.width()) / 2
        reach = (layout.bounds.width() + max(header.width(), widest)) / 4
        surface = canvas_colors().canvas
        path_color = QColor(color)
        path_color.setAlpha(205 if surface.lightnessF() < 0.5 else 175)
        painter.setFont(canvas_font(secondary=True))
        for direction, label, style in (
            (-1, "下一次", Qt.PenStyle.DashLine),
            (1, "达到次数", Qt.PenStyle.SolidLine),
        ):
            start = QPointF(layout.center_x + direction * header.width() / 2, top)
            end = QPointF(layout.center_x + direction * footer.width() / 2, bottom)
            rail = layout.center_x + direction * reach
            path = QPainterPath(start)
            if wide:
                path.lineTo(rail - direction * bend, top)
            path.quadTo(rail, top, rail, top + bend)
            path.lineTo(rail, bottom - bend)
            if wide:
                path.quadTo(rail, bottom, rail - direction * bend, bottom)
                path.lineTo(end)
            else:
                path.quadTo(rail, bottom, end.x(), bottom)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(path_color, 1.5, style))
            painter.drawPath(path)

            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(path_color)
            painter.drawEllipse(start, 2.5, 2.5)
            painter.drawEllipse(end, 2.5, 2.5)
            span = min(88.0, gutter - 4)
            label_x = (rail + start.x()) / 2 if wide else rail
            caption = QRectF(label_x - span / 2, top + 15, span, 24)
            painter.setBrush(surface)
            painter.drawRoundedRect(caption, 5.0, 5.0)
            painter.setPen(path_color)
            painter.drawText(caption, Qt.AlignmentFlag.AlignCenter, label)

    def _card_at(self, position: QPointF) -> tuple[SequenceEntry, QRectF]:
        """Return the draggable entry and the bounds of its entire preview."""
        for card in self._layout.cards.values():
            if card.header.contains(position):
                return card.entry, card.bounds
        return self.entry, self.boundingRect()

    def item_uuid_at(self, position: QPointF) -> str:
        """Resolve the entry represented at a local position."""
        return self._card_at(position)[0].uuid

    def context_item_uuid_at(self, position: QPointF) -> str | None:
        """Only a card or its header can open a destructive node menu."""
        entry, _ = self._card_at(position)
        if entry is self.entry and not self._header_rect().contains(position):
            return None
        return entry.uuid

    def tooltip_at(self, position: QPointF) -> str:
        """Resolve tooltip content for the concrete card below a local pointer."""
        if (fold_id := self._fold_at(position)) is not None:
            return f"{self.fold_label_for(fold_id)}（仅改变画布显示）"
        if self._insert_target_at(position) is not None:
            return _INSERT_ACTION_TOOLTIP
        if label := self._branch_label_at(position):
            layout, index = label
            name = layout.entry.branches[index].name or f"分支 {index + 1}"
            return f"{name} · 双击进入分支"
        entry, _ = self._card_at(position)
        if conflict := self._conflicts.get(entry.uuid):
            return conflict
        if entry is not self.entry and isinstance(entry, (LoopBlock, ParallelBlock)):
            return f"{self._tooltip_for_entry(entry)}\n双击进入所在分支或循环体编辑"
        return self._tooltip_for_entry(entry)

    def drop_target_at(self, position: QPointF) -> InsertionTarget | None:
        return self._layout.drop_target(position) if self._editing_enabled else None

    def insertion_center(self, target: InsertionTarget) -> QPointF:
        """Scene position of a visible inline +, using the same layout as paint."""
        owner = target.container_id
        if owner is None:
            raise ValueError("A root marker is not part of a node")
        if target.branch_id is None:
            loop = self._loops[owner]
            return self.mapToScene(QPointF(loop.center_x, loop.marker_y(target.index)))
        block = self._parallels[owner]
        for branch, lane in zip(block.entry.branches, block.lanes, strict=True):
            if branch.branch_id == target.branch_id:
                return self.mapToScene(QPointF(lane.center_x, lane.marker_y(target.index)))
        raise ValueError("Insertion branch is not visible")

    def parallel_drop_target(self, position: QPointF) -> tuple[str, int] | None:
        target = self.drop_target_at(position)
        if target is None or target.branch_id is None:
            return None
        return target.branch_id, target.index

    def _parallel_marker_y(self, index: int, branch_index: int = 0) -> float:
        return self._lanes[branch_index].marker_y(index)

    def _parallel_insertion_at(self, position: QPointF) -> tuple[str, int] | None:
        target = self._insert_target_at(position)
        if target is None or target.branch_id is None:
            return None
        return target.branch_id, target.index

    def loop_target_at(self, position: QPointF) -> InsertionTarget | None:
        target = self.drop_target_at(position)
        return target if target is not None and target.branch_id is None else None

    def loop_drop_target(self, position: QPointF) -> int | None:
        target = self.loop_target_at(position)
        return target.index if target is not None else None

    def _loop_insertion_index_at(self, position: QPointF) -> int | None:
        target = self._insert_target_at(position)
        return target.index if target is not None and target.branch_id is None else None

    def hoverEnterEvent(self, event: QGraphicsSceneHoverEvent) -> None:  # noqa: N802
        self._is_hovered = True
        self.update()
        super().hoverEnterEvent(event)

    def hoverMoveEvent(self, event: QGraphicsSceneHoverEvent) -> None:  # noqa: N802
        over_toggle = self._fold_at(event.pos())
        if self._fold_hovered != over_toggle:
            self._fold_hovered = over_toggle
            self.setCursor(Qt.CursorShape.PointingHandCursor if over_toggle else Qt.CursorShape.OpenHandCursor)
            self.update()
        target = self._insert_target_at(event.pos())
        self._set_hovered_insert_target(target)
        self.setToolTip(_INSERT_ACTION_TOOLTIP if target is not None else self.tooltip_at(event.pos()))
        super().hoverMoveEvent(event)

    def hoverLeaveEvent(self, event: QGraphicsSceneHoverEvent) -> None:  # noqa: N802
        self._is_hovered = False
        self._fold_hovered = None
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.update()
        self._set_hovered_insert_target(None)
        self.setToolTip(self._tooltip())
        super().hoverLeaveEvent(event)

    def _insert_target_at(self, position: QPointF) -> InsertionTarget | None:
        return self._layout.marker_at(position) if self._editing_enabled else None

    def _set_hovered_insert_target(self, target: InsertionTarget | None) -> None:
        if self._hovered_insert_target == target:
            return
        self._hovered_insert_target = target
        self._insert_hover_animation.stop()
        self._insert_hover_animation.setStartValue(self._insert_hover_phase)
        self._insert_hover_animation.setEndValue(1.0 if target is not None else 0.0)
        self._insert_hover_animation.start()
        self.update()

    def _on_insert_hover_value_changed(self, value: object) -> None:
        if isinstance(value, (int, float)):
            self._insert_hover_phase = float(value)
            self.update()

    def _insert_hover_for(self, target: InsertionTarget) -> float:
        return self._insert_hover_phase if self._hovered_insert_target == target else 0.0

    def _tooltip(self) -> str:
        return self._tooltip_for_entry(self.entry)

    @staticmethod
    def _tooltip_for_entry(entry: SequenceEntry) -> str:
        if isinstance(entry, SubworkflowBlock):
            return f"子流程: {entry.name}\n{len(entry.items)} 个节点，双击进入编辑"
        if isinstance(entry, LoopBlock):
            return (
                f"循环 {entry.repeat_count} 次\n"
                f"{len(entry.items)} 个动作，共 {entry.total_steps} 步"
            )
        if isinstance(entry, ParallelBlock):
            action_count = sum(len(branch.items) for branch in entry.branches)
            return (
                f"并行 · {len(entry.branches)} 个分支\n"
                f"共 {action_count} 个控制流节点，全部分支完成后汇合"
            )
        parameters = ", ".join(
            f"{name}={value}" for name, value in list(entry.definition.parameters.items())[:5]
        )
        return f"{entry.definition.name}\n{parameters or '无参数'}"


class StartEndItem(QGraphicsObject):
    def __init__(self, label: str, color: QColor) -> None:
        super().__init__()
        self._label = label
        self._color = color
        self._is_hovered = False
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.setAcceptHoverEvents(True)

    def boundingRect(self) -> QRectF:  # noqa: N802
        return QRectF(0.0, 0.0, 120.0, 42.0)

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionGraphicsItem,
        widget: QWidget | None = None,
    ) -> None:
        del option, widget
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        fill = self._color.lighter(108) if self._is_hovered else self._color
        painter.setBrush(fill)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(self.boundingRect(), 20.0, 20.0)
        painter.setPen(QColor("#ffffff"))
        painter.setFont(canvas_font(emphasis=True))
        painter.drawText(self.boundingRect(), Qt.AlignmentFlag.AlignCenter, self._label)

    def hoverEnterEvent(self, event: QGraphicsSceneHoverEvent) -> None:  # noqa: N802
        self._is_hovered = True
        self.update()
        event.accept()

    def hoverLeaveEvent(self, event: QGraphicsSceneHoverEvent) -> None:  # noqa: N802
        self._is_hovered = False
        self.update()
        event.accept()


class InsertionItem(QGraphicsObject):
    insert_requested = Signal(int)

    def __init__(self, index: int) -> None:
        super().__init__()
        self._index = index
        self._is_pressed = False
        self._is_drop_target_active = False
        self._target_label = ""
        self._is_hovered = False
        self._hover_phase = 0.0
        self._hover_animation = QVariantAnimation(self)
        self._hover_animation.setDuration(INSERT_HOVER_TRANSITION_MS)
        self._hover_animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._hover_animation.valueChanged.connect(self._on_hover_value_changed)
        self._pulse_phase = 0.0
        self._pulse_animation = QVariantAnimation(self)
        self._pulse_animation.setDuration(INSERT_TARGET_PULSE_DURATION_MS)
        self._pulse_animation.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._pulse_animation.setKeyValueAt(0.0, 0.0)
        self._pulse_animation.setKeyValueAt(0.5, 1.0)
        self._pulse_animation.setKeyValueAt(1.0, 0.0)
        self._pulse_animation.setLoopCount(-1)
        self._pulse_animation.valueChanged.connect(self._on_pulse_value_changed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAcceptedMouseButtons(Qt.MouseButton.LeftButton)
        self.setAcceptHoverEvents(True)
        self.setToolTip(_INSERT_ACTION_TOOLTIP)

    @property
    def index(self) -> int:
        return self._index

    @property
    def is_drop_target_active(self) -> bool:
        return self._is_drop_target_active

    @property
    def target_label(self) -> str:
        return self._target_label

    @property
    def is_pulsing(self) -> bool:
        return self._pulse_animation.state() == QAbstractAnimation.State.Running

    @property
    def is_hovered(self) -> bool:
        return self._is_hovered

    @property
    def hover_phase(self) -> float:
        return self._hover_phase

    def boundingRect(self) -> QRectF:  # noqa: N802
        right_edge = INSERT_TARGET_SIZE + INSERT_TARGET_HINT_WIDTH + 16.0
        total_width = 2.0 * (right_edge - INSERT_TARGET_SIZE / 2.0)
        return QRectF(
            (INSERT_TARGET_SIZE - total_width) / 2.0,
            -8.0,
            total_width,
            INSERT_TARGET_SIZE + 16.0,
        )

    def shape(self) -> QPainterPath:
        path = QPainterPath()
        path.addEllipse(QRectF(0.0, 0.0, INSERT_TARGET_SIZE, INSERT_TARGET_SIZE))
        return path

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionGraphicsItem,
        widget: QWidget | None = None,
    ) -> None:
        del option, widget
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors = canvas_colors()
        center = QPointF(INSERT_TARGET_SIZE / 2.0, INSERT_TARGET_SIZE / 2.0)
        if self._is_drop_target_active or self._hover_phase > 0.0:
            glow = QColor(colors.accent)
            glow.setAlphaF(
                0.08 * self._hover_phase
                + (0.20 + self._pulse_phase * 0.16 if self._is_drop_target_active else 0.0)
            )
            glow_radius = 18.0 + self._hover_phase * 3.0
            if self._is_drop_target_active:
                glow_radius = 20.0 + self._pulse_phase * 3.0
            painter.setBrush(glow)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(center, glow_radius, glow_radius)

        core_radius = 15.0
        core_radius += self._hover_phase * 2.0
        if self._is_drop_target_active:
            core_radius += 1.5 + self._pulse_phase * 1.5
        painter.setBrush(colors.accent)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(center, core_radius, core_radius)
        painter.setPen(QPen(QColor("#ffffff"), 2.0))
        painter.drawLine(
            QPointF(center.x() - 6.0, center.y()),
            QPointF(center.x() + 6.0, center.y()),
        )
        painter.drawLine(
            QPointF(center.x(), center.y() - 6.0),
            QPointF(center.x(), center.y() + 6.0),
        )

        hint_label = self._target_label if self._is_drop_target_active else "添加动作"
        hint_opacity = 1.0 if self._is_drop_target_active else self._hover_phase
        if hint_label and hint_opacity > 0.0:
            hint_rect = QRectF(
                INSERT_TARGET_SIZE + 8.0,
                7.0,
                INSERT_TARGET_HINT_WIDTH,
                30.0,
            )
            painter.save()
            painter.setOpacity(hint_opacity)
            painter.setBrush(colors.surface)
            painter.setPen(QPen(colors.accent, 1.25))
            painter.drawRoundedRect(hint_rect, 8.0, 8.0)
            painter.setPen(colors.text)
            painter.setFont(canvas_font(secondary=True))
            painter.drawText(
                hint_rect.adjusted(10.0, 0.0, -8.0, 0.0),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                hint_label,
            )
            painter.restore()

    def set_drop_target_active(self, active: bool, label: str = "") -> None:
        normalized_label = label.strip() if active else ""
        if self._is_drop_target_active == active and self._target_label == normalized_label:
            return
        self._is_drop_target_active = active
        self._target_label = normalized_label
        self._refresh_z_value()
        if active:
            self._pulse_animation.start()
        else:
            self._pulse_animation.stop()
            self._pulse_phase = 0.0
        self.update()

    def hoverEnterEvent(self, event: QGraphicsSceneHoverEvent) -> None:  # noqa: N802
        self._set_hovered(True)
        event.accept()

    def hoverLeaveEvent(self, event: QGraphicsSceneHoverEvent) -> None:  # noqa: N802
        self._set_hovered(False)
        event.accept()

    def _set_hovered(self, hovered: bool) -> None:
        if self._is_hovered == hovered:
            return
        self._is_hovered = hovered
        self._hover_animation.stop()
        self._hover_animation.setStartValue(self._hover_phase)
        self._hover_animation.setEndValue(1.0 if hovered else 0.0)
        self._hover_animation.start()
        self._refresh_z_value()

    def _refresh_z_value(self) -> None:
        self.setZValue(50.0 if self._is_drop_target_active else 30.0 if self._is_hovered else 0.0)

    def _on_hover_value_changed(self, value: object) -> None:
        if isinstance(value, (int, float)):
            self._hover_phase = float(value)
            self.update()

    def _on_pulse_value_changed(self, value: object) -> None:
        if isinstance(value, (int, float)):
            self._pulse_phase = float(value)
            self.update()

    def mousePressEvent(self, event: QGraphicsSceneMouseEvent) -> None:  # noqa: N802
        if event.button() is not Qt.MouseButton.LeftButton:
            event.ignore()
            return
        self._is_pressed = True
        event.accept()

    def mouseReleaseEvent(self, event: QGraphicsSceneMouseEvent) -> None:  # noqa: N802
        should_insert = self._is_pressed and self.shape().contains(event.pos())
        self._is_pressed = False
        if should_insert:
            self.insert_requested.emit(self._index)
        event.accept()
