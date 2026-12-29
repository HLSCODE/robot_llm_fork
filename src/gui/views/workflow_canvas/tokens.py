"""Shared visual and interaction tokens for the workflow canvas.

Neutral colors are derived from the active Qt palette so the canvas follows
light, dark and high-contrast system themes. Fixed colors are reserved for
domain categories and semantic states.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication

from ....domain.action_schema import (
    MENISCUS_SIMULATION_RESULT,
    MENISCUS_SIMULATION_RESULTS,
    simulates_meniscus,
)
from ....domain.models import ActionDefinition, ActionType, SequenceItemStatus


CANVAS_MARGIN = 24.0
NODE_WIDTH = 232.0
NODE_HEIGHT = 58.0
FOLD_TOGGLE_WIDTH = 40.0
LOOP_HEADER_HEIGHT = 58.0
LOOP_NODE_WIDTH = 416.0
LOOP_CHILD_HEIGHT = 58.0
LOOP_CHILD_GAP = 36.0
LOOP_SECTION_GAP = 36.0
LOOP_FOOTER_WIDTH = 116.0
LOOP_FOOTER_HEIGHT = 38.0
MAX_VISIBLE_LOOP_CHILDREN = 5
PARALLEL_HEADER_HEIGHT = 42.0
PARALLEL_HEADER_PADDING = 16.0
PARALLEL_HEADER_ICON_SIZE = 18.0
PARALLEL_HEADER_ICON_GAP = 8.0
PARALLEL_SECTION_GAP = 36.0
PARALLEL_BRANCH_WIDTH = 220.0
PARALLEL_BRANCH_GAP = 12.0
PARALLEL_BRANCH_PADDING = 12.0
PARALLEL_BRANCH_TOP = PARALLEL_HEADER_HEIGHT + PARALLEL_SECTION_GAP
PARALLEL_BRANCH_BAR_HEIGHT = 32.0
PARALLEL_BRANCH_LABEL_PADDING = 12.0
PARALLEL_BRANCH_LABEL_MAX_WIDTH = PARALLEL_BRANCH_WIDTH - 2 * PARALLEL_BRANCH_PADDING
PARALLEL_CHILD_HEIGHT = 58.0
PARALLEL_CHILD_GAP = 36.0
PARALLEL_BRANCH_HEADER_HEIGHT = PARALLEL_BRANCH_BAR_HEIGHT + PARALLEL_CHILD_GAP
PARALLEL_FOOTER_HEIGHT = 36.0
PARALLEL_BODY_TOP = PARALLEL_BRANCH_TOP + PARALLEL_BRANCH_HEADER_HEIGHT
PARALLEL_ROW_HEIGHT = PARALLEL_CHILD_HEIGHT + PARALLEL_CHILD_GAP
NODE_GAP = 40.0
INSERT_TARGET_SIZE = 44.0
MIN_SCALE = 0.45
MAX_SCALE = 2.0
FIT_PADDING = 24.0
TOUCH_TARGET_SIZE = 44
TOOLBAR_SPACING = 8
NODE_RADIUS = 10.0
NODE_DRAG_THRESHOLD = 8.0
MOVE_PREVIEW_DELAY_MS = 90
MOVE_RETARGET_DELAY_MS = 32
MOVE_REFLOW_MS = 170
MOVE_HIGHLIGHT_MS = 320
INSERT_TARGET_ACTIVATION_DISTANCE = 88.0
INSERT_TARGET_HINT_WIDTH = 142.0
INSERT_TARGET_PULSE_DURATION_MS = 840
HOVER_TRANSITION_MS = 140
INSERT_HOVER_TRANSITION_MS = HOVER_TRANSITION_MS
EXECUTION_PULSE_DURATION_MS = 1100


@dataclass(frozen=True, slots=True)
class CanvasColors:
    surface: QColor
    canvas: QColor
    text: QColor
    secondary_text: QColor
    border: QColor
    accent: QColor
    edge: QColor


@dataclass(frozen=True, slots=True)
class SubworkflowColors:
    surface: QColor
    border: QColor
    accent: QColor


def subworkflow_colors(palette: QPalette | None = None) -> SubworkflowColors:
    """Cyan identifies a task snapshot; blue remains reserved for selection."""
    active = QApplication.palette() if palette is None else palette
    if active.color(QPalette.ColorRole.Window).lightnessF() < 0.5:
        return SubworkflowColors(QColor("#102d3b"), QColor("#26778d"), QColor("#67d9ed"))
    return SubworkflowColors(QColor("#ecfafd"), QColor("#4296ad"), QColor("#075e74"))


class ControlFlowKind(str, Enum):
    """Visual category for nodes that govern execution rather than perform work."""

    LOOP = "loop"
    PARALLEL = "parallel"


@dataclass(frozen=True, slots=True)
class ControlFlowColors:
    header: QColor
    header_text: QColor
    accent: QColor
    path: QColor
    footer: QColor
    footer_text: QColor


def canvas_colors(palette: QPalette | None = None) -> CanvasColors:
    active = QApplication.palette() if palette is None else palette
    return CanvasColors(
        surface=active.color(QPalette.ColorRole.Base),
        canvas=active.color(QPalette.ColorRole.Window),
        text=active.color(QPalette.ColorRole.Text),
        secondary_text=active.color(QPalette.ColorRole.PlaceholderText),
        border=active.color(QPalette.ColorRole.Mid),
        accent=active.color(QPalette.ColorRole.Highlight),
        edge=active.color(QPalette.ColorRole.Mid),
    )


def control_flow_colors(
    kind: ControlFlowKind,
    palette: QPalette | None = None,
) -> ControlFlowColors:
    """Return theme-aware semantic colors for one control-flow container."""
    active = QApplication.palette() if palette is None else palette
    is_dark = active.color(QPalette.ColorRole.Window).lightnessF() < 0.5
    if kind is ControlFlowKind.LOOP:
        return ControlFlowColors(
            header=QColor("#332b19" if is_dark else "#fffbeb"),
            header_text=QColor("#fde68a" if is_dark else "#713f12"),
            accent=QColor("#fbbf24" if is_dark else "#d97706"),
            path=QColor("#eab308" if is_dark else "#b45309"),
            footer=QColor("#334155" if is_dark else "#e2e8f0"),
            footer_text=QColor("#f8fafc" if is_dark else "#334155"),
        )
    surface = QColor("#302446" if is_dark else "#f3e8ff")
    text = QColor("#e9d5ff" if is_dark else "#581c87")
    return ControlFlowColors(
        header=surface,
        header_text=text,
        accent=QColor("#a78bfa" if is_dark else "#7c3aed"),
        path=QColor("#8b5cf6" if is_dark else "#6d28d9"),
        footer=surface,
        footer_text=text,
    )


def canvas_font(*, emphasis: bool = False, secondary: bool = False) -> QFont:
    font = QFont(QApplication.font())
    point_size = font.pointSizeF()
    if point_size > 0:
        font.setPointSizeF(max(9.0, point_size - (1.0 if secondary else 0.0)))
    font.setBold(emphasis)
    return font


def contrasting_text(background: QColor) -> QColor:
    """Return readable black/white text for a semantic background color."""
    linear_luminance = (
        0.2126 * background.redF() + 0.7152 * background.greenF() + 0.0722 * background.blueF()
    )
    return QColor("#111827") if linear_luminance > 0.58 else QColor("#ffffff")


SIMULATION_BADGE = QColor("#fbbf24")


def is_simulated_detection(action: ActionDefinition) -> bool:
    return action.type is ActionType.VISION_MENISCUS and simulates_meniscus(action.parameters)


def simulated_detection_hint(action: ActionDefinition) -> str:
    if not is_simulated_detection(action):
        return ""
    mode = action.parameters.get(MENISCUS_SIMULATION_RESULT, "random")
    label = MENISCUS_SIMULATION_RESULTS.get(str(mode), "模拟返回选项无效")
    return f"{label}，不采集图像"


def action_display_name(action: ActionDefinition) -> str:
    return f"【模拟】{action.name}" if is_simulated_detection(action) else action.name


ACTION_COLORS = {
    ActionType.MOVE: QColor("#6366f1"),
    ActionType.BASE_MOVE: QColor("#ef4444"),
    ActionType.MANIPULATE: QColor("#f97316"),
    ActionType.WAIT: QColor("#f59e0b"),
    ActionType.INSPECT: QColor("#10b981"),
    ActionType.CHANGE_GUN: QColor("#8b5cf6"),
    ActionType.VISION_CAPTURE: QColor("#0ea5e9"),
    ActionType.VISION_MENISCUS: QColor("#0891b2"),
    ActionType.VISION_RELOCALIZE: QColor("#06b6d4"),
    ActionType.TRAJECTORY: QColor("#14b8a6"),
    ActionType.CENTRIFUGE_TRANSFER: QColor("#f97316"),
    ActionType.SHAKER_TRANSFER: QColor("#a855f7"),
}

STATUS_LABELS = {
    SequenceItemStatus.PENDING: "等待",
    SequenceItemStatus.RUNNING: "执行中",
    SequenceItemStatus.SUCCESS: "完成",
    SequenceItemStatus.FAILED: "失败",
}

STATUS_COLORS = {
    SequenceItemStatus.PENDING: QColor("#64748b"),
    SequenceItemStatus.RUNNING: QColor("#f59e0b"),
    SequenceItemStatus.SUCCESS: QColor("#16a34a"),
    SequenceItemStatus.FAILED: QColor("#dc2626"),
}

PARALLEL_BRANCH_STYLES: dict[str, tuple[QColor | None, str]] = {
    "pending": (None, "等待"),
    "started": (QColor("#2563eb"), "执行中"),
    "completed": (STATUS_COLORS[SequenceItemStatus.SUCCESS], "完成"),
    "failed": (STATUS_COLORS[SequenceItemStatus.FAILED], "失败"),
    "cancelled": (QColor("#64748b"), "已取消"),
}
