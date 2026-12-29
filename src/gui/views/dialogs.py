from __future__ import annotations

from ...persistence.user_frames import UserFrames
from ...geometry.pose_compensation import invert_transform, matmul, matrix_to_pose, pose_to_matrix

import json
import logging
import math
from collections.abc import Callable, Sequence
from typing import Any
from uuid import uuid4

from PySide6.QtCore import QObject, QSize, Qt, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSpinBox,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ...domain.action_schema import (
    ActionFieldSchema,
    ActionTypeSchema,
    MENISCUS_SIMULATION,
    get_action_schema,
    get_action_fields,
    validate_action_parameters,
    pending_target_fields,
)
from ...domain.arm_names import normalize_arm_name
from ...domain.holes import AUTO_SHAKER_HOLE, REMOTE_SHAKER_HOLE
from ...devices.runtime.arm_models import ArmState
from ...domain.models import ActionDefinition, ActionType
from ...domain.outputs import NodeOutput, supports_action_output
from .node_output import NodeOutputEditor
from ...application.end_effectors import ToolPresentation
from ...application.shaker_choices import ShakerChoices
from ..app_dialogs import (
    AppDialog,
    ask_confirmation,
    create_dialog_button_box,
    show_warning,
)
from ..application_lifecycle import register_gui_background_thread
from ..icons import IconName
from ..theme import set_theme_role
from ..toolbars import IconToolButton


class WorkflowSaveDialog(AppDialog):
    """Name a workflow and explicitly opt it into remote task execution."""

    def __init__(self, name: str, *, allow_remote: bool = False, parent: QWidget | None = None,
                 edit_properties: bool = False) -> None:
        super().__init__(parent)
        self.setWindowTitle("编辑任务属性" if edit_properties else "另存为流程")
        self.setMinimumWidth(380)
        self.content_layout.addWidget(QLabel("流程名称：" if edit_properties else "流程名称（同名将覆盖）："))
        self.name_edit = QLineEdit(name)
        self.name_edit.selectAll()
        self.content_layout.addWidget(self.name_edit)
        self.allow_remote_checkbox = QCheckBox("允许远程调用")
        self.allow_remote_checkbox.setChecked(allow_remote)
        self.allow_remote_checkbox.setToolTip("启用后，远程客户端才能发现和执行此任务；仍需通过服务端权限与设备检查。")
        self.content_layout.addWidget(self.allow_remote_checkbox)
        buttons = QHBoxLayout()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        save = QPushButton("保存")
        save.setDefault(True)
        set_theme_role(save, "primary")
        save.clicked.connect(self.accept)
        buttons.addStretch()
        buttons.addWidget(cancel)
        buttons.addWidget(save)
        self.content_layout.addLayout(buttons)


def ask_workflow_save(parent: QWidget, *, text: str, allow_remote: bool) -> tuple[str, bool, bool]:
    dialog = WorkflowSaveDialog(text, allow_remote=allow_remote, parent=parent)
    accepted = bool(dialog.exec())
    return dialog.name_edit.text(), dialog.allow_remote_checkbox.isChecked(), accepted


def ask_task_properties(parent: QWidget, *, text: str, allow_remote: bool) -> tuple[str, bool, bool]:
    dialog = WorkflowSaveDialog(text, allow_remote=allow_remote, parent=parent, edit_properties=True)
    accepted = bool(dialog.exec())
    return dialog.name_edit.text(), dialog.allow_remote_checkbox.isChecked(), accepted


class NodeInspectionDialog(AppDialog):
    """Inspect a running node without creating editable or device-reading controls."""

    def __init__(self, name: str, details: dict[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"查看节点 · {name}")
        self.resize(560, 440)
        self.content_layout.addWidget(QLabel("执行中仅供查看，不可修改参数。"))
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setPlainText(json.dumps(details, ensure_ascii=False, indent=2))
        self.content_layout.addWidget(self.details, stretch=1)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        self.content_layout.addWidget(close)


class ActionPreviewDialog(AppDialog):
    """Show an AI-expanded action sequence before explicit confirmation."""

    confirmed = Signal(bool)

    def __init__(
        self,
        items: list[dict[str, Any]],
        command_info: dict[str, Any],
        *,
        risk: dict[str, Any] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._items = items
        self._command_info = command_info
        self._risk = dict(risk or {})
        self._risk_checkbox: QCheckBox | None = None
        self._init_ui()

    def _init_ui(self) -> None:
        command_name = self._command_info.get("name", "未命名命令")
        command_kind = self._command_info.get("kind", "command")
        estimated_time = float(self._command_info.get("estimated_time", 0) or 0)
        self.setWindowTitle(f"动作预览 - {command_name} ({len(self._items)}步)")
        self.setMinimumSize(500, 420)

        layout = self.content_layout
        description = self._command_info.get("description", "")
        header = QLabel(f"{command_name}\n类型：{command_kind}\n{description}")
        header.setWordWrap(True)
        header.setObjectName("aiStatusCard")
        layout.addWidget(header)

        self.step_list = QListWidget()
        for index, item in enumerate(self._items, start=1):
            definition = item.get("definition", {})
            action_name = definition.get("name", "未知")
            action_type = definition.get("type", "未知")
            parameters = definition.get("parameters", {})
            row = QListWidgetItem(f"Step {index}: {action_name}")
            row.setToolTip(
                f"类型：{action_type}\n参数："
                + ", ".join(f"{key}={value}" for key, value in parameters.items())
            )
            if index <= 3:
                row.setForeground(QColor("#16a34a"))
            self.step_list.addItem(row)
        layout.addWidget(self.step_list, stretch=1)
        layout.addWidget(QLabel(f"⏱ 预计执行时间：~{estimated_time:.0f} 秒"))

        if self._risk.get("requires_acknowledgement") is True:
            warning = QLabel(
                "高风险动作：将控制物理设备。\n风险项："
                + ", ".join(self._risk.get("reasons") or [])
            )
            warning.setWordWrap(True)
            set_theme_role(warning, "danger")
            layout.addWidget(warning)
            self._risk_checkbox = QCheckBox(
                "我已核对动作、参数和现场环境，并确认执行"
            )
            layout.addWidget(self._risk_checkbox)

        buttons = QHBoxLayout()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        confirm = QPushButton("确认执行")
        set_theme_role(confirm, "success")
        confirm.clicked.connect(self.accept_and_emit)
        buttons.addWidget(cancel)
        buttons.addStretch()
        buttons.addWidget(confirm)
        layout.addLayout(buttons)

    def accept_and_emit(self) -> None:
        acknowledged = bool(
            self._risk_checkbox is not None
            and self._risk_checkbox.isChecked()
        )
        if self._risk.get("requires_acknowledgement") and not acknowledged:
            show_warning(self, "需要风险确认", "请勾选风险确认后再执行。")
            return
        self.confirmed.emit(acknowledged)
        self.accept()


LocalizationReader = Callable[..., dict[str, Any] | None]
StationChoicesReader = Callable[[str | None], list[tuple[str, str]]]
RackChoicesReader = Callable[[], list[tuple[str, str]]]
CameraChoicesReader = Callable[[str | None], list[tuple[str, str]]]
PoseReader = Callable[[str], Sequence[float] | ArmState | None]


_DYNAMIC_SELECT_PLACEHOLDERS = {
    "vision_stations": "请选择示教工位",
    "cameras": "跟随所选机械臂默认相机",
    "all_cameras": "请选择检测相机",
}


def _arm_display_name(arm: str) -> str:
    normalized = normalize_arm_name(arm)
    return {"left": "左臂", "right": "右臂"}.get(normalized, arm)


class FormFieldLabel(QWidget):
    """Render a form label with a semantic required indicator."""

    def __init__(
        self,
        text: str,
        *,
        required: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        layout.addWidget(QLabel(text, self))
        if required:
            indicator = QLabel("*", self)
            indicator.setObjectName("requiredFieldIndicator")
            indicator.setAccessibleName("必填")
            set_theme_role(indicator, "danger")
            layout.addWidget(indicator)
        layout.addWidget(QLabel("：", self))


def _set_widget_validation_state(widget: QWidget, invalid: bool) -> None:
    widget.setProperty("validationState", "error" if invalid else "")
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


class PoseReadWorker(QObject):
    """Read one arm pose away from the GUI thread."""

    succeeded = Signal(str, object)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, reader: PoseReader, arm: str, dimension: int = 6) -> None:
        super().__init__()
        self._reader = reader
        self._arm = arm
        self._dimension = dimension

    @Slot()
    def run(self) -> None:
        try:
            pose = self._reader(self._arm)
            if pose is None:
                raise RuntimeError(
                    f"{_arm_display_name(self._arm)}当前位姿不可用，"
                    "请确认设备已连接并完成初始化"
                )
            values = _validated_pose_values(
                pose.pose.to_list() if isinstance(pose, ArmState) else pose, self._dimension
            )
        except Exception as exc:
            self.failed.emit(str(exc) or type(exc).__name__)
        else:
            self.succeeded.emit(self._arm, pose if isinstance(pose, ArmState) else values)
        finally:
            self.finished.emit()


class PoseEditor(QWidget):
    """Edit a pose or explicitly capture the selected arm's live pose."""

    def __init__(
        self,
        current: object = None,
        *,
        arm: str = "左",
        pose_reader: PoseReader | None = None,
        placeholder: str = "",
        field_label: str = "位姿",
        dimension: int = 6,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("poseEditor")
        self.from_reference: Callable[[list[float]], list[float]] | None = None
        self._arm = arm
        self._field_label = field_label
        self._dimension = dimension
        self._pose_reader = pose_reader
        self.captured_joints: tuple[float, ...] | None = None
        self._read_thread: QThread | None = None
        self._read_worker: PoseReadWorker | None = None

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.input = QLineEdit(self)
        self.input.setObjectName("poseInput")
        self.input.setPlaceholderText(placeholder)
        if isinstance(current, str):
            self.input.setText(current)
        elif current is not None:
            self.input.setText(json.dumps(current, ensure_ascii=False))
        self.input.textChanged.connect(self._invalidate_capture)
        layout.addWidget(self.input, 1)

        self.read_button = IconToolButton(
            IconName.POSES,
            "读取当前机械臂位姿",
            callback=self.read_current_pose,
            parent=self,
            object_name="paneToolButton",
        )
        self.read_button.setProperty("featureName", "poseReadButton")
        self.read_button.setEnabled(pose_reader is not None)
        layout.addWidget(self.read_button)
        self._update_button_description()

    def set_arm(self, arm: str) -> None:
        if arm != self._arm:
            self._invalidate_capture()
        self._arm = arm
        self._update_button_description()

    def _invalidate_capture(self) -> None:
        self.captured_joints = None

    def text(self) -> str:
        return self.input.text()

    def read_current_pose(self) -> None:
        if self._pose_reader is None or self._read_thread is not None:
            return
        arm = self._arm
        if self.input.text().strip():
            should_replace = ask_confirmation(
                self,
                f"替换{self._field_label}",
                f"是否使用{_arm_display_name(arm)}当前位姿"
                f"替换已有{self._field_label}？",
            )
            if not should_replace:
                return
        self._invalidate_capture()
        thread = QThread()
        thread.setObjectName(f"PoseReadThread-{arm}")
        worker = PoseReadWorker(self._pose_reader, arm, self._dimension)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._apply_pose)
        worker.failed.connect(self._show_read_error)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(thread.quit)
        thread.finished.connect(self._finish_read)
        thread.finished.connect(thread.deleteLater)
        self._read_thread = thread
        self._read_worker = worker
        if not register_gui_background_thread(
            thread,
            f"读取{_arm_display_name(arm)}当前位姿线程",
        ):
            self._read_thread = None
            self._read_worker = None
            worker.deleteLater()
            thread.deleteLater()
            show_warning(
                self,
                "读取机械臂位姿",
                "GUI 正在关闭或图形会话不可用，无法开始读取当前位姿",
            )
            return
        self.read_button.setEnabled(False)
        self.read_button.setToolTip(
            f"正在读取{_arm_display_name(arm)}当前位姿…"
        )
        self.read_button.setAccessibleName(self.read_button.toolTip())
        thread.start()

    @Slot(str, object)
    def _apply_pose(self, arm: str, pose: object) -> None:
        joints = None
        if isinstance(pose, ArmState):
            if pose.arm.value != normalize_arm_name(arm) or pose.joints is None:
                return
            joints = pose.joints.positions_deg
            pose = pose.pose.to_list()
        if arm != self._arm or not isinstance(pose, list):
            return
        if self.from_reference is not None:
            try:
                pose = self.from_reference(pose)
            except (ValueError, OSError) as exc:
                show_warning(self, "读取位姿", str(exc))
                return
        self.input.setText(
            "[" + ", ".join(f"{float(value):.6f}" for value in pose) + "]"
        )
        self.captured_joints = joints

    @Slot(str)
    def _show_read_error(self, message: str) -> None:
        show_warning(self, "读取机械臂位姿", message)

    @Slot()
    def _finish_read(self) -> None:
        self._read_thread = None
        self._read_worker = None
        self.read_button.setEnabled(self._pose_reader is not None)
        self._update_button_description()

    def _update_button_description(self) -> None:
        value_name = "七关节角（度）" if self._dimension == 7 else "位姿"
        description = f"读取{_arm_display_name(self._arm)}当前{value_name}"
        self.read_button.setToolTip(description)
        self.read_button.setAccessibleName(description)


def _validated_pose_values(pose: Sequence[float], dimension: int = 6) -> list[float]:
    if isinstance(pose, (str, bytes)):
        raise ValueError("机械臂返回的当前位姿不是数值数组")
    if len(pose) != dimension:
        raise ValueError(f"机械臂返回的数据不是 {dimension} 维数组")
    if any(isinstance(value, bool) for value in pose):
        raise ValueError("机械臂返回的当前位姿包含无效数值")
    values = [float(value) for value in pose]
    if not all(math.isfinite(value) for value in values):
        raise ValueError("机械臂返回的当前位姿包含无效数值")
    return values


class ContentSizedStackedWidget(QStackedWidget):
    """Report the visible page's height instead of the tallest page's height."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Fixed,
        )
        self.currentChanged.connect(self.refresh_current_size)

    def sizeHint(self) -> QSize:  # noqa: N802
        current = self.currentWidget()
        return current.sizeHint() if current is not None else super().sizeHint()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self.sizeHint()

    def refresh_current_size(self) -> None:
        current = self.currentWidget()
        if current is not None:
            current.adjustSize()
        self.updateGeometry()
        parent = self.parentWidget()
        if parent is not None:
            parent.updateGeometry()


class CompensationEditor(QWidget):
    """Edit the canonical move compensation object without exposing JSON."""

    content_size_changed = Signal()

    def __init__(
        self,
        current: object = None,
        *,
        arm: str = "左",
        localization_reader: LocalizationReader | None = None,
        station_choices_reader: StationChoicesReader | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("compensationEditor")
        self._localization_reader = localization_reader
        self._station_choices_reader = station_choices_reader
        self._arm = arm
        config = dict(current) if isinstance(current, dict) else {"mode": "none"}
        self._localization_reference = self._read_teach_offset(config)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.mode_combo = QComboBox(self)
        self.mode_combo.setObjectName("compensationModeCombo")
        for label, mode in (
            ("不补偿", "none"),
            ("UDP 定位补偿", "udp"),
            ("视觉重定位补偿", "vision"),
        ):
            self.mode_combo.addItem(label, mode)
        selected_mode = str(config.get("mode") or "none")
        self.mode_combo.setCurrentIndex(max(0, self.mode_combo.findData(selected_mode)))
        layout.addWidget(self.mode_combo)

        self.pages = ContentSizedStackedWidget(self)
        self.pages.setObjectName("compensationPages")
        self.pages.addWidget(self._build_none_page())
        self.pages.addWidget(self._build_udp_page())
        self.pages.addWidget(self._build_vision_page(config))
        layout.addWidget(self.pages)
        self.mode_combo.currentIndexChanged.connect(self._sync_mode_page)
        self._sync_mode_page()

    def value(self) -> dict[str, Any]:
        mode = str(self.mode_combo.currentData())
        if mode == "none":
            return {"mode": "none"}
        if mode == "udp":
            if self._localization_reference is None:
                raise ValueError("UDP 定位补偿需要先读取当前定位基准")
            return {
                "mode": "udp",
                "udp": {
                    "teach_offset": dict(self._localization_reference),
                    "udp_linear_unit": "cm",
                    "udp_angle_unit": "deg",
                    "pose_linear_unit": "m",
                    "pose_angle_unit": "rad",
                },
            }
        station_id = self._selected_station_id()
        if not station_id:
            _set_widget_validation_state(self.station_combo, True)
            raise ValueError("视觉重定位补偿需要选择视觉工位")
        _set_widget_validation_state(self.station_combo, False)
        return {
            "mode": "vision",
            "vision": {
                "station_id": station_id,
                "arm": self._normalized_arm(),
            },
        }

    def set_arm(self, arm: str) -> None:
        arm_changed = self._normalized_arm() != self._normalize_arm_value(arm)
        self._arm = arm
        if arm_changed:
            self._station_id = ""
            if hasattr(self, "station_combo"):
                self.station_combo.setEditText("")
        self._refresh_station_choices()

    def _build_none_page(self) -> QWidget:
        page = QWidget(self)
        page.setObjectName("compensationNonePage")
        layout = QHBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        label = QLabel("目标点位将直接发送给机械臂", page)
        set_theme_role(label, "muted")
        layout.addWidget(label)
        layout.addStretch(1)
        return page

    def _build_udp_page(self) -> QWidget:
        page = QWidget(self)
        page.setObjectName("compensationUdpPage")
        layout = QHBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        title = QLabel("UDP 基准", page)
        title.setObjectName("compensationSectionLabel")
        self.localization_status = QLabel(page)
        self.localization_status.setObjectName("localizationReferenceStatus")
        set_theme_role(self.localization_status, "muted")
        self._render_localization_reference()
        capture_button = QPushButton("读取当前定位", page)
        capture_button.setObjectName("captureLocalizationButton")
        capture_button.clicked.connect(self._capture_localization_reference)
        layout.addWidget(title)
        layout.addWidget(self.localization_status, stretch=1)
        layout.addWidget(capture_button)
        return page

    def _build_vision_page(self, config: dict[str, Any]) -> QWidget:
        page = QWidget(self)
        page.setObjectName("compensationVisionPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        title = QLabel("视觉工位", page)
        title.setObjectName("compensationSectionLabel")
        self.station_combo = QComboBox(page)
        self.station_combo.setObjectName("visionStationCombo")
        self.station_combo.setEditable(True)
        self.station_combo.currentTextChanged.connect(
            lambda _text: _set_widget_validation_state(
                self.station_combo,
                False,
            )
        )
        self.station_status = QLabel(page)
        self.station_status.setObjectName("visionStationStatus")
        self.station_status.setWordWrap(True)
        set_theme_role(self.station_status, "muted")
        vision = config.get("vision")
        self._station_id = str(
            vision.get("station_id") if isinstance(vision, dict) else ""
        ).strip()
        self._refresh_station_choices()
        layout.addWidget(title)
        layout.addWidget(self.station_combo)
        layout.addWidget(self.station_status)
        hint = QLabel("请先执行同一工位和机械臂的视觉重定位动作", page)
        hint.setWordWrap(True)
        set_theme_role(hint, "muted")
        layout.addWidget(hint)
        return page

    def _sync_mode_page(self) -> None:
        mode = str(self.mode_combo.currentData())
        self.pages.setCurrentIndex({"none": 0, "udp": 1, "vision": 2}[mode])
        self.pages.refresh_current_size()
        self.updateGeometry()
        self.content_size_changed.emit()

    def _capture_localization_reference(self) -> None:
        if self._localization_reader is None:
            show_warning(self, "定位补偿", "定位服务未注入")
            return
        try:
            position = self._localization_reader(
                max_age=2.0,
                wait_timeout=0.0,
            )
        except Exception as exc:
            show_warning(self, "定位补偿", f"读取 UDP 定位失败：\n{exc}")
            return
        if position is None:
            show_warning(
                self,
                "定位补偿",
                "未收到当前有效定位数据，请确认 UDP Tag 已检测到",
            )
            return
        try:
            reference = {
                "id": position.get("id", -99),
                "x": float(position["x"]),
                "y": float(position["y"]),
                "angle": float(position["angle"]),
                "timestamp": float(position.get("timestamp", 0.0)),
            }
        except (KeyError, TypeError, ValueError) as exc:
            show_warning(self, "定位补偿", f"UDP 定位数据格式无效：\n{exc}")
            return
        self._localization_reference = reference
        self._render_localization_reference()

    def _render_localization_reference(self) -> None:
        reference = self._localization_reference
        if reference is None:
            self.localization_status.setText("尚未读取基准")
            return
        self.localization_status.setText(
            f"ID={reference.get('id', -99)}  "
            f"X={float(reference['x']):.3f} cm  "
            f"Y={float(reference['y']):.3f} cm  "
            f"角度={float(reference['angle']):.3f}°"
        )

    def _refresh_station_choices(self) -> None:
        if not hasattr(self, "station_combo"):
            return
        current = self._selected_station_id() or self._station_id
        self.station_combo.blockSignals(True)
        self.station_combo.clear()
        try:
            choices = (
                self._station_choices_reader(self._normalized_arm())
                if self._station_choices_reader is not None
                else []
            )
        except Exception as exc:
            choices = []
            self.station_status.setText(f"视觉工位加载失败：{exc}")
            set_theme_role(self.station_status, "danger")
        else:
            self.station_status.setText(
                "" if choices else "当前机械臂尚未配置视觉工位"
            )
            set_theme_role(self.station_status, "muted")
        for station_id, label in choices:
            self.station_combo.addItem(f"{label} · {station_id}", station_id)
        if current:
            index = self.station_combo.findData(current)
            if index >= 0:
                self.station_combo.setCurrentIndex(index)
            else:
                self.station_combo.setEditText(current)
        elif self.station_combo.count() == 0:
            self.station_combo.setEditText("")
        self.station_combo.blockSignals(False)

    def _selected_station_id(self) -> str:
        if not hasattr(self, "station_combo"):
            return ""
        data = self.station_combo.currentData()
        if data:
            return str(data).strip()
        return self.station_combo.currentText().strip()

    def _normalized_arm(self) -> str:
        return self._normalize_arm_value(self._arm)

    @staticmethod
    def _normalize_arm_value(arm: str) -> str:
        return "right" if arm in {"右", "右臂", "right"} else "left"

    @staticmethod
    def _read_teach_offset(config: dict[str, Any]) -> dict[str, Any] | None:
        udp = config.get("udp")
        if not isinstance(udp, dict):
            return None
        reference = udp.get("teach_offset")
        return dict(reference) if isinstance(reference, dict) else None


class OptionalIntegerEditor(QWidget):
    """Show an inherited mode without persisting a placeholder number."""

    def __init__(self, schema: ActionFieldSchema, value: int | None) -> None:
        super().__init__()
        spin = self.spin_box = QSpinBox()
        spin.setRange(int(schema["min"]), int(schema["max"]))
        spin.setAccessibleName(schema["label"])
        unit = schema.get("unit")
        if unit:
            spin.setSuffix(f" {unit}")
        spin.setValue(spin.minimum() if value is None else value)
        self.inherit = QCheckBox(schema.get("placeholder", "使用默认值"))
        self.inherit.setChecked(value is None)
        self.inherit.toggled.connect(spin.setHidden)
        spin.setHidden(value is None)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(self.inherit)
        layout.addWidget(spin)
        self.setFocusProxy(self.inherit)

    def value(self) -> int | None:
        return None if self.inherit.isChecked() else self.spin_box.value()


FieldWidget = (
    QLineEdit
    | QComboBox
    | QSpinBox
    | QDoubleSpinBox
    | QCheckBox
    | PoseEditor
    | CompensationEditor
    | OptionalIntegerEditor
)


class SchemaActionForm(QWidget):
    """Render one action parameter form solely from the canonical schema."""

    content_size_changed = Signal()

    def __init__(
        self,
        action_type: ActionType,
        parameters: dict[str, Any] | None = None,
        *,
        initial_variant: str | None = None,
        robot_provider: str = "",
        joints_reader: PoseReader | None = None,
        pose_reader: PoseReader | None = None,
        localization_reader: LocalizationReader | None = None,
        station_choices_reader: StationChoicesReader | None = None,
        camera_choices_reader: CameraChoicesReader | None = None,
        rack_choices_reader: RackChoicesReader | None = None,
        shaker_choices: ShakerChoices | None = None,
        frames: UserFrames | None = None,
        tool_choices_reader: Callable[[str, str | None], list[tuple[str, str]]] | None = None,
        tool_description_reader: Callable[[str], ToolPresentation | None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._action_type = action_type
        self._type_schema: ActionTypeSchema = get_action_schema()[action_type.value]
        self._values = dict(parameters or {})
        self._robot_provider = robot_provider
        self._joints_reader = joints_reader
        self._field_widgets: dict[str, FieldWidget] = {}
        self._field_schemas: dict[str, ActionFieldSchema] = {}
        self._pose_reader = pose_reader
        self._localization_reader = localization_reader
        self._station_choices_reader = station_choices_reader
        self._camera_choices_reader = camera_choices_reader
        self._rack_choices_reader = rack_choices_reader
        self._shaker_choices = shaker_choices or ShakerChoices({})
        self._frames = frames
        self._tool_choices_reader = tool_choices_reader
        self._tool_description_reader = tool_description_reader
        self._gripper_tool_selection: str | None = None
        self._locked_variant = initial_variant
        self.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Fixed,
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        variants = self._type_schema.get("variants")
        if self._locked_variant is not None and (
            variants is None or self._locked_variant not in variants
        ):
            raise ValueError(f"unknown action variant: {self._locked_variant}")
        description_text = self._type_schema.get("description", "")
        if variants is not None and self._locked_variant is not None:
            description_text = variants[self._locked_variant]["description"]
        description = QLabel(description_text)
        description.setWordWrap(True)
        layout.addWidget(description)

        self._variant_combo: QComboBox | None = None
        if variants is not None and self._locked_variant is None:
            variant_key = self._type_schema["variant_key"]
            selected = self._values.get(variant_key)
            self._variant_combo = QComboBox()
            for variant_name, variant_schema in variants.items():
                self._variant_combo.addItem(
                    variant_schema["description"],
                    variant_name,
                )
            selected_index = self._variant_combo.findData(selected)
            self._variant_combo.setCurrentIndex(max(0, selected_index))
            variant_form = QFormLayout()
            variant_form.addRow(
                f"{self._type_schema.get('variant_label', variant_key)}:",
                self._variant_combo,
            )
            layout.addLayout(variant_form)

        self._fields_widget = QWidget()
        self._fields_widget.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Fixed,
        )
        self._fields_layout = QFormLayout(self._fields_widget)
        layout.addWidget(self._fields_widget)
        note = self._type_schema.get("note")
        if note:
            note_label = QLabel(note)
            note_label.setWordWrap(True)
            set_theme_role(note_label, "muted")
            layout.addWidget(note_label)

        self._render_fields()
        if self._variant_combo is not None:
            self._variant_combo.currentIndexChanged.connect(
                self._change_variant
            )

    @property
    def field_names(self) -> tuple[str, ...]:
        return tuple(self._field_widgets)

    @property
    def captured_corner_joints(self) -> tuple[float, ...] | None:
        pose = self._field_widgets.get("点位")
        return pose.captured_joints if isinstance(pose, PoseEditor) else None

    @property
    def variant_names(self) -> tuple[str, ...]:
        if self._locked_variant is not None:
            return (self._locked_variant,)
        variants = self._type_schema.get("variants", {})
        return tuple(variants)

    def parameters(self) -> dict[str, Any]:
        values: dict[str, Any] = {}
        variants = self._type_schema.get("variants")
        if variants is not None:
            values[self._type_schema["variant_key"]] = self._selected_variant_name()
        for field_name, widget in self._field_widgets.items():
            if self._is_gripper_form() and field_name in ("闭合度", "旋转角度"):
                operation_widget = self._field_widgets.get("操作")
                operation = operation_widget.currentData() if isinstance(operation_widget, QComboBox) else None
                if (field_name == "闭合度" and operation != "定位") or (
                    field_name == "旋转角度" and operation not in ("绝对旋转", "相对旋转")
                ):
                    continue
            try:
                value = self._widget_value(widget, self._field_schemas[field_name])
            except ValueError:
                self._set_field_invalid(widget, True)
                self._validation_target(widget).setFocus()
                raise
            if value is not None:
                values[field_name] = value
        if self._is_gripper_form() and self._tool_description_reader:
            description = self._tool_description_reader(str(values.get("tool_id") or ""))
            if description and values.get("操作") not in description.operations:
                raise ValueError("所选工具不支持该操作，请重新选择操作")
        return values

    def mark_missing_required_fields(self) -> tuple[str, ...]:
        """Mark every empty schema-required field and return their names."""
        missing: list[str] = []
        for field_name, schema in self._field_schemas.items():
            if not schema.get("required"):
                continue
            widget = self._field_widgets[field_name]
            if self._action_type is ActionType.SHAKER_TRANSFER and not widget.isEnabled():
                continue  # A missing station must be selected before its dependent fields.
            is_missing = not self._field_has_value(widget)
            self._set_field_invalid(widget, is_missing)
            if is_missing:
                missing.append(field_name)
        return tuple(missing)

    def field_label(self, field_name: str) -> str:
        return self._field_schemas[field_name].get("label", field_name)

    def mark_fields_invalid(self, field_names: Sequence[str]) -> None:
        invalid_names = set(field_names)
        for field_name, widget in self._field_widgets.items():
            self._set_field_invalid(widget, field_name in invalid_names)

    def focus_field(self, field_name: str) -> None:
        widget = self._field_widgets.get(field_name)
        if widget is not None:
            self._validation_target(widget).setFocus()

    def _change_variant(self) -> None:
        # Switching executor is not a save: incomplete migrated targets must
        # not raise from a Qt signal while rebuilding the form.
        for name, widget in self._field_widgets.items():
            if isinstance(widget, QComboBox):
                self._values[name] = widget.currentData()
            else:
                try:
                    self._values[name] = self._widget_value(widget, self._field_schemas[name])
                except ValueError:
                    continue  # Keep the previous value until explicit validation on save.
        if self._action_type is ActionType.SHAKER_TRANSFER:
            # The shared safe_in is the first stage only for placement.
            self._values.pop("stage", None)
        self._render_fields()
        self.adjustSize()
        self.updateGeometry()
        self.content_size_changed.emit()

    def _render_fields(self) -> None:
        # A field (notably the motion-mode combo) can trigger this rebuild
        # from its own signal. Keep its native object alive until Qt has
        # finished dispatching the popup/input event that emitted the signal.
        old_fields = self._fields_widget
        layout = self.layout()
        assert isinstance(layout, QVBoxLayout)
        index = layout.indexOf(old_fields)
        layout.removeWidget(old_fields)
        old_fields.hide()
        old_fields.deleteLater()
        self._fields_widget = QWidget(self)
        self._fields_widget.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Fixed,
        )
        self._fields_layout = QFormLayout(self._fields_widget)
        layout.insertWidget(index, self._fields_widget)
        self._field_widgets.clear()
        self._field_schemas.clear()

        fields = self._selected_fields()
        variant_key = self._type_schema.get("variant_key")
        for field_name, field_schema in fields.items():
            if field_name == variant_key or field_schema.get("hidden", False):
                continue
            if field_name in pending_target_fields(self._values):
                field_schema = {**field_schema, "required": True, "placeholder": "未指定（待配置）"}
            widget = self._create_widget(field_schema, self._values.get(field_name))
            label = field_schema.get("label", field_name)
            unit = field_schema.get("unit", "")
            suffix = f" ({unit})" if unit else ""
            self._fields_layout.addRow(
                FormFieldLabel(
                    f"{label}{suffix}",
                    required=bool(field_schema.get("required")),
                ),
                widget,
            )
            self._field_widgets[field_name] = widget
            self._field_schemas[field_name] = field_schema
            self._connect_validation_reset(widget)
            if isinstance(widget, OptionalIntegerEditor):
                widget.inherit.toggled.connect(lambda _checked: self.content_size_changed.emit())
        self._bind_current_pose_sources()
        self._bind_dynamic_select_sources()
        if self._action_type is ActionType.SHAKER_TRANSFER:
            self._bind_shaker_fields()
        if self._action_type is ActionType.VISION_MENISCUS:
            self._bind_meniscus_fields()
        self._bind_frame_editor()
        if self._is_gripper_form():
            for name in ("tool_id", "操作"):
                combo = self._field_widgets.get(name)
                if isinstance(combo, QComboBox):
                    combo.currentIndexChanged.connect(self._refresh_gripper_fields)
            self._refresh_gripper_fields()
        mode_widget = self._field_widgets.get("模式")
        if self._action_type is ActionType.MOVE and isinstance(mode_widget, QComboBox):
            mode_widget.currentIndexChanged.connect(self._change_motion_mode)

        arm_widget = self._field_widgets.get("臂")
        compensation_widget = self._field_widgets.get("补偿")
        if isinstance(arm_widget, QComboBox) and isinstance(
            compensation_widget,
            CompensationEditor,
        ):
            arm_widget.currentTextChanged.connect(compensation_widget.set_arm)
            compensation_widget.set_arm(arm_widget.currentText())

    def _bind_meniscus_fields(self) -> None:
        simulation = self._field_widgets[MENISCUS_SIMULATION]
        assert isinstance(simulation, QCheckBox)
        simulation.setText("随机判断，不采集图像")
        simulation.setToolTip("仅模拟此动作，每次执行都重新随机判断。其他设备仍按原流程运行。")

        def sync(simulated: bool) -> None:
            # Keep the existing widgets and their values when switching back to measurement.
            self._field_schemas["camera_name"]["required"] = not simulated
            for name in ("camera_name", "upright", "on_not_detected"):
                widget = self._field_widgets[name]
                widget.setEnabled(not simulated)
                if simulated:
                    self._set_field_invalid(widget, False)
                label = self._fields_layout.labelForField(widget)
                if label is not None:
                    label.setEnabled(not simulated)
                    for part in label.findChildren(QLabel):
                        if part.objectName() == "requiredFieldIndicator":
                            part.setVisible(not simulated)
                        else:
                            set_theme_role(part, "muted" if simulated else None)

        simulation.toggled.connect(sync)
        sync(simulation.isChecked())

    def _is_gripper_form(self) -> bool:
        return self._action_type is ActionType.MANIPULATE and self._selected_variant_name() == "夹爪"

    def _refresh_gripper_fields(self) -> None:
        operation = self._field_widgets.get("操作")
        tool = self._field_widgets.get("tool_id")
        if not isinstance(operation, QComboBox) or not isinstance(tool, QComboBox):
            return
        description = self._tool_description_reader(str(tool.currentData() or "")) if self._tool_description_reader else None
        if description:
            tool.setToolTip(description.details)
            selected = operation.currentData()
            identity = str(tool.currentData() or "")
            changed_tool = self._gripper_tool_selection is not None and identity != self._gripper_tool_selection
            self._gripper_tool_selection = identity
            if changed_tool and selected not in description.operations:
                selected = description.operations[0]
            operation.blockSignals(True)
            try:
                operation.clear()
                for value in description.operations:
                    operation.addItem({"开": "张开", "关": "夹持", "定位": "开度定位"}.get(value, value), value)
                if selected and selected not in description.operations:
                    operation.addItem(f"{selected}（该工具不支持，请重选）", selected)
                operation.setCurrentIndex(max(0, operation.findData(selected)))
            finally:
                operation.blockSignals(False)
            angle = self._field_widgets.get("旋转角度")
            if isinstance(angle, QDoubleSpinBox):
                angle.setRange(description.rotation_min, description.rotation_max)
        selected = operation.currentData()
        for name, visible in (
            ("闭合度", selected == "定位"),
            ("旋转角度", selected in ("绝对旋转", "相对旋转")),
        ):
            widget = self._field_widgets.get(name)
            if widget is not None:
                self._fields_layout.setRowVisible(widget, visible)
        self.content_size_changed.emit()

    def _bind_current_pose_sources(self) -> None:
        for field_name, widget in self._field_widgets.items():
            if not isinstance(widget, PoseEditor):
                continue
            schema = self._field_schemas[field_name]
            if "current_pose" not in schema:
                continue
            widget.set_arm(self._current_pose_arm(schema))
            source_field = schema["current_pose"].get("arm_field")
            source_widget = self._field_widgets.get(source_field or "")
            if isinstance(source_widget, QComboBox):
                source_widget.currentIndexChanged.connect(
                    lambda _index, editor=widget, field_schema=schema: editor.set_arm(
                        self._current_pose_arm(field_schema)
                    )
                )

    def _bind_frame_editor(self) -> None:
        combo = self._field_widgets.get("user_frame")
        arm = self._field_widgets.get("臂")
        pose = self._field_widgets.get("点位")
        if not isinstance(combo, QComboBox) or not isinstance(arm, QComboBox) or not isinstance(pose, PoseEditor):
            return
        previous = str(combo.currentData() or "")

        def convert(values: list[float], source: str, destination: str) -> list[float]:
            side = "left" if arm.currentData() == "左" else "right"
            matrix = pose_to_matrix(values)
            if source or destination:
                if self._frames is None:
                    raise ValueError("用户坐标系不可用")
                if source:
                    matrix = matmul(self._frames.matrix(source, side), matrix)
                if destination:
                    matrix = matmul(invert_transform(self._frames.matrix(destination, side)), matrix)
            return matrix_to_pose(matrix)

        def switch() -> None:
            nonlocal previous
            new = str(combo.currentData() or "")
            if pose.text().strip():
                try:
                    converted = convert(_validated_pose_values(json.loads(pose.text())), previous, new)
                    pose.input.setText(json.dumps(converted))
                except (ValueError, OSError, TypeError) as exc:
                    combo.blockSignals(True)
                    combo.setCurrentIndex(combo.findData(previous))
                    combo.blockSignals(False)
                    show_warning(self, "无法切换参考系", str(exc))
                    return
            previous = new

        def switch_arm() -> None:
            nonlocal previous
            if previous:
                pose.input.clear()
            previous = str(combo.currentData() or "")

        combo.currentIndexChanged.connect(switch)
        arm.currentIndexChanged.connect(switch_arm)
        pose.from_reference = lambda values: convert(values, "", previous) if previous else values

    def _bind_dynamic_select_sources(self) -> None:
        for field_name, schema in self._field_schemas.items():
            source_field = schema.get("options_source_field")
            target = self._field_widgets[field_name]
            source = self._field_widgets.get(source_field or "")
            if not isinstance(target, QComboBox) or not isinstance(source, QComboBox):
                continue
            source.currentIndexChanged.connect(
                lambda _index, combo=target, field_schema=schema: (
                    self._populate_dynamic_choices(combo, field_schema, None)
                )
            )

    def _bind_shaker_fields(self) -> None:
        station = self._field_widgets["station_id"]
        hole = self._field_widgets["hole_id"]
        arm = self._field_widgets["arm"]
        tool = self._field_widgets["tool_id"]
        assert isinstance(station, QComboBox) and isinstance(arm, QComboBox)
        assert isinstance(hole, QComboBox)
        arm.setPlaceholderText("跟随振荡仪工位")
        arm.setToolTip("机械臂由振荡仪工位配置决定")

        def sync_hole_tip() -> None:
            tip = hole.currentData(Qt.ItemDataRole.ToolTipRole)
            if hole.currentData() not in {"", None, REMOTE_SHAKER_HOLE, AUTO_SHAKER_HOLE}:
                tip = f"孔位 ID：{hole.currentData()}"
            hole.setToolTip(str(tip or ""))

        def sync_station() -> None:
            station_id = str(station.currentData() or "")
            side = self._shaker_choices.arm_for(station_id)
            station.setToolTip(
                f"工位 ID：{station_id}" if side
                else self._shaker_choices.load_error or "当前机器人配置：shakers/stations.toml"
            )
            # A side change also refreshes the existing arm → gripper binding.
            arm.setCurrentIndex(arm.findData(side))
            hole.setEnabled(bool(side))
            tool.setEnabled(bool(side))
            sync_hole_tip()

        station.currentIndexChanged.connect(sync_station)
        hole.currentIndexChanged.connect(sync_hole_tip)
        sync_station()

    def _current_pose_arm(self, schema: ActionFieldSchema) -> str:
        source = schema.get("current_pose", {})
        source_field = source.get("arm_field")
        source_widget = self._field_widgets.get(source_field or "")
        if isinstance(source_widget, QComboBox):
            selected = source_widget.currentData()
            if selected not in {None, ""}:
                return str(selected)
        configured = self._values.get(source_field or "")
        if configured not in {None, ""}:
            return str(configured)
        return str(source.get("arm", "left"))

    def _change_motion_mode(self) -> None:
        for name, widget in self._field_widgets.items():
            if isinstance(widget, PoseEditor):
                self._values[name] = widget.text()
            else:
                self._values[name] = self._widget_value(widget, self._field_schemas[name])
        self._render_fields()
        self.content_size_changed.emit()

    def _selected_fields(self) -> dict[str, ActionFieldSchema]:
        variants = self._type_schema.get("variants")
        if variants is None:
            return self._type_schema.get("fields", {})
        selected = self._selected_variant_name()
        if self._action_type is ActionType.MOVE and selected == "机械臂":
            fields, _issue = get_action_fields(
                self._action_type, {**self._values, "目标": selected},
            )
            assert fields is not None
            if self._robot_provider and self._robot_provider != "tianji":
                excluded = "move_joints"
                fields["模式"]["options"] = [
                    option for option in fields["模式"]["options"]
                    if not isinstance(option, dict) or option.get("value") != excluded
                ]
            return fields
        return variants[selected]["fields"]

    def _selected_variant_name(self) -> str:
        if self._locked_variant is not None:
            return self._locked_variant
        assert self._variant_combo is not None
        return str(self._variant_combo.currentData())

    def _create_widget(
        self,
        schema: ActionFieldSchema,
        current: Any,
    ) -> FieldWidget:
        value = schema.get("default") if current is None else current
        field_type = schema["type"]
        widget: FieldWidget
        if field_type == "select":
            widget = QComboBox()
            if schema.get("options_source"):
                self._populate_dynamic_choices(widget, schema, value)
            else:
                if schema.get("placeholder") == "未指定（待配置）":
                    widget.addItem("未指定（待配置）", "")
                for option in schema.get("options", []):
                    option_value = option.get("value") if isinstance(option, dict) else option
                    option_label = option.get("label") if isinstance(option, dict) else str(option)
                    widget.addItem(str(option_label), option_value)
                index = widget.findData(value)
                widget.setCurrentIndex(max(0, index))
        elif field_type == "boolean":
            widget = QCheckBox()
            widget.setChecked(bool(value))
        elif field_type == "integer" and not schema.get("required") and "default" not in schema:
            widget = OptionalIntegerEditor(schema, value)
        elif field_type == "integer" or (field_type == "number" and _uses_integer_widget(schema)):
            widget = QSpinBox()
            widget.setRange(int(schema.get("min", -2_147_483_647)), int(schema.get("max", 2_147_483_647)))
            widget.setValue(int(value or 0))
        elif field_type == "number":
            widget = QDoubleSpinBox()
            widget.setDecimals(6)
            widget.setRange(float(schema.get("min", -1e12)), float(schema.get("max", 1e12)))
            widget.setValue(float(value or 0.0))
        elif field_type == "compensation":
            arm_widget = self._field_widgets.get("臂")
            arm = arm_widget.currentText() if isinstance(arm_widget, QComboBox) else "左"
            widget = CompensationEditor(
                value,
                arm=arm,
                localization_reader=self._localization_reader,
                station_choices_reader=self._station_choices_reader,
            )
            widget.content_size_changed.connect(self.content_size_changed)
        elif field_type in {"pose", "joints"} or "current_pose" in schema:
            widget = PoseEditor(
                value,
                arm=self._current_pose_arm(schema),
                pose_reader=self._joints_reader if field_type == "joints" else self._pose_reader,
                dimension=7 if field_type == "joints" else 6,
                placeholder=schema.get("placeholder", ""),
                field_label=schema.get("label", "位姿"),
            )
        else:
            widget = QLineEdit()
            if field_type == "object":
                widget.setText("" if value is None else json.dumps(value, ensure_ascii=False))
                widget.setPlaceholderText("JSON 对象，例如：{}")
            else:
                widget.setText("" if value is None else str(value))
                widget.setPlaceholderText(schema.get("placeholder", ""))
        widget.setEnabled(not schema.get("readonly", False))
        return widget

    def _populate_dynamic_choices(
        self,
        widget: QComboBox,
        schema: ActionFieldSchema,
        selected_value: object,
    ) -> None:
        placeholder, choices = self._dynamic_select_choices(schema)
        selected = str(selected_value or "").strip()
        source = schema.get("options_source", "")
        configured_targets = {"tube_racks", "shaker_stations", "shaker_holes"}
        widget.blockSignals(True)
        try:
            widget.clear()
            widget.addItem(placeholder, "")
            for option_value, label in choices:
                widget.addItem(label, option_value)
                if source in configured_targets:
                    tip = option_value
                    if source == "shaker_holes" and option_value == REMOTE_SHAKER_HOLE:
                        tip = "远程执行时必须传入此工位的孔位，不能直接在本地运行"
                    if source == "shaker_holes" and option_value == AUTO_SHAKER_HOLE:
                        tip = "请先盘点库存。按配置顺序放入首个空孔或取出首个有管孔；远程指定孔位优先。"
                    widget.setItemData(widget.count() - 1, tip, Qt.ItemDataRole.ToolTipRole)
                if source.startswith("tools:") and self._tool_description_reader:
                    description = self._tool_description_reader(str(option_value))
                    if description:
                        widget.setItemData(widget.count() - 1, description.details, Qt.ItemDataRole.ToolTipRole)
            selected_index = widget.findData(selected)
            preserve_unknown = (
                source not in {"cameras", "all_cameras"}
                or self._camera_choices_reader is None
            )
            if selected and selected_index < 0 and source in configured_targets:
                kind = "孔位" if source == "shaker_holes" else "工位"
                widget.setItemText(0, f"{selected} 不在{kind}列表中")
                widget.setItemData(0, placeholder, Qt.ItemDataRole.ToolTipRole)
            elif selected and selected_index < 0 and preserve_unknown:
                widget.addItem(f"{selected}（当前配置）", selected)
                selected_index = widget.count() - 1
            widget.setCurrentIndex(max(0, selected_index))
        finally:
            widget.blockSignals(False)

    def _dynamic_select_choices(
        self,
        schema: ActionFieldSchema,
    ) -> tuple[str, list[tuple[str, str]]]:
        source = schema.get("options_source", "")
        if source == "shaker_stations":
            if self._shaker_choices.load_error:
                return "振荡仪配置加载失败，悬停查看原因", []
            choices = self._shaker_choices.stations()
            if not choices:
                return "未配置振荡仪，请检查 shakers/stations.toml", []
            return "请选择振荡仪工位", choices
        if source == "shaker_holes":
            station = self._field_widgets["station_id"]
            assert isinstance(station, QComboBox)
            if not station.currentData():
                return "请先选择振荡仪工位", []
            return "请选择孔位", self._shaker_choices.holes(str(station.currentData()))
        if source == "user_frames":
            widget = self._field_widgets.get("臂")
            arm = widget.currentData() if isinstance(widget, QComboBox) else self._values.get("臂", "左")
            try:
                choices = self._frames.choices("left" if arm == "左" else "right") if self._frames else []
            except (ValueError, OSError) as exc:
                return f"读取标定失败：{exc}", []
            return ("设备参考系（默认）", choices)
        if source == "tube_racks":
            try:
                choices = self._rack_choices_reader() if self._rack_choices_reader else []
            except (OSError, ValueError) as exc:
                logging.getLogger(__name__).warning("读取试管架工位失败: %s", exc)
                return "读取 stations.toml 失败，请检查配置", []
            return ("请选择试管架工位" if choices else "未配置工位，请检查 stations.toml"), choices
        if source.startswith("tools:"):
            field = schema.get("options_source_field", "arm")
            source_widget = self._field_widgets.get(field)
            arm = source_widget.currentData() if isinstance(source_widget, QComboBox) else self._values.get(field)
            if self._action_type is ActionType.SHAKER_TRANSFER and not arm:
                return "请先选择振荡仪工位", []
            choices = self._tool_choices_reader(source.split(":", 1)[1], str(arm) if arm else None) if self._tool_choices_reader else []
            return "使用固定绑定（快换工具必须选择）", choices
        readers: dict[
            str,
            Callable[[ActionFieldSchema], list[tuple[str, str]]],
        ] = {
            "vision_stations": self._read_station_choices,
            "cameras": self._read_camera_choices,
            "all_cameras": self._read_camera_choices,
        }
        try:
            reader = readers[source]
            placeholder = _DYNAMIC_SELECT_PLACEHOLDERS[source]
        except KeyError as exc:
            raise ValueError(f"unknown action select options source: {source}") from exc
        return placeholder, reader(schema)

    def _read_station_choices(
        self,
        schema: ActionFieldSchema,
    ) -> list[tuple[str, str]]:
        source_field = schema.get("options_source_field", "")
        arm_widget = self._field_widgets.get(source_field)
        arm = "left"
        if isinstance(arm_widget, QComboBox):
            arm_data = arm_widget.currentData()
            if isinstance(arm_data, str) and arm_data:
                arm = arm_data
        if self._station_choices_reader is None:
            return []
        return self._station_choices_reader(arm)

    def _read_camera_choices(
        self,
        schema: ActionFieldSchema,
    ) -> list[tuple[str, str]]:
        if self._camera_choices_reader is None:
            return []
        source_field = schema.get("options_source_field", "")
        arm_widget = self._field_widgets.get(source_field)
        arm: str | None = None
        if isinstance(arm_widget, QComboBox):
            arm_data = arm_widget.currentData()
            if isinstance(arm_data, str) and arm_data:
                arm = arm_data
        return self._camera_choices_reader(arm)

    @staticmethod
    def _widget_value(widget: FieldWidget, schema: ActionFieldSchema) -> Any:
        if isinstance(widget, CompensationEditor):
            return widget.value()
        if isinstance(widget, PoseEditor):
            text = widget.text().strip()
            if not text:
                if schema["type"] in {"pose", "joints"}:
                    return [] if schema.get("required") else None
                return "" if schema.get("required") else None
            try:
                value = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"{schema.get('label', '位姿')}必须是合法 JSON 数组"
                ) from exc
            try:
                dimension = 7 if schema["type"] == "joints" else 6
                pose = _validated_pose_values(value, dimension)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"{schema.get('label', '位姿')}必须包含 {dimension} 个有效数值"
                ) from exc
            if schema["type"] in {"pose", "joints"}:
                return pose
            return json.dumps(pose, ensure_ascii=False)
        if isinstance(widget, QComboBox):
            value = widget.currentData()
            if value in {None, ""} and not schema.get("required") and "default" not in schema:
                return None
            return value
        if isinstance(widget, QCheckBox):
            return widget.isChecked()
        if isinstance(widget, OptionalIntegerEditor):
            return widget.value()
        if isinstance(widget, (QSpinBox, QDoubleSpinBox)):
            return widget.value()
        text = widget.text().strip()
        if schema["type"] == "object":
            if not text:
                return None
            try:
                value = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{schema.get('label', '对象字段')} 必须是合法 JSON 对象") from exc
            if not isinstance(value, dict):
                raise ValueError(f"{schema.get('label', '对象字段')} 必须是 JSON 对象")
            return value
        if not text and not schema.get("required") and "default" not in schema:
            return None
        return text

    @staticmethod
    def _validation_target(widget: FieldWidget) -> QWidget:
        if isinstance(widget, PoseEditor):
            return widget.input
        return widget

    @classmethod
    def _set_field_invalid(cls, widget: FieldWidget, invalid: bool) -> None:
        target = cls._validation_target(widget)
        _set_widget_validation_state(target, invalid)

    @classmethod
    def _field_has_value(cls, widget: FieldWidget) -> bool:
        target = cls._validation_target(widget)
        if isinstance(target, QLineEdit):
            return bool(target.text().strip())
        if isinstance(target, QComboBox):
            return target.currentIndex() >= 0 and target.currentData() not in {None, ""}
        if isinstance(target, QCheckBox):
            return target.isChecked()
        return True

    def _connect_validation_reset(self, widget: FieldWidget) -> None:
        target = self._validation_target(widget)
        if isinstance(target, QLineEdit):
            target.textChanged.connect(
                lambda _text, field=widget: self._set_field_invalid(field, False)
            )
        elif isinstance(target, QComboBox):
            target.currentIndexChanged.connect(
                lambda _index, field=widget: self._set_field_invalid(field, False)
            )
        elif isinstance(target, (QSpinBox, QDoubleSpinBox)):
            target.valueChanged.connect(
                lambda _value, field=widget: self._set_field_invalid(field, False)
            )
        elif isinstance(target, QCheckBox):
            target.toggled.connect(
                lambda _checked, field=widget: self._set_field_invalid(field, False)
            )


class ActionConfigDialog(AppDialog):
    """Create or edit an action using the canonical schema-driven form."""

    def __init__(
        self,
        action_type: ActionType,
        action_data: dict[str, Any] | None = None,
        parent: QWidget | None = None,
        *,
        existing_names: set[str] | None = None,
        initial_variant: str | None = None,
        robot_provider: str = "",
        joints_reader: PoseReader | None = None,
        pose_reader: PoseReader | None = None,
        localization_reader: LocalizationReader | None = None,
        station_choices_reader: StationChoicesReader | None = None,
        camera_choices_reader: CameraChoicesReader | None = None,
        rack_choices_reader: RackChoicesReader | None = None,
        shaker_choices: ShakerChoices | None = None,
        frames: UserFrames | None = None,
        tool_choices_reader: Callable[[str, str | None], list[tuple[str, str]]] | None = None,
        tool_description_reader: Callable[[str], ToolPresentation | None] | None = None,
        allow_node_output: bool = False,
        node_output: NodeOutput | None = None,
    ) -> None:
        super().__init__(parent)
        self.action_type = action_type
        self.action_data = dict(action_data or {})
        self._existing_names = set(existing_names or ())
        current_name = str(self.action_data.get("name", ""))
        self._existing_names.discard(current_name)
        self._definition: ActionDefinition | None = None
        self._node_output = node_output
        self.output_editor: NodeOutputEditor | None = None
        # Closing a dialog cancels its queued resize, including rapid changes
        # from nested editors which share this single timer.
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.timeout.connect(self._adjust_to_content)

        schema = get_action_schema()[action_type.value]
        self.setWindowTitle(f"配置 {schema.get('label', action_type.value)} 动作")
        self.setMinimumWidth(440)
        layout = self.content_layout
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        form = QFormLayout()
        self.name_input = QLineEdit(current_name)
        form.addRow(
            FormFieldLabel("动作名称", required=True),
            self.name_input,
        )
        self.name_input.textChanged.connect(
            lambda _text: self._set_name_invalid(False)
        )
        layout.addLayout(form)
        self.action_form = SchemaActionForm(
            action_type,
            self.action_data.get("parameters", {}),
            initial_variant=_normalize_initial_variant(initial_variant),
            robot_provider=robot_provider,
            joints_reader=joints_reader,
            pose_reader=pose_reader,
            localization_reader=localization_reader,
            station_choices_reader=station_choices_reader,
            camera_choices_reader=camera_choices_reader,
            rack_choices_reader=rack_choices_reader,
            shaker_choices=shaker_choices,
            frames=frames,
            tool_choices_reader=tool_choices_reader,
            tool_description_reader=tool_description_reader,
        )
        layout.addWidget(self.action_form)
        if allow_node_output and (supports_action_output(action_type) or node_output is not None):
            self.output_editor = NodeOutputEditor(node_output, self.content, action_type=action_type)
            self.output_editor.content_changed.connect(self._schedule_content_resize)
            layout.addWidget(self.output_editor)
        self.action_form.content_size_changed.connect(self._schedule_content_resize)
        buttons = create_dialog_button_box(self.content)
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._schedule_content_resize()

    def _schedule_content_resize(self) -> None:
        self._resize_timer.start(0)

    def _adjust_to_content(self) -> None:
        layout = self.layout()
        if layout is not None:
            layout.activate()
        self.action_form.adjustSize()
        self.adjustSize()

    def _validate_and_accept(self) -> None:
        name = self.name_input.text().strip()
        name_missing = not name
        self._set_name_invalid(name_missing)
        missing_fields = self.action_form.mark_missing_required_fields()
        if name_missing or missing_fields:
            missing_labels = (["动作名称"] if name_missing else []) + [
                self.action_form.field_label(name) for name in missing_fields
            ]
            show_warning(
                self,
                "请填写必填项",
                "请填写：" + "、".join(missing_labels),
            )
            if name_missing:
                self.name_input.setFocus()
            else:
                self.action_form.focus_field(missing_fields[0])
            return
        if name in self._existing_names:
            self._set_name_invalid(True)
            show_warning(self, "警告", f"动作名称已存在: {name}")
            self.name_input.selectAll()
            return
        try:
            parameters = self.action_form.parameters()
        except ValueError as exc:
            show_warning(self, "参数错误", str(exc))
            return
        validation = validate_action_parameters(self.action_type, parameters)
        if not validation.is_valid:
            invalid_fields = tuple(issue.field for issue in validation.issues)
            self.action_form.mark_fields_invalid(invalid_fields)
            if invalid_fields:
                self.action_form.focus_field(invalid_fields[0])
            show_warning(self, "参数错误", validation.message)
            return
        self._definition = ActionDefinition(
            id=str(self.action_data.get("id") or uuid4()),
            name=name,
            type=self.action_type,
            parameters=validation.parameters,
            robot_profile_id=str(
                self.action_data.get("robot_profile_id", "unscoped")
            ),
        )
        if self.output_editor is not None:
            try:
                self._node_output = self.output_editor.value()
            except ValueError as error:
                self._definition = None
                show_warning(self, "输出设置错误", str(error))
                return
        self.accept()

    def get_node_output(self) -> NodeOutput | None:
        if self._definition is None:
            raise RuntimeError("node output is only available after acceptance")
        return self._node_output

    def _set_name_invalid(self, invalid: bool) -> None:
        _set_widget_validation_state(self.name_input, invalid)

    def get_action_definition(self) -> ActionDefinition:
        if self._definition is None:
            raise RuntimeError("action definition is only available after acceptance")
        return ActionDefinition.from_dict(self._definition.to_dict())


def _uses_integer_widget(schema: ActionFieldSchema) -> bool:
    default = schema.get("default")
    limits = [schema.get("min"), schema.get("max")]
    return isinstance(default, int) and not isinstance(default, bool) and all(
        value is None or float(value).is_integer()
        for value in limits
    )


def _normalize_initial_variant(value: str | None) -> str | None:
    if value is None:
        return None
    return {
        "机械臂移动": "机械臂",
        "机械臂相对移动": "机械臂相对",
        "身体移动": "身体",
    }.get(value, value)
