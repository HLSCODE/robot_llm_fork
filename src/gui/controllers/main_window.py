from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

from ...observability.crash_diagnostics import record_failure, record_stage
from ...observability.logging_config import log_context

from PySide6.QtCore import QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QCloseEvent, QCursor
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QListWidget,
    QListWidgetItem,
    QMenu,
)

from ..bridges.execution import ExecutionBridge
from ..app_dialogs import ask_confirmation, ask_integer, ask_text, choose_item
from ..application_lifecycle import (
    begin_gui_shutdown,
    install_gui_application_lifecycle,
)
from ..about import show_about_dialog
from ..branding import APPLICATION_NAME
from ...application import (
    ApplicationServices,
    CompiledWorkflow,
    CompositionChangeType,
    CompositionEvent,
    CompositionRevisionConflict,
    WorkflowCompilationError,
)
from ...configuration.settings import CameraRole
from ...domain.models import (
    ActionDefinition,
    ActionType,
    LoopBlock,
    ParallelBlock,
    SequenceEntry,
    SequenceItem,
    SequenceItemStatus,
    SubworkflowBlock,
)
from ...domain.workflow import WorkflowDocument
from ...devices import StopMode
from ...devices.runtime.ids import (
    BODY_AXIS,
    CAMERA,
    MOBILE_BASE,
    RELAY_BANK,
    ROBOT_SYSTEM,
)
from ..views.log_widget import LogFilter, LogWidget
from ..views.ai_assistant import AIAssistantWidget
from ..bridges.composition import CompositionBridge
from ..views.device import DeviceControlView, DeviceHealthView, DevicePoseView
from ..views.dialogs import ActionConfigDialog, NodeInspectionDialog, ask_workflow_save, ask_task_properties
from ..views.action_picker import ActionPickerDialog
from ..views.node_insertion import BlockCountDialog, InsertKind, MAX_LOOP_REPEATS
from ..bridges.notifications import GuiNotificationCenter
from .arm_poses import ArmPosePoller
from .startup import (
    GuiHardwareStartupWorker,
    GuiStartupLifecycle,
    GuiStartupState,
    HardwareStartupStepResult,
)
from .trajectory_dialog import TrajectoryRecordingDialog
from .teaching import TeachingController
from ..views.teaching import TeachingView
from ..views.tube_racks import TubeRackDialog
from ..views.user_frames import FrameDialog
from ..view_models.models import DeviceViewModel, ExecutionViewModel
from ..views.workflow import (
    ActionLibraryView,
    TaskLibraryView,
    WorkflowEditorView,
)
from ..views.workflow_canvas import InsertionTarget, WorkflowCanvasWidget
from ..views.workbench import WorkbenchPage, WorkbenchView
from ..theme import ThemeController, ThemeMode, ThemeTransitionOverlay
from ..icons import IconName
from ..shortcuts import WORKFLOW_UP, ShortcutRegistry
from ..workbench_layout import WorkbenchLayoutStore
from ..window_chrome import ApplicationTitleBar, RoundedMainWindow


_WORKFLOW_FILE_SUFFIX = ".workflow.json"

logger = logging.getLogger(__name__)


def _display_task_name(task_name: str) -> str:
    """Hide the persistence suffix without changing the stored task identity."""
    return task_name.removesuffix(_WORKFLOW_FILE_SUFFIX)


class MainWindow(RoundedMainWindow):
    startup_progress_changed = Signal(int, str, str)
    startup_finished = Signal(bool, str)
    _execution_state_changed = Signal()

    def __init__(
        self,
        services: ApplicationServices,
        theme_controller: ThemeController,
        layout_store: WorkbenchLayoutStore | None = None,
    ) -> None:
        application = QApplication.instance()
        if application is not None:
            install_gui_application_lifecycle(application)
        super().__init__()
        self._services = services
        self._recording_dialog: TrajectoryRecordingDialog | None = None
        self._theme_controller = theme_controller
        self._layout_store = layout_store
        self._shortcut_registry = ShortcutRegistry(parent=self)
        self._menu_actions: dict[str, QAction] = {}
        self._theme_controller.setParent(self)
        self._execution_bridge = ExecutionBridge(services)
        self._device_view_model = DeviceViewModel(services.devices)
        self._execution_view_model = ExecutionViewModel(services.execution)
        self.actions: dict[ActionType, list[ActionDefinition]] = {
            ActionType.MOVE: [],
            ActionType.BASE_MOVE: [],
            ActionType.MANIPULATE: [],
            ActionType.INSPECT: [],
            ActionType.WAIT: [],
            ActionType.CHANGE_GUN: [],
            ActionType.VISION_CAPTURE: [],
            ActionType.VISION_RELOCALIZE: [],
            ActionType.VISION_MENISCUS: [],
            ActionType.TRAJECTORY: [],
            ActionType.CENTRIFUGE_TRANSFER: [],
            ActionType.SHAKER_TRANSFER: [],
        }
        self.settings = services.settings
        self.robot_pose_cache: dict[str, list[float] | None] = {
            "robot1": None,
            "robot2": None,
        }
        self._pending_pose_copy: str | None = None
        self._pose_poller = ArmPosePoller(services.robot_query, self)
        self._pose_poller.sampled.connect(self._apply_arm_poses)
        self._startup_lifecycle = GuiStartupLifecycle()
        self._speech_startup_wait_timer: QTimer | None = None
        self._hardware_startup_thread: QThread | None = None
        self._hardware_startup_worker: GuiHardwareStartupWorker | None = None
        self._camera_test_thread: QThread | None = None
        self._startup_begin_timer = QTimer(self)
        self._startup_begin_timer.setSingleShot(True)
        self._startup_begin_timer.timeout.connect(self.start_startup_initialization)

        self.init_ui()
        from .end_effector_status import EndEffectorStatusController
        self._end_effector_status = EndEffectorStatusController(
            self._services.manual_control.end_effectors, self.device_status_view, self,
        )
        self._execution_display_list: WorkflowCanvasWidget | None = (
            self.workflow_view.sequence_list
        )
        self._notifications = GuiNotificationCenter(
            self,
            log_sink=self.log_widget.append_notification,
            toast_sink=self.workbench_view.show_notification,
        )
        self._teaching_controller.problem.connect(
            lambda message: self._notifications.warning(message, modal=False)
        )
        if self.workbench_view.layout_recovery_reason is not None:
            self._notifications.warning(
                "工作台布局偏好已损坏，已恢复默认布局",
                modal=False,
            )
        self._composition_bridge = CompositionBridge(
            services.composition,
            self,
        )
        self._composition_bridge.changed.connect(
            self._on_composition_changed,
            Qt.ConnectionType.AutoConnection,
        )
        self.workflow_view.sequence_list.sequence_changed.connect(
            self._publish_current_sequence
        )
        self.load_actions()
        self.refresh_task_library()
        initial_entries = self._services.composition.sequence_entries()
        if initial_entries:
            state = self._services.workflow_editing.snapshot()
            document = WorkflowDocument.from_entries(
                workflow_id=state.document.workflow_id,
                name=state.document.name,
                revision=state.document.revision,
                entries=initial_entries,
                robot_profile_id=state.document.robot_profile_id,
                allow_remote=state.document.allow_remote,
            )
            self._services.workflow_editing.replace_document(document)
        self._render_sequence(
            self._services.workflow_editing.snapshot().document.to_entries()
        )
        self._execution_bridge.step_started.connect(self.on_step_started)
        self._execution_bridge.step_completed.connect(self.on_step_completed)
        self._execution_bridge.step_failed.connect(self.on_step_failed)
        self._execution_bridge.log_message.connect(self._notifications.info)
        self._execution_bridge.loop_progress.connect(self.on_loop_progress)
        self._execution_bridge.parallel_branch_state.connect(
            self.on_parallel_branch_state
        )
        self._execution_bridge.execution_completed.connect(
            self.on_execution_completed
        )
        # Wake up for every origin, but keep step and canvas events run-local.
        self._execution_state_changed.connect(
            self._render_execution_state, Qt.ConnectionType.QueuedConnection
        )
        self._unsubscribe_execution = services.execution.subscribe_state_changes(
            self._execution_state_changed.emit
        )
        self._render_execution_state()

        ai_assistant = self.ai_assistant_view
        if ai_assistant is not None:
            ai_assistant.speech_runtime_startup_finished.connect(
                self._on_speech_runtime_startup_finished
            )
            ai_assistant.welcome_workflow_execution_requested.connect(
                self.execute_wake_welcome_workflow
            )
            ai_assistant.sequence_visualization_requested.connect(
                self.add_ai_sequence
            )
            ai_assistant.step_started.connect(self.on_step_started)
            ai_assistant.step_completed.connect(self.on_step_completed)
            ai_assistant.step_failed.connect(self.on_step_failed)
            ai_assistant.loop_progress.connect(self.on_loop_progress)
            ai_assistant.execution_completed.connect(
                self.on_execution_completed
            )
        self._startup_begin_timer.start(0)

    @property
    def startup_state(self) -> GuiStartupState:
        return self._startup_lifecycle.state

    def start_startup_initialization(self) -> None:
        """启动 GUI 显示前的必要初始化流程。"""
        if not self._startup_lifecycle.begin():
            return

        self.startup_progress_changed.emit(
            24,
            "正在准备语音与设备运行时...",
            "",
        )

        try:
            speech_start_requested = False
            ai_assistant = self.ai_assistant_view
            if ai_assistant is not None:
                speech_start_requested = (
                    ai_assistant.start_voice_speech_runtime_if_configured()
                )
        except Exception:
            self._startup_lifecycle.mark_failed()
            raise

        if not speech_start_requested:
            self.startup_progress_changed.emit(
                36,
                "语音输入未启用，开始初始化设备...",
                "",
            )
            self.initialize_startup_hardware()
            return
        if self.startup_state is not GuiStartupState.WAITING_FOR_SPEECH:
            return

        timeout_s = self.settings.voice.voice_speech_startup_wait_timeout_s
        if timeout_s <= 0:
            self._startup_lifecycle.mark_failed()
            raise ValueError("voice speech startup wait timeout must be positive")
        self._speech_startup_wait_timer = QTimer(self)
        self._speech_startup_wait_timer.setSingleShot(True)
        self._speech_startup_wait_timer.timeout.connect(
            self._on_speech_startup_wait_timeout
        )
        self._speech_startup_wait_timer.start(int(timeout_s * 1000))
        self.startup_progress_changed.emit(
            32,
            "正在加载 ASR / KWS 模型...",
            "",
        )

    def _on_speech_runtime_startup_finished(self, speech_ready: bool) -> None:
        if self.startup_state is not GuiStartupState.WAITING_FOR_SPEECH:
            return
        self.startup_progress_changed.emit(
            48,
            "语音监听已就绪" if speech_ready else "语音初始化不可用",
            "" if speech_ready else "语音失败不阻止设备控制界面启动",
        )
        self.initialize_startup_hardware(speech_ready)

    def initialize_startup_hardware(
        self,
        _speech_ready: bool = False,
    ) -> None:
        """Start hardware initialization without blocking the GUI thread."""
        if not self._startup_lifecycle.begin_hardware_initialization():
            return
        if self._speech_startup_wait_timer is not None:
            self._speech_startup_wait_timer.stop()
            self._speech_startup_wait_timer = None

        thread = QThread(self)
        thread.setObjectName("GuiHardwareStartupThread")
        worker = GuiHardwareStartupWorker(
            self._services,
            initialize_mobile_base=self.settings.devices.body_di_pan,
        )
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.step_started.connect(self._on_hardware_startup_step_started)
        worker.step_completed.connect(self._on_hardware_startup_step_completed)
        worker.completed.connect(self._on_hardware_startup_completed)
        worker.completed.connect(worker.deleteLater)
        worker.completed.connect(
            thread.quit,
            Qt.ConnectionType.DirectConnection,
        )
        thread.finished.connect(self._on_hardware_startup_thread_finished)
        thread.finished.connect(thread.deleteLater)
        self._hardware_startup_thread = thread
        self._hardware_startup_worker = worker
        thread.start()

    def _on_speech_startup_wait_timeout(self) -> None:
        """Continue hardware startup if ASR/KWS first-load is still downloading."""
        if self.startup_state is not GuiStartupState.WAITING_FOR_SPEECH:
            return
        self.ai_assistant_view.notify_speech_startup_wait_timeout()
        self.startup_progress_changed.emit(
            44,
            "语音模型继续后台加载，开始初始化设备...",
            "语音就绪后会自动开始监听，不阻塞设备初始化",
        )
        self.initialize_startup_hardware(False)

    def _on_hardware_startup_step_started(self, device_id: str) -> None:
        if self.startup_state is GuiStartupState.CLOSED:
            return
        progress = {
            ROBOT_SYSTEM: (54, "正在连接机械臂..."),
            MOBILE_BASE: (66, "正在连接移动底盘..."),
            BODY_AXIS: (76, "正在初始化身体控制器..."),
            RELAY_BANK: (90, "正在连接继电器..."),
            CAMERA: (94, "正在检测全部相机..."),
        }
        percent, message = progress.get(device_id, (60, "正在初始化设备..."))
        self.startup_progress_changed.emit(percent, message, "")

    def _on_hardware_startup_step_completed(
        self,
        result: HardwareStartupStepResult,
    ) -> None:
        if self.startup_state is GuiStartupState.CLOSED:
            return
        progress = {
            ROBOT_SYSTEM: 64,
            MOBILE_BASE: 74,
            BODY_AXIS: 86,
            RELAY_BANK: 92,
            CAMERA: 96,
        }
        state = "完成" if result.succeeded else "不可用，稍后可在主界面重试"
        self.startup_progress_changed.emit(
            progress.get(result.device_id, 90),
            f"{self._startup_device_name(result.device_id)}{state}",
            result.error or "",
        )

    def _on_hardware_startup_completed(
        self,
        results: tuple[HardwareStartupStepResult, ...],
    ) -> None:
        if self.startup_state is GuiStartupState.CLOSED:
            return
        self._render_device_state()
        failures = tuple(result for result in results if not result.succeeded)
        for result in failures:
            self._notifications.warning(
                f"{self._startup_device_name(result.device_id)}初始化失败：{result.error}",
                modal=False,
            )
        self._startup_lifecycle.mark_ready()
        self._render_execution_state()
        if failures:
            message = f"初始化完成，{len(failures)} 个设备暂不可用"
        else:
            message = "所有必要组件初始化完成"
        self.startup_progress_changed.emit(96, message, "")
        self.startup_finished.emit(True, message)

    def _on_hardware_startup_thread_finished(self) -> None:
        self._hardware_startup_thread = None
        self._hardware_startup_worker = None

    @staticmethod
    def _startup_device_name(device_id: str) -> str:
        return {
            ROBOT_SYSTEM: "机械臂",
            MOBILE_BASE: "移动底盘",
            BODY_AXIS: "身体控制器",
            RELAY_BANK: "继电器",
            CAMERA: "相机",
        }.get(device_id, device_id)

    def init_ui(self) -> None:
        self.setWindowTitle(APPLICATION_NAME)
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMinimumSize(540, 800)
        self.resize(900, 960)

        self.task_library_view = TaskLibraryView()
        self.action_library_view = ActionLibraryView()
        self.ai_assistant_view = AIAssistantWidget(self._services)
        self.workflow_view = WorkflowEditorView()
        self.teaching_view = TeachingView()
        self._frame_teach_target = ""
        self.teaching_view.preview.save_button.clicked.connect(lambda: self.manage_user_frames(save=True))
        self._teaching_controller = TeachingController(self.teaching_view, self._services, self)
        self._teaching_controller.session_changed.connect(self._on_teaching_session_changed)
        canvas_scale_provider = self.workflow_view.sequence_list.display_scale
        self.task_library_view.set_canvas_scale_provider(canvas_scale_provider)
        self.action_library_view.set_canvas_scale_provider(canvas_scale_provider)
        self.device_status_view = DeviceHealthView()
        self.device_pose_view = DevicePoseView()
        self.device_control_view = DeviceControlView()
        from ..views.end_effector_controls import EndEffectorControls
        self._end_effector_controls: EndEffectorControls | None = None
        self._manual_rotation_parameters: dict[str, Any] | None = None
        self._manual_rotation_action_id: str | None = None
        tool_controls = EndEffectorControls(
            self._services.manual_control.end_effectors.choices,
            tuple(mount.arm for mount in self.settings.end_effectors.mounts),
            describe_tool=self._services.manual_control.end_effectors.describe_tool,
        )
        tool_controls.action_requested.connect(self._execute_manual_tool)
        self.device_control_view.use_configured_end_effectors(tool_controls)
        self._end_effector_controls = tool_controls
        self.log_widget = LogWidget()
        self.workbench_view = WorkbenchView(
            side_pages=(
                WorkbenchPage(
                    key="tasks",
                    title="已保存任务",
                    icon=IconName.TASKS,
                    widget=self.task_library_view,
                ),
                WorkbenchPage(
                    key="actions",
                    title="基础动作",
                    icon=IconName.ACTIONS,
                    widget=self.action_library_view,
                ),
                WorkbenchPage(
                    key="assistant",
                    title="AI 助手",
                    icon=IconName.ASSISTANT,
                    widget=self.ai_assistant_view,
                ),
                WorkbenchPage(
                    "teaching", "示教", IconName.ACTION_ARM_MOVE,
                    self.teaching_view, full_workspace=True,
                ),
            ),
            editor=self.workflow_view,
            bottom_pages=(
                WorkbenchPage(
                    "devices", "设备", IconName.DEVICES, self.device_status_view, fit_content=True,
                ),
                WorkbenchPage("poses", "位姿", IconName.POSES, self.device_pose_view),
                WorkbenchPage("controls", "控制", IconName.CONTROLS, self.device_control_view, fit_content=True),
                WorkbenchPage("logs", "日志", IconName.LOGS, self.log_widget),
            ),
            layout_store=self._layout_store,
        )
        self.setCentralWidget(self.workbench_view)
        self.create_menu()
        self._theme_transition = ThemeTransitionOverlay(self)
        self._connect_view_signals()

        self.pose_timer = QTimer(self)
        self.pose_timer.setInterval(1000)
        self.pose_timer.timeout.connect(self.refresh_arm_poses)

    def _connect_view_signals(self) -> None:
        self.log_widget.counts_changed.connect(
            self.workbench_view.status_bar.render_log_counts
        )
        self.workbench_view.status_bar.log_filter_requested.connect(
            self.log_widget.set_filter
        )
        library = self.action_library_view
        library.create_requested.connect(self.create_action)
        library.edit_requested.connect(self.edit_action)
        library.delete_requested.connect(self.delete_action)
        library.camera_test_requested.connect(self.test_camera)
        library.action_insert_requested.connect(
            self._insert_action_from_library
        )
        self.task_library_view.task_open_requested.connect(
            self.open_selected_task
        )
        self.task_library_view.task_insert_requested.connect(
            self.insert_selected_task
        )
        self.task_library_view.task_properties_requested.connect(self.edit_selected_task_properties)

        workflow = self.workflow_view
        workflow.save_requested.connect(self.save_task)
        workflow.create_action_requested.connect(self.create_action)
        workflow.clear_requested.connect(self.clear_sequence)
        workflow.start_requested.connect(self.start_execution)
        workflow.start_from_selected_requested.connect(self.start_execution_from_selection)
        workflow.sequence_list.execution_start_available_changed.connect(
            lambda _available: self._sync_start_from_selection_action()
        )
        workflow.pause_requested.connect(self.toggle_pause)
        workflow.stop_requested.connect(self.stop_execution)
        workflow.safety_stop_requested.connect(self.request_safety_stop)
        workflow.move_up_requested.connect(self.move_item_up)
        workflow.move_down_requested.connect(self.move_item_down)
        workflow.edit_requested.connect(self.edit_sequence_item)
        workflow.repeat_requested.connect(self.repeat_sequence_selection)
        workflow.delete_requested.connect(self.delete_item)
        workflow.sequence_list.deletion_blocked.connect(
            lambda message: self._notifications.warning(message, modal=False)
        )
        workflow.insert_node_requested.connect(self._choose_node_for_insertion)
        workflow.add_parallel_branch_requested.connect(
            self._choose_action_for_new_parallel_branch
        )
        workflow.insert_subworkflow_requested.connect(
            self._insert_subworkflow_by_name
        )
        workflow.insert_subworkflow_in_loop_requested.connect(
            self._insert_subworkflow_into_loop_by_name
        )
        workflow.insert_subworkflow_in_parallel_requested.connect(
            self._insert_subworkflow_into_parallel_by_name
        )
        workflow.sequence_list.set_parallel_checker(self._services.composition.parallel_conflicts)
        self.device_pose_view.refresh_requested.connect(self.refresh_arm_poses)
        self.device_pose_view.copy_pose_requested.connect(self.copy_robot_pose)
        controls = self.device_control_view
        controls.relay_requested.connect(self._set_relay_state)
        controls.body_move_requested.connect(self._execute_manual_body)
        controls.execution_stop_requested.connect(self.stop_execution)

    def _execute_manual_body(self, position: int) -> None:
        action = ActionDefinition(
            id=uuid4().hex, name="身体升降手动控制", type=ActionType.MOVE,
            parameters={"目标": "身体", "位置": position},
            robot_profile_id=self._services.settings.robot_profile_id(),
        )
        self._start_sequence_execution([SequenceItem.from_definition(action)], label="身体升降")

    def _execute_manual_tool(self, parameters: dict[str, Any]) -> None:
        if parameters.get("操作") == "停止旋转" and self._execution_view_model.snapshot().active:
            active = self._manual_rotation_parameters
            if active and all(active.get(key) == parameters.get(key) for key in ("arm", "tool_id")):
                self._execution_view_model.cancel()
                self._notifications.warning("已请求停止当前手动旋转（非硬件急停）", modal=False)
            else:
                self._notifications.warning("当前不是该工具的手动旋转，请使用任务停止控制", modal=False)
            return
        action = ActionDefinition(
            id=uuid4().hex, name="末端工具手动控制", type=ActionType.MANIPULATE,
            parameters=parameters, robot_profile_id=self._services.settings.robot_profile_id(),
        )
        if not self._execution_view_model.snapshot().active:
            self._manual_rotation_action_id = action.id if parameters.get("操作") in ("绝对旋转", "相对旋转") else None
        self._start_sequence_execution([SequenceItem.from_definition(action)], label="末端工具手动控制")

    def create_menu(self) -> None:
        title_bar = ApplicationTitleBar(self)
        menubar = title_bar.menu_bar
        self.setMenuWidget(title_bar)
        self.application_title_bar = title_bar
        self.application_menu_bar = menubar

        file_menu = menubar.addMenu("文件")
        self._add_menu_action(file_menu, "file.save", "另存为流程", self.save_task)
        self._add_menu_action(file_menu, "file.open", "加载任务", self.load_task)

        file_menu.addSeparator()
        self._add_menu_action(file_menu, "file.exit", "退出", self.close)

        edit_menu = menubar.addMenu("编辑")
        for command_id, label, callback in (
            ("edit.undo", "撤销", self.workflow_view.sequence_list.undo),
            ("edit.redo", "重做", self.workflow_view.sequence_list.redo),
            ("edit.modify", "修改节点", self.edit_sequence_item),
            ("edit.delete", "删除节点", self.delete_item),
            ("edit.clear", "清空工作流", self.clear_sequence),
        ):
            self._add_menu_action(edit_menu, command_id, label, callback)

        view_menu = menubar.addMenu("视图")
        self._add_menu_action(
            view_menu,
            "view.sidebar",
            "资源侧栏",
            self.workbench_view.toggle_last_side_page
        )
        self._register_menu_action(
            view_menu, WORKFLOW_UP.command_id, self.workflow_view.sequence_list.breadcrumb.back_action,
        )
        panel_menu = QMenu("底部面板", view_menu)
        view_menu.addMenu(panel_menu)
        panel_actions: dict[str, QAction] = {}
        for label, key in (
            ("设备", "devices"),
            ("机械臂位姿", "poses"),
            ("基础控制", "controls"),
            ("运行日志", "logs"),
        ):

            def toggle_panel(
                _checked: bool = False,
                *,
                page_key: str = key,
            ) -> None:
                if page_key == "logs":
                    self.log_widget.set_filter(LogFilter.ALL)
                    self.workbench_view.toggle_log_filter(LogFilter.ALL)
                    return
                self.workbench_view.toggle_bottom_page(page_key)

            command_id = f"view.{key}"
            panel_actions[key] = self._add_menu_action(
                panel_menu,
                command_id,
                label,
                toggle_panel,
            )
        view_menu.addSeparator()
        theme_menu = QMenu("主题", view_menu)
        view_menu.addMenu(theme_menu)
        theme_group = QActionGroup(self)
        theme_group.setExclusive(True)
        for command_id, label, mode in (
            ("view.theme_system", "跟随系统", ThemeMode.SYSTEM),
            ("view.theme_light", "浅色", ThemeMode.LIGHT),
            ("view.theme_dark", "深色", ThemeMode.DARK),
        ):

            def apply_theme(
                _checked: bool = False,
                *,
                selected: ThemeMode = mode,
            ) -> None:
                origin = self.mapFromGlobal(QCursor.pos())
                self._theme_transition.request_mode(
                    self._theme_controller,
                    selected,
                    origin,
                )

            action = self._add_menu_action(
                theme_menu,
                command_id,
                label,
                apply_theme,
                checkable=True,
            )
            action.setData(mode.value)
            action.setChecked(mode is self._theme_controller.mode)
            theme_group.addAction(action)
        self._theme_actions = {
            ThemeMode(action.data()): action
            for action in theme_group.actions()
        }
        self._theme_controller.mode_changed.connect(
            self._sync_theme_menu,
            Qt.ConnectionType.QueuedConnection,
        )
        view_menu.addSeparator()
        self._add_menu_action(
            view_menu,
            "view.reset_layout",
            "恢复默认布局",
            self.workbench_view.reset_layout,
        )
        execution_menu = menubar.addMenu("执行")
        for command_id, label, callback in (
            ("execution.start", "开始执行", self.start_execution),
            ("execution.start_selected", "从选中节点执行…", self.start_execution_from_selection),
            ("execution.pause", "暂停/恢复", self.toggle_pause),
            ("execution.stop", "停止任务", self.stop_execution),
            ("execution.quick_stop", "快速停止", lambda: self.request_safety_stop(StopMode.QUICK)),
            ("execution.emergency", "设备急停", lambda: self.request_safety_stop(StopMode.EMERGENCY)),
        ):
            self._add_menu_action(execution_menu, command_id, label, callback)

        device_menu = menubar.addMenu("设备")
        self._add_menu_action(
            device_menu,
            "device.refresh_pose",
            "刷新机械臂位姿",
            self.refresh_arm_poses,
        )
        device_menu.addAction(panel_actions["controls"])
        self._add_menu_action(device_menu, "device.tube_racks", "试管架与振荡仪管理…", self.manage_tube_racks)
        self._add_menu_action(device_menu, "device.user_frames", "用户坐标系管理…", self.manage_user_frames)

        help_menu = menubar.addMenu("帮助")
        self._add_menu_action(
            help_menu,
            "view.shortcuts",
            "快捷键设置…",
            lambda: self._shortcut_registry.open_editor(self),
        )
        help_menu.addSeparator()
        self._add_menu_action(
            help_menu,
            "help.about",
            f"关于 {APPLICATION_NAME}",
            lambda: show_about_dialog(self),
        )

    def manage_user_frames(self, *, save: bool = False) -> None:
        view = self.teaching_view
        preview = view.preview
        if save and (preview.canvas.axes is None or not preview.allowed):
            return
        dialog = FrameDialog(self._services.user_frames, view.arm.currentData(),
                             points=[preview.canvas.points[i].tolist() for i in range(3)] if save else None,
                             simulation=self._services.simulation, parent=self)
        try:
            if save and self._frame_teach_target:
                index = dialog.items.findData(self._frame_teach_target)
                if index >= 0:
                    dialog.items.setCurrentIndex(index)
            elif not save and not view.arm.isEnabled():
                dialog.arm.setEnabled(False)
            if dialog.exec() and dialog.start_teaching:
                self._frame_teach_target = dialog.teach_target
                if self.workbench_view.active_side_page != "teaching":
                    self.workbench_view.toggle_side_page("teaching")
                if view.arm.isEnabled():
                    view.arm.setCurrentIndex(view.arm.findData(dialog.arm.currentData()))
            elif save and dialog.result():
                self._frame_teach_target = ""
                preview.note.setText("坐标系已保存；未改变当前运动参考系。")
        finally:
            self._teaching_controller.refresh_frames()
            dialog.deleteLater()

    def manage_tube_racks(self) -> None:
        dialog = TubeRackDialog(
            self._services.racks,
            simulation=self._services.simulation,
            shaker_inventory=self._services.shaker_inventory,
            shaker_choices=self._services.shaker_choices,
            last_run_id=lambda: self._services.execution.snapshot().run_id,
            running=lambda: self._services.execution.snapshot().active,
            parent=self,
        )
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _add_menu_action(
        self,
        menu: QMenu,
        command_id: str,
        label: str,
        callback: Callable[[], object],
        *,
        checkable: bool = False,
    ) -> QAction:
        """Create one menu action bound through the application shortcut registry."""
        action = QAction(label, self)
        action.setCheckable(checkable)
        action.triggered.connect(callback)
        self._register_menu_action(menu, command_id, action)
        return action

    def _register_menu_action(self, menu: QMenu, command_id: str, action: QAction) -> None:
        self._shortcut_registry.register(command_id, action)
        # The logical QMenu is not a visible native menu. Associate every
        # command with the window explicitly so its centralized shortcut stays
        # active while the in-window overlay is closed.
        self.addAction(action)
        menu.addAction(action)
        self._menu_actions[command_id] = action

    def _sync_theme_menu(self, mode: object) -> None:
        if isinstance(mode, ThemeMode):
            self._theme_actions[mode].setChecked(True)

    def _set_relay_state(self, channel: int, turn_on: bool) -> None:
        action_text = "打开" if turn_on else "关闭"
        try:
            self._services.manual_control.set_relay(channel, turn_on)
            self._notifications.info(f"继电器 Y{channel} 已{action_text}")
        except Exception as e:
            self._notifications.warning(
                f"继电器 Y{channel} {action_text}失败:\n{e}"
            )

    def record_trajectory(self, robot_name: str, *, create_action: bool = False) -> None:
        if not self._device_view_model.snapshot().robot_ready:
            self._notifications.warning(f"{robot_name.upper()} 未连接")
            return
        existing = getattr(self, "_recording_dialog", None)
        if existing is not None:
            existing.raise_()
            existing.activateWindow()
            return
        dialog = TrajectoryRecordingDialog(
            self, self._services.trajectory_teaching, robot_name,
            self._save_named_trajectory_action if create_action else None,
        )
        self._recording_dialog = dialog
        dialog.finished.connect(self._recording_finished)
        dialog.start()

    def _recording_finished(self, result: int) -> None:
        dialog = self._recording_dialog
        if dialog is None:
            return
        dialog.finished.disconnect(self._recording_finished)
        self._recording_dialog = None
        if dialog.saved_path:
            self._notifications.info(f"轨迹文件已保留: {dialog.saved_path}")
        dialog.deleteLater()

    def run_trajectory(self, robot_name: str) -> None:
        if not self._device_view_model.snapshot().robot_ready:
            self._notifications.warning(f"{robot_name.upper()} 未连接")
            return

        if not self._services.trajectory_teaching.supports_playback:
            self._notifications.warning("当前设备支持轨迹录制，但尚未接入通用轨迹回放。")
            return

        start_dir = self._trajectory_dir(robot_name)
        filename, _ = QFileDialog.getOpenFileName(
            self,
            f"选择 {robot_name.upper()} 轨迹",
            str(start_dir),
            "轨迹文件 (*.fmv *.txt);;所有文件 (*)"
        )
        if not filename:
            return

        try:
            trajectory_path = self._services.trajectory_teaching.import_trajectory(
                robot_name,
                filename,
            )
        except (OSError, ValueError) as exc:
            self._notifications.warning(f"轨迹文件导入失败: {exc}")
            return

        action = ActionDefinition(
            id=str(uuid4()),
            name=f"{robot_name.upper()} {trajectory_path.stem}",
            type=ActionType.TRAJECTORY,
            parameters={
                "robot": robot_name,
                "file_path": str(trajectory_path),
            },
        )
        self._start_sequence_execution([SequenceItem.from_definition(action)], display_list=None, label="轨迹")

    def on_trajectory_succeeded(self, message: str) -> None:
        self._notifications.info(message, title="轨迹", modal=True)

    def on_trajectory_failed(self, message: str) -> None:
        self._notifications.warning(message, title="轨迹")

    def _trajectory_dir(self, robot_name: str) -> Path:
        return self._services.trajectory_teaching.trajectory_directory(robot_name)

    def _set_trajectory_buttons_enabled(self, enabled: bool) -> None:
        self._render_device_state()
        if not enabled:
            for attr in (
                "record_robot1_path_btn",
                "run_robot1_path_btn",
                "record_robot2_path_btn",
                "run_robot2_path_btn",
            ):
                if hasattr(self, attr):
                    getattr(self, attr).setEnabled(False)

    def _pause_pose_refresh(self) -> None:
        self.pose_timer.stop()
        self._pose_poller.invalidate()
        self._pending_pose_copy = None

    def _on_teaching_session_changed(self, active: bool) -> None:
        if active:
            self._pause_pose_refresh()
        else:
            self._sync_pose_refresh(self._execution_view_model.snapshot().active)

    def _sync_pose_refresh(self, execution_active: bool) -> None:
        if (
            self.startup_state is not GuiStartupState.READY
            or execution_active
            or self._services.manual_control.teaching.active
        ):
            self._pause_pose_refresh()
        elif not self.pose_timer.isActive():
            self.pose_timer.start()
            self.refresh_arm_poses()

    def refresh_arm_poses(self) -> None:
        if not self.pose_timer.isActive():
            return
        self._pose_poller.request()
        self.refresh_external_localization()

    def _apply_arm_poses(self, poses: dict[str, list[float]]) -> None:
        # A skipped sample is not a new reading. Keep the last displayed pose.
        for name, pose in poses.items():
            self.robot_pose_cache[name] = pose
            self.device_pose_view.render_pose(name, self.format_pose_text(pose))
        pending, self._pending_pose_copy = self._pending_pose_copy, None
        if pending is not None:
            self._copy_sampled_pose(pending)

    def refresh_external_localization(self) -> None:
        try:
            receiver = self._services.external_localization
            position = receiver.latest(
                max_age=10.0,
                valid_only=False,
                wait_timeout=0.0,
            )
            if position is None:
                error = receiver.last_error
                text = f"UDP -- ({error})" if error else "UDP --"
                self.device_pose_view.render_localization(text)
                return
        except Exception as exc:
            self.device_pose_view.render_localization(f"UDP error: {exc}")
            return

        self.device_pose_view.render_localization(
            self.format_external_localization_text(position)
        )

    def _read_current_arm_pose_for_form(self, arm: str) -> list[float]:
        state = self._services.robot_query.try_read_state(arm)
        if state is None:
            raise RuntimeError(
                f"{arm}臂当前位姿不可用，请确认设备已连接并完成初始化"
            )
        return state.pose.to_list()

    def _read_current_arm_joints_for_form(self, arm: str) -> list[float]:
        state = self._services.robot_query.try_read_state(arm)
        if state is None or state.joints is None:
            raise RuntimeError(f"{arm}臂当前关节角不可用，请确认设备已初始化")
        return state.joints.to_list()

    def format_pose_text(self, pose: Sequence[float]) -> str:
        x_mm = pose[0] * 1000
        y_mm = pose[1] * 1000
        z_mm = pose[2] * 1000
        rx_deg = math.degrees(pose[3])
        ry_deg = math.degrees(pose[4])
        rz_deg = math.degrees(pose[5])
        return (
            f"X:{x_mm:.1f} Y:{y_mm:.1f} Z:{z_mm:.1f} mm | "
            f"RX:{rx_deg:.1f} RY:{ry_deg:.1f} RZ:{rz_deg:.1f} deg"
        )

    def format_external_localization_text(
        self,
        position: Mapping[str, int | float],
    ) -> str:
        age = max(0.0, time.time() - float(position.get("timestamp", 0.0)))
        tag_id = int(position.get("id", -99))
        if tag_id == -99:
            return f"Tag未检测 | age:{age:.1f}s"

        return (
            f"ID:{tag_id} | "
            f"X:{float(position.get('x', 0.0)):.2f}cm "
            f"Y:{float(position.get('y', 0.0)):.2f}cm "
            f"Angle:{float(position.get('angle', 0.0)):.2f}deg | "
            f"age:{age:.1f}s"
        )

    def copy_robot_pose(self, robot_name: str) -> None:
        if self.robot_pose_cache.get(robot_name) is None and self.pose_timer.isActive():
            self._pending_pose_copy = robot_name
            self._pose_poller.request()
            return
        self._copy_sampled_pose(robot_name)

    def _copy_sampled_pose(self, robot_name: str) -> None:
        pose = self.robot_pose_cache.get(robot_name)
        if pose is None:
            self._notifications.warning(f"{robot_name.upper()} 位姿不可用", modal=False)
            return

        pose_text = f"[{', '.join([f'{v:.6f}' for v in pose])}]"
        QApplication.clipboard().setText(pose_text)
        self._notifications.info(f"已复制 {robot_name.upper()} 位姿: {pose_text}")

    def initialize_robots(self) -> None:
        """初始化机械臂"""
        self._notifications.info("开始初始化机械臂...")

        try:
            self._services.devices.initialize(ROBOT_SYSTEM)
            self._render_device_state()
            self.refresh_arm_poses()
            self._notifications.info("机械臂初始化完成")
        except Exception as e:
            self._render_device_state()
            self._notifications.warning(
                f"机械臂初始化异常: {e}",
                modal=False,
            )

    def initialize_move_controller(self) -> None:
        """初始化底盘移动控制器"""
        try:
            self._notifications.info("初始化底盘移动控制器...")
            self._services.devices.initialize(MOBILE_BASE)
            self._notifications.info("底盘移动控制器初始化成功")
        except Exception as e:
            self._notifications.warning(
                f"底盘移动控制器初始化失败：{e}",
                modal=False,
            )

    def _render_device_state(self) -> None:
        state = self._device_view_model.snapshot()
        self.device_status_view.render_state(state)
        self.device_status_view.render_cameras(self._services.camera_access.status().cameras)
        self.workbench_view.status_bar.render_device_state(state)
        self.device_control_view.render_state(state)

    def initialize_body(self) -> None:
        """初始化身体（ModbusMotor）"""
        self._notifications.info("开始初始化身体...")

        try:
            self._services.devices.initialize(BODY_AXIS)
            self._render_device_state()
            self._notifications.info("身体初始化成功")
        except Exception as e:
            self._notifications.warning(
                f"身体初始化异常: {e}",
                modal=False,
            )
            self._render_device_state()

    def _collect_action_names(self) -> set[str]:
        """收集当前所有动作的名称（用于去重校验）"""
        names = set()
        for actions in self.actions.values():
            for a in actions:
                names.add(a.name)
        return names

    def _camera_choices(self, arm: str | None) -> list[tuple[str, str]]:
        """Return arm-specific relocalization cameras, or all logical cameras for inspection."""
        return list(
            self.settings.vision.camera_choices(
                CameraRole.RELOCALIZATION if arm else None,
                arm=arm,
            )
        )

    def create_action(self, category: ActionType | None = None) -> None:
        if category is None:
            category = self.action_library_view.current_category_type()
        if category is None:
            return
        resolved = self._resolve_action_type_for_current_category(category)
        if resolved is None:
            return
        action_type, move_target = resolved if isinstance(resolved, tuple) else (resolved, None)

        if action_type == ActionType.TRAJECTORY:
            self.create_trajectory_action()
            return

        dialog = ActionConfigDialog(
            action_type,
            existing_names=self._collect_action_names(),
            initial_variant=move_target,
            robot_provider=self.settings.robot.provider,
            joints_reader=self._read_current_arm_joints_for_form,
            pose_reader=self._read_current_arm_pose_for_form,
            localization_reader=self._services.external_localization.latest,
            station_choices_reader=self._services.vision.list_station_choices,
            camera_choices_reader=self._camera_choices,
            rack_choices_reader=self._services.racks.station_choices,
            shaker_choices=self._services.shaker_choices,
            frames=self._services.user_frames,
            tool_choices_reader=self._services.manual_control.end_effectors.choices,
            tool_description_reader=self._services.manual_control.end_effectors.describe_tool,
        )
        if dialog.exec():
            action = dialog.get_action_definition()
            self._services.composition.create_action(
                action,
                origin="gui",
            )
            self._reveal_created_action(action.id)

    def _reveal_created_action(self, action_id: str) -> None:
        self.action_library_view.reveal_action(action_id)
        if not self.action_library_view.isVisible():
            self.workflow_view.show_action_created()

    def create_trajectory_action(self) -> None:
        options = ["录制 R1", "录制 R2", "使用已有文件"]
        selected, ok = choose_item(
            self,
            "轨迹动作",
            "创建轨迹动作:",
            options,
        )
        if not ok:
            return

        if selected == "录制 R1":
            robot_name = "robot1"
            self.record_trajectory(robot_name, create_action=True)
            return
        elif selected == "录制 R2":
            robot_name = "robot2"
            self.record_trajectory(robot_name, create_action=True)
            return
        else:
            robot_options = ["R1", "R2"]
            robot_selected, robot_ok = choose_item(
                self,
                "轨迹执行机械臂",
                "选择执行轨迹的机械臂:",
                robot_options,
            )
            if not robot_ok:
                return
            robot_name = "robot2" if robot_selected == "R2" else "robot1"
            file_path, _ = QFileDialog.getOpenFileName(
                self,
                "选择轨迹文件",
                str(self._trajectory_dir(robot_name)),
                "轨迹文件 (*.fmv *.txt);;所有文件 (*)"
            )
            if not file_path:
                return
            try:
                file_path = str(
                    self._services.trajectory_teaching.import_trajectory(
                        robot_name,
                        file_path,
                    )
                )
            except (OSError, ValueError) as exc:
                self._notifications.warning(f"轨迹文件导入失败: {exc}")
                return

        if not file_path:
            return

        if not self._services.trajectory_teaching.supports_playback:
            self._notifications.info("轨迹文件已保留；当前设备尚未支持通用轨迹回放，不创建回放动作。")
            return

        with log_context(request_id=uuid4().hex, operation="trajectory.create_action"):
            try:
                self._name_and_save_trajectory_action(robot_name, file_path)
            except Exception:
                record_failure("trajectory.create.failed")
                raise

    def _name_and_save_trajectory_action(self, robot_name: str, file_path: str) -> None:
        record_stage("trajectory.name.begin", arm=robot_name)
        default_name = f"{robot_name.upper()} {Path(file_path).stem}"
        name, name_ok = ask_text(
            self,
            "轨迹动作名称",
            "动作名称:",
            text=default_name,
        )
        record_stage("trajectory.name.end", accepted=name_ok, length=len(name))
        if not name_ok:
            return

        name = name.strip() or default_name
        self._save_named_trajectory_action(robot_name, file_path, name)

    def _save_named_trajectory_action(self, robot_name: str, file_path: str, name: str) -> None:
        from uuid import uuid4

        action = ActionDefinition(
            id=str(uuid4()),
            name=name,
            type=ActionType.TRAJECTORY,
            parameters={
                "robot": robot_name,
                "file_path": file_path
            }
        )
        record_stage("trajectory.create.begin", action_id=action.id)
        self._services.composition.create_action(
            action,
            origin="gui",
        )
        record_stage("trajectory.create.end", action_id=action.id)
        self._reveal_created_action(action.id)
        self._notifications.info(f"轨迹动作已创建: {name}")

    def delete_action(self) -> None:
        action = self.action_library_view.selected_action()
        if action is None:
            self._notifications.warning("请先选择一个要删除的动作")
            return

        if action and action in self.actions[action.type]:
            self._services.composition.delete_action(
                action.id,
                origin="gui",
            )

    def edit_action(self) -> None:
        action = self.action_library_view.selected_action()
        if action is None:
            self._notifications.warning("请先选择要修改的动作")
            return

        rack = None
        if (self.settings.robot.provider == "tianji" and not self._services.simulation
                and action.type is ActionType.MOVE and action.parameters.get("模式") == "move_l"):
            try:
                rack = self._services.racks.teaching_station(action.name)
            except (ValueError, OSError) as error:
                self._notifications.warning(f"读取试管架配置失败，{error}")
                return
        action_data = {
            "id": action.id,
            "name": action.name,
            "parameters": action.parameters,
            "robot_profile_id": action.robot_profile_id,
        }
        dialog = ActionConfigDialog(
            action.type,
            action_data,
            self,
            existing_names=self._collect_action_names(),
            robot_provider=self.settings.robot.provider,
            joints_reader=self._read_current_arm_joints_for_form,
            pose_reader=(
                self._services.robot_query.read_rack_corner if rack
                else self._read_current_arm_pose_for_form
            ),
            localization_reader=self._services.external_localization.latest,
            station_choices_reader=self._services.vision.list_station_choices,
            camera_choices_reader=self._camera_choices,
            rack_choices_reader=self._services.racks.station_choices,
            shaker_choices=self._services.shaker_choices,
            frames=self._services.user_frames,
            tool_choices_reader=self._services.manual_control.end_effectors.choices,
            tool_description_reader=self._services.manual_control.end_effectors.describe_tool,
        )
        if not dialog.exec():
            return

        updated_action = dialog.get_action_definition()
        try:
            saved = self._services.composition.update_action(
                action.id,
                updated_action,
                origin="gui",
            )
        except KeyError:
            self._notifications.warning("未找到目标动作")
            return
        self.action_library_view.reveal_action(updated_action.id)
        if rack:
            self._save_rack_corner(rack, saved, dialog.action_form.captured_corner_joints)

    def _save_rack_corner(
        self, rack: str, action: ActionDefinition, joints: tuple[float, ...] | None,
    ) -> None:
        racks = self._services.racks
        params = action.parameters
        if (params.get("模式") != "move_l" or params.get("目标") != "机械臂"
                or (params.get("补偿") or {}).get("mode", "none") != "none"):
            joints = None
        try:
            update = racks.stage_corner(rack, action, joints)
            if joints is None:
                self._notifications.warning(
                    "动作已保存，未同步七轴标定。请在无补偿的直线动作中读取当前位姿，直接保存。"
                )
                return
            logger.info(
                "试管架示教 %s %s 参考系 %s 位姿 (m/rad) %s 同帧七轴角 (°) %s",
                rack, action.name, params.get("user_frame") or "世界", params["点位"], joints,
            )
            if update is None:
                self._notifications.info(
                    f"{rack} 已暂存 {racks.teaching_count(rack)}/4 个角点的七轴角。"
                    "请在本次应用会话内读取并保存其余角点。"
                )
                return
            if self._services.execution.snapshot().active:
                raise RuntimeError("任务执行中，无法更新标定")
            self._services.robot_query.check_rack_calibration(update.geometry, update.calibration)
            if not ask_confirmation(
                self, "同步四角七轴标定？",
                f"工位 {rack} 的四角位姿与同帧七轴角均通过正解核对。\n"
                "确认后会备份 stations.toml，替换本架四组关节角，将世界 Y 修正量设为 0 mm。"
                "不会移动机械臂、修改前置位或清除库存预留。\n"
                "四角动作已保存。同步后请核对实物和路径净空。",
            ):
                self._notifications.warning("已保留原七轴标定，四角动作已保存，请勿直接执行取放。")
                return
            if self._services.execution.snapshot().active:
                raise RuntimeError("任务执行中，无法更新标定")
            backup = racks.confirm_teaching(update)
            self._notifications.info(
                f"{rack} 已同步七轴标定。原配置备份在 {backup}。请按实物重新盘点库存。"
            )
        except Exception as error:
            logger.exception("试管架 %s 七轴标定未更新", rack)
            self._notifications.warning(f"动作已保存，七轴标定未更新。{error}")

    def load_actions(self) -> None:
        record_stage("action_list.refresh.begin")
        all_actions = self._services.composition.list_actions()
        for action_type in self.actions:
            self.actions[action_type].clear()

        for action in all_actions:
            self.actions[action.type].append(action)

        self.action_library_view.render_actions(all_actions)
        record_stage("action_list.refresh.end", count=len(all_actions))

    def _on_composition_changed(
        self,
        event: CompositionEvent,
    ) -> None:
        if event.change_type is CompositionChangeType.ACTIONS:
            self.load_actions()
            return
        if event.change_type is CompositionChangeType.TASKS:
            self.refresh_task_library()
            return
        if event.change_type is CompositionChangeType.SEQUENCE:
            if event.origin == "gui-canvas":
                return
            state = self._services.workflow_editing.snapshot()
            document = WorkflowDocument.from_entries(
                workflow_id=state.document.workflow_id,
                name=state.document.name,
                revision=state.document.revision,
                entries=self._services.composition.sequence_entries(),
                robot_profile_id=state.document.robot_profile_id,
                allow_remote=state.document.allow_remote,
            )
            self._services.workflow_editing.replace_document(document)
            self._render_sequence(document.to_entries())

    def _publish_current_sequence(self) -> None:
        state = self._services.workflow_editing.snapshot()
        document = WorkflowDocument.from_entries(
            workflow_id=state.document.workflow_id,
            name=state.document.name,
            revision=state.document.revision,
            entries=self.workflow_view.sequence_list.get_entries(),
            positions=state.document.position_map(),
            allow_remote=state.document.allow_remote,
            robot_profile_id=state.document.robot_profile_id,
        )
        self._services.workflow_editing.replace_document(document)

    def _render_sequence(
        self,
        entries: Sequence[SequenceEntry],
    ) -> None:
        self.workflow_view.sequence_list.render_entries(entries)

    def _insert_action_from_library(
        self,
        action: ActionDefinition,
    ) -> None:
        self.workflow_view.sequence_list.insert_after_selection(SequenceItem.from_definition(action))

    def _choose_node_for_insertion(self, target: InsertionTarget, kind: InsertKind) -> None:
        canvas = self.workflow_view.sequence_list
        revision = canvas.insertion_revision
        entry: SequenceEntry | None
        if kind is InsertKind.ACTION:
            action = self._choose_action("插入基础动作")
            entry = SequenceItem.from_definition(action) if action is not None else None
        else:
            entry = BlockCountDialog.choose(kind, self)
        if entry is None:
            return
        if revision != canvas.insertion_revision:
            self._notifications.warning("画布已更新，未插入节点。请重新选择插入位置。", modal=False)
            return
        canvas.insert_at(entry, target)

    def _choose_action_for_new_parallel_branch(self, parallel_uuid: str) -> None:
        action = self._choose_action("新增并行分支")
        if action is not None:
            self.workflow_view.sequence_list.add_parallel_branch(
                parallel_uuid,
                action,
            )

    def _choose_action(self, title: str) -> ActionDefinition | None:
        if not any(self.actions.values()):
            self._notifications.warning("动作库为空，请先点击画布上方的“新建基础动作”。")
            return None
        return ActionPickerDialog.choose(
            self.actions,
            title=title,
            parent=self,
        )


    def _resolve_action_type_for_current_category(
        self,
        category: ActionType,
    ) -> ActionType | tuple[ActionType, str] | None:
        action_type_map = {
            ActionType.INSPECT: ActionType.INSPECT,
            ActionType.CHANGE_GUN: ActionType.CHANGE_GUN,
            ActionType.TRAJECTORY: ActionType.TRAJECTORY,
        }
        if category is ActionType.MANIPULATE:
            options = ["执行器动作", "等待"]
            selected, ok = choose_item(
                self,
                "选择动作类型",
                "在执行类下创建:",
                options,
            )
            if not ok:
                return None
            return ActionType.WAIT if selected == "等待" else ActionType.MANIPULATE

        if category is ActionType.CENTRIFUGE_TRANSFER:
            selected, ok = choose_item(
                self,
                "选择工位转移动作",
                "请选择要编排的设备流程：",
                ["离心机取放", "振荡仪取放"],
            )
            if not ok:
                return None
            return (
                ActionType.CENTRIFUGE_TRANSFER
                if selected == "离心机取放"
                else ActionType.SHAKER_TRANSFER
            )

        # 移动类需要选择具体类型。
        if category is ActionType.MOVE:
            options = [
                "机械臂移动",
                "机械臂相对移动",
                "阵列孔位",
                "身体移动",
                "底盘移动",
            ]
            selected, ok = choose_item(
                self,
                "选择移动类型",
                "创建移动类动作:",
                options,
            )
            if not ok:
                return None
            if selected == "底盘移动":
                return ActionType.BASE_MOVE
            else:
                return (ActionType.MOVE, selected)

        if category is ActionType.VISION_CAPTURE:
            vision_types = {
                "视觉抓取": ActionType.VISION_CAPTURE,
                "视觉重定位": ActionType.VISION_RELOCALIZE,
                "离心管液面检测": ActionType.VISION_MENISCUS,
            }
            selected, ok = choose_item(
                self,
                "选择视觉动作",
                "创建视觉类动作:",
                list(vision_types),
            )
            if not ok:
                return None
            return vision_types[selected]

        return action_type_map.get(category)

    def refresh_task_library(self) -> None:
        self.task_library_view.task_library_list.clear()
        for summary in self._services.composition.list_tasks():
            task_name = summary.name
            display_name = _display_task_name(task_name)
            step_count = summary.step_count
            access_label = "远程" if summary.allow_remote else "仅本地"
            item = QListWidgetItem(f"{display_name} ({step_count} 步)")
            item.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            item.setSizeHint(QSize(100, 40))
            self.task_library_view.task_library_list.set_task_access(
                item, allow_remote=summary.allow_remote,
            )
            access_description = (
                "允许远程调用：是（仍受认证、控制权及服务端白名单限制）"
                if summary.allow_remote
                else "允许远程调用：否（仅本地使用，不对远程客户端开放）"
            )
            item.setToolTip(
                f"{display_name}\n步骤数: {step_count}\n{access_description}"
                "\n右键“编辑任务属性”可修改名称与远程调用设置。\n拖到组合计划中"
            )
            item.setData(Qt.ItemDataRole.AccessibleTextRole, f"{display_name}，{access_label}，{step_count} 步")
            item.setData(Qt.ItemDataRole.UserRole, task_name)
            self.task_library_view.task_library_list.addItem(item)

    def save_task(self) -> None:
        state = self._services.workflow_editing.snapshot()
        canvas = self.workflow_view.sequence_list
        entries = canvas.current_scope_entries()
        if not entries:
            self._notifications.warning("序列为空，无需保存")
            return
        scope_name = canvas.current_scope_name
        default_name = (
            scope_name
            or state.workflow_name.removesuffix(".workflow.json")
            or "未命名任务"
        )
        name, allow_remote, accepted = ask_workflow_save(
            self,
            text=default_name,
            allow_remote=state.document.allow_remote if scope_name is None else False,
        )
        if not accepted:
            return
        workflow_name = name.strip().removesuffix(".workflow.json")
        if not workflow_name:
            self._notifications.warning("流程名称不能为空")
            return
        try:
            stored_name, saved_state = self._services.workflow_editing.save_as(
                workflow_name,
                entries=entries if scope_name is not None else None,
                allow_remote=allow_remote,
            )
        except CompositionRevisionConflict:
            self._notifications.warning("保存失败：该任务已被其他入口修改")
            return
        except ValueError as error:
            self._notifications.warning(f"保存失败：{error}")
            return
        if scope_name is not None:
            self._render_sequence(saved_state.document.to_entries())
        self._notifications.info(f"任务已保存: {stored_name}")

    def edit_selected_task_properties(self) -> None:
        task_name = self._selected_task_name()
        if task_name is None:
            return
        try:
            document = self._services.composition.load_workflow(task_name)
            name, allow_remote, accepted = ask_task_properties(
                self, text=_display_task_name(task_name), allow_remote=document.allow_remote,
            )
            if not accepted:
                return
            stored_name = self._services.workflow_editing.update_task_properties(
                task_name, name, allow_remote=allow_remote,
                expected_revision=document.revision, expected_workflow_id=document.workflow_id,
            )
        except FileExistsError:
            self._notifications.warning("修改失败：同名任务已存在，请使用其他名称")
            return
        except FileNotFoundError:
            self._notifications.warning("修改失败：任务已不存在，请刷新列表")
            return
        except (ValueError, CompositionRevisionConflict) as error:
            self._notifications.warning(f"修改失败：{error}")
            return
        except OSError as error:
            logger.exception("Failed to update task properties: task=%s", task_name)
            self._notifications.warning(f"修改失败：无法写入任务文件（{error}）")
            return
        self.refresh_task_library()
        task_list = self.task_library_view.task_library_list
        for index in range(task_list.count()):
            if task_list.item(index).data(Qt.ItemDataRole.UserRole) == stored_name:
                task_list.setCurrentRow(index)
                break
        self._notifications.info(f"任务属性已更新: {stored_name}")

    def open_selected_task(self) -> None:
        task_name = self._selected_task_name()
        if task_name is None:
            return
        try:
            state = self._services.workflow_editing.open(task_name)
        except (FileNotFoundError, ValueError):
            self._notifications.warning(f"任务不存在: {task_name}")
            return
        self._render_sequence(state.document.to_entries())
        self._notifications.info(f"任务已打开: {task_name}")

    def insert_selected_task(self) -> None:
        task_name = self._selected_task_name()
        if task_name is None:
            return
        try:
            subworkflow = self._services.workflow_editing.instantiate(task_name)
        except (FileNotFoundError, ValueError):
            self._notifications.warning(f"任务不存在: {task_name}")
            return
        self.workflow_view.sequence_list.insert_after_selection(subworkflow)

    def _insert_subworkflow_by_name(self, task_name: str, index: int) -> None:
        subworkflow = self._instantiate_subworkflow(task_name)
        if subworkflow is None:
            return
        self.workflow_view.sequence_list.insert_entry(subworkflow, index)

    def _insert_subworkflow_into_loop_by_name(
        self,
        task_name: str,
        loop_uuid: str,
        child_index: int,
    ) -> None:
        subworkflow = self._instantiate_subworkflow(task_name)
        if subworkflow is None:
            return
        self.workflow_view.sequence_list.insert_subworkflow_into_loop(
            loop_uuid,
            child_index,
            subworkflow,
        )

    def _insert_subworkflow_into_parallel_by_name(
        self, task_name: str, parallel_uuid: str, branch_id: str, child_index: int,
    ) -> None:
        subworkflow = self._instantiate_subworkflow(task_name)
        if subworkflow is not None:
            self.workflow_view.sequence_list.insert_entry_into_parallel(
                parallel_uuid, branch_id, child_index, subworkflow,
            )

    def _instantiate_subworkflow(self, task_name: str) -> SubworkflowBlock | None:
        try:
            return self._services.workflow_editing.instantiate(task_name)
        except (FileNotFoundError, ValueError):
            self._notifications.warning(f"任务不存在: {task_name}")
            return None

    def _selected_task_name(self) -> str | None:
        item = self.task_library_view.task_library_list.currentItem()
        if item is None:
            self._notifications.warning("请先选择一个已保存任务")
            return None
        return str(item.data(Qt.ItemDataRole.UserRole))

    def load_task(self) -> None:
        filename, _ = QFileDialog.getOpenFileName(
            self,
            "加载任务序列",
            str(self._services.composition.workflows_directory),
            "工作流文件 (*.workflow.json)",
        )
        if filename:
            item_name = Path(filename).name
            try:
                state = self._services.workflow_editing.open(item_name)
            except (FileNotFoundError, ValueError):
                self._notifications.warning(f"任务不存在: {item_name}")
                return
            self._render_sequence(state.document.to_entries())
            self._notifications.info(f"任务已加载: {item_name}")

    def start_execution(self) -> None:
        entries = self._services.workflow_editing.snapshot().document.to_entries()
        if not entries:
            self._notifications.warning("请先添加动作到序列中")
            return

        self._start_sequence_execution(
            entries,
            display_list=self.workflow_view.sequence_list,
            label="动作编排序列",
        )

    def start_execution_from_selection(self) -> None:
        canvas = self.workflow_view.sequence_list
        node_id = canvas.selected_execution_start_node_id()
        if node_id is None:
            self._notifications.warning(
                "请在当前任务根画布单选一个顶层节点；循环、子流程和并行分支内部暂不支持作为起点",
                modal=False,
            )
            return
        entries = self._services.workflow_editing.snapshot().document.to_entries()
        self._start_sequence_execution(
            entries, display_list=canvas, label="选定节点及后续流程", start_node_id=node_id,
        )

    def _sync_start_from_selection_action(self) -> None:
        action = self._menu_actions.get("execution.start_selected")
        if action is not None:
            action.setEnabled(
                not self._execution_view_model.snapshot().active
                and self.workflow_view.sequence_list.selected_execution_start_node_id() is not None
            )

    def _confirm_execution_start(self, compiled: CompiledWorkflow) -> bool:
        entry = compiled.entries[0]
        if isinstance(entry, SequenceItem):
            name = entry.definition.name
        elif isinstance(entry, LoopBlock):
            name = f"循环（{entry.repeat_count} 次）"
        elif isinstance(entry, ParallelBlock):
            name = "并行块（全部分支）"
        else:
            name = entry.name
        confirmed = self._notifications.confirm(
            f"起点：{name}\n"
            f"执行范围：起点及后续 {len(compiled.entries) - 1} 个顶层节点"
            f"，共 {len(compiled.steps)} 个动作步骤。\n"
            f"跳过前面 {len(compiled.skipped_entries)} 个顶层节点。"
            "循环从第 1 轮开始，子流程和并行块完整执行。\n\n"
            "这是一次新的执行，不恢复前置动作或上次运行结果。"
            "请确认机械臂位置、工具和物料状态已满足起点要求。",
            title="从选中节点执行",
        )
        if confirmed:
            self._notifications.info(
                f"指定节点执行：起点={name}（{compiled.start_node_id}），"
                f"跳过 {len(compiled.skipped_entries)} 个顶层节点，"
                f"执行 {len(compiled.steps)} 个动作步骤"
            )
        return confirmed

    def execute_wake_welcome_workflow(self, workflow_name: str) -> None:
        """Execute the configured wake workflow without replacing the editor document."""
        if self._execution_view_model.snapshot().active:
            self._notifications.warning(
                f"跳过唤醒欢迎工作流，当前已有序列在执行: {workflow_name}",
                modal=False,
            )
            return

        try:
            entries = self._services.composition.load_task(workflow_name)
        except FileNotFoundError:
            entries = ()
        if not entries:
            self._notifications.warning(
                f"跳过唤醒欢迎工作流，工作流不存在或为空: {workflow_name}",
                modal=False,
            )
            return

        self._start_sequence_execution(entries, display_list=None, label="唤醒欢迎工作流")

    def _start_sequence_execution(
        self,
        sequence: Sequence[SequenceEntry],
        display_list: WorkflowCanvasWidget | None = None,
        label: str = "序列",
        *,
        start_node_id: str | None = None,
    ) -> None:
        if self._execution_view_model.snapshot().active:
            self._notifications.warning("当前已有序列正在执行")
            return

        if display_list is not None:
            try:
                state = self._services.workflow_editing.snapshot()
                document = WorkflowDocument.from_entries(
                    workflow_id=state.document.workflow_id,
                    name=state.document.name,
                    revision=state.document.revision,
                    entries=sequence,
                    robot_profile_id=state.document.robot_profile_id,
                )
                compiled = self._services.workflow_compiler.compile(document, start_node_id=start_node_id)
            except (WorkflowCompilationError, ValueError) as exc:
                self._notifications.warning(
                    f"工作流校验失败：{exc}",
                    modal=False,
                )
                return
            preflight = self._services.workflow_preflight.check(compiled)
            if not preflight.ready:
                self._notifications.warning(
                    "执行前检查未通过：\n"
                    + "\n".join(issue.message for issue in preflight.issues),
                    modal=False,
                )
                return
            if start_node_id is not None and not self._confirm_execution_start(compiled):
                return
            display_list.begin_execution(compiled)
            plan = compiled.plan
        else:
            entries = [
                entry
                for entry in sequence
                if isinstance(
                    entry,
                    (SequenceItem, LoopBlock, ParallelBlock, SubworkflowBlock),
                )
            ]
            plan = None

        self._notifications.info(f"开始执行{label}...")
        self._execution_display_list = display_list
        self._set_trajectory_buttons_enabled(False)
        self._pause_pose_refresh()

        submitted = (
            self._execution_bridge.execute_plan(plan, origin="gui")
            if plan is not None
            else self._execution_bridge.execute_sequence_items(entries, origin="gui")
        )
        if not submitted:
            if display_list is not None:
                display_list.finish_execution()
            self._set_trajectory_buttons_enabled(True)
            self._render_execution_state()
            self._notifications.warning("提交执行失败")

    def toggle_pause(self) -> None:
        before = self._execution_view_model.snapshot()
        after = self._execution_view_model.toggle_pause()
        if after.state is before.state:
            return
        self._render_execution_state()
        self._notifications.info(
            "执行继续" if after.can_pause else "执行暂停"
        )

    def stop_execution(self) -> None:
        state = self._execution_view_model.snapshot()
        if state.can_cancel:
            self._execution_view_model.cancel()
            self._notifications.warning(
                "已发送任务停止请求（非硬件急停，将在当前动作可中断点停止）"
                , modal=False
            )
        else:
            self._notifications.info("当前没有正在执行的任务")

    def request_safety_stop(self, mode: StopMode) -> None:
        if not self._execution_bridge.request_safety_stop(mode):
            self._notifications.warning(
                "已有设备停止请求正在处理中",
                modal=False,
            )

    def on_execution_completed(self, success: bool) -> None:
        message = "序列执行成功" if success else "序列执行失败或已停止"
        if success:
            self._notifications.info(message)
        else:
            self._notifications.warning(message, modal=False)
        self._render_execution_state()
        display_list = self._execution_display_list
        if display_list is not None:
            display_list.finish_execution()
        self._execution_display_list = self.workflow_view.sequence_list
        self._set_trajectory_buttons_enabled(True)

    def _render_execution_state(self) -> None:
        if self.startup_state is GuiStartupState.CLOSED:
            return
        state = self._execution_view_model.snapshot()
        self._sync_pose_refresh(state.active)
        self.device_control_view.set_execution_active(state.active)
        if self._end_effector_controls is not None:
            self._end_effector_controls.setEnabled(bool(self.settings.end_effectors.mounts))
            self._end_effector_controls.set_execution_active(state.active)
        if not state.active:
            self._manual_rotation_parameters = None
        self.workflow_view.render_execution_controls(
            state.pause_button_text,
            state.can_pause or state.can_resume,
            state.can_cancel,
        )
        self._sync_start_from_selection_action()

    def on_step_started(self, index: int, item: SequenceItem) -> None:
        if item.definition.id == self._manual_rotation_action_id:
            self._manual_rotation_parameters = dict(item.definition.parameters)
        display_list = self._execution_display_list
        if display_list is not None:
            self._ensure_canvas_execution_mapping(display_list)
            display_list.update_execution_step(index, item)

    def on_step_completed(self, index: int, item: SequenceItem) -> None:
        self._manual_rotation_parameters = None
        display_list = self._execution_display_list
        if display_list is not None:
            self._ensure_canvas_execution_mapping(display_list)
            display_list.update_execution_step(index, item)

    def on_step_failed(
        self,
        index: int,
        item: SequenceItem,
        error_msg: str,
    ) -> None:
        display_list = self._execution_display_list
        if display_list is not None:
            self._ensure_canvas_execution_mapping(display_list)
            display_list.update_execution_step(index, item)
        self._notifications.error(
            f"步骤 {index + 1} 失败:\n{error_msg}",
            title="执行失败",
        )

    def on_loop_progress(
        self,
        loop_uuid: str,
        current_iteration: int,
        total_iterations: int,
    ) -> None:
        del total_iterations
        display_list = self._execution_display_list
        if display_list is not None:
            self._ensure_canvas_execution_mapping(display_list)
            display_list.update_loop_progress(loop_uuid, current_iteration)

    def on_parallel_branch_state(
        self,
        parallel_uuid: str,
        branch_id: str,
        state: str,
        error: str,
    ) -> None:
        display_list = self._execution_display_list
        if display_list is not None:
            self._ensure_canvas_execution_mapping(display_list)
            display_list.update_parallel_branch_state(
                parallel_uuid,
                branch_id,
                state,
            )
        if error:
            self._notifications.error(
                f"并行分支执行失败：{error}",
                title="并行执行失败",
                modal=False,
            )

    def _ensure_canvas_execution_mapping(
        self,
        display_list: WorkflowCanvasWidget,
    ) -> None:
        if display_list.execution_mapping_active:
            return
        state = self._services.workflow_editing.snapshot()
        entries = state.document.to_entries()
        if not entries:
            return
        document = WorkflowDocument.from_entries(
            workflow_id=state.document.workflow_id,
            name=state.document.name,
            revision=state.document.revision,
            entries=entries,
            robot_profile_id=state.document.robot_profile_id,
        )
        try:
            compiled = self._services.workflow_compiler.compile(document)
        except WorkflowCompilationError:
            return
        display_list.begin_execution(compiled)

    def move_item_up(self) -> None:
        self.workflow_view.sequence_list.move_selected(-1)

    def move_item_down(self) -> None:
        self.workflow_view.sequence_list.move_selected(1)

    def delete_item(self) -> None:
        canvas = self.workflow_view.sequence_list
        if not canvas.selected_entry_ids():
            self._notifications.warning("请先选择要删除的节点")
            return
        canvas.delete_selected()

    def repeat_sequence_selection(self) -> None:
        """将选中的连续动作包裹为 LoopBlock 循环容器"""
        rows = self.workflow_view.sequence_list.selected_entry_rows()
        if not rows:
            self._notifications.warning("请选择要循环的连续动作")
            return
        if rows != list(range(rows[0], rows[-1] + 1)):
            self._notifications.warning("只能循环连续选中的项目")
            return

        selected_loop = self.workflow_view.sequence_list.current_loop_block()
        initial_count = (
            selected_loop.repeat_count
            if len(rows) == 1 and selected_loop is not None
            else 2
        )

        repeat_count, ok = ask_integer(
            self,
            "循环执行",
            "循环次数 n:",
            initial_count,
            2,
            MAX_LOOP_REPEATS,
            1,
        )
        if not ok or repeat_count <= 1:
            return

        if len(rows) == 1 and selected_loop is not None:
            self.workflow_view.sequence_list.update_current_loop_count(
                repeat_count
            )
            self._notifications.info(
                f"循环次数已更新为 {repeat_count}"
            )
            return

        try:
            total_steps = self.workflow_view.sequence_list.wrap_selected_in_loop(
                repeat_count
            )
        except ValueError as exc:
            self._notifications.warning(str(exc))
            return
        self._notifications.info(
            f"已创建循环块，共 {total_steps} 步"
        )

    def _selected_contiguous_rows(
        self,
        list_widget: QListWidget,
        empty_message: str,
    ) -> list[int] | None:
        rows = sorted(
            index.row() for index in list_widget.selectedIndexes()
        )
        if not rows:
            self._notifications.warning(empty_message)
            return None
        if rows != list(range(rows[0], rows[-1] + 1)):
            self._notifications.warning("只能循环连续选中的项目")
            return None
        return rows

    def edit_sequence_item(self) -> None:
        if len(self.workflow_view.sequence_list.selected_entry_ids()) > 1:
            self._notifications.warning("一次只能修改一个节点，请单独选中要修改的节点。", modal=False)
            return
        if self._execution_view_model.snapshot().active:
            entry = self.workflow_view.sequence_list.current_entry()
            if entry is not None:
                name = entry.definition.name if isinstance(entry, SequenceItem) else "流程容器"
                NodeInspectionDialog(name, entry.to_dict(), self).exec()
            return
        seq_item = self.workflow_view.sequence_list.current_sequence_item()
        if seq_item is None:
            loop = self.workflow_view.sequence_list.current_loop_block()
            if loop is None:
                self._notifications.warning("请先选择要修改的序列项")
                return
            repeat_count, accepted = ask_integer(
                self,
                "修改循环次数",
                "循环次数:",
                loop.repeat_count,
                2,
                MAX_LOOP_REPEATS,
                1,
            )
            if accepted:
                self.workflow_view.sequence_list.update_current_loop_count(
                    repeat_count
                )
            return

        action_def = seq_item.definition
        action_data = {
            "id": action_def.id,
            "name": action_def.name,
            "parameters": action_def.parameters,
            "robot_profile_id": action_def.robot_profile_id,
        }
        dialog = ActionConfigDialog(
            action_def.type,
            action_data,
            self,
            robot_provider=self.settings.robot.provider,
            joints_reader=self._read_current_arm_joints_for_form,
            pose_reader=self._read_current_arm_pose_for_form,
            localization_reader=self._services.external_localization.latest,
            station_choices_reader=self._services.vision.list_station_choices,
            camera_choices_reader=self._camera_choices,
            rack_choices_reader=self._services.racks.station_choices,
            shaker_choices=self._services.shaker_choices,
            frames=self._services.user_frames,
            tool_choices_reader=self._services.manual_control.end_effectors.choices,
            tool_description_reader=self._services.manual_control.end_effectors.describe_tool,
            allow_node_output=True,
            node_output=seq_item.output,
        )
        if not dialog.exec():
            return

        updated_definition = dialog.get_action_definition()
        self.workflow_view.sequence_list.update_current_action(
            updated_definition, output=dialog.get_node_output(), update_output=True,
        )
        self._notifications.info(f"已更新序列动作: {updated_definition.name}")

    def add_ai_sequence(
        self,
        sequence: Sequence[SequenceItem | dict[str, Any]],
        replace: bool = False,
        stagger_interval_ms: int = 0,
    ) -> None:
        """将 AI 规划的动作同步到右侧序列区；replace=True 时先清空。
        stagger_interval_ms>0 时按间隔逐项出现（类似从左拖到右侧的观感），需与执行启动延迟配合。"""
        if not sequence:
            return
        normalized: list[SequenceItem] = []
        for raw in sequence:
            if isinstance(raw, dict):
                normalized.append(SequenceItem.from_dict(raw))
            else:
                normalized.append(raw)
        if stagger_interval_ms <= 0:
            if replace:
                self.workflow_view.sequence_list.render_entries(normalized)
                self._publish_current_sequence()
            else:
                for item in normalized:
                    self.workflow_view.sequence_list.insert_entry(item)
            self._notifications.info(
                f"已同步执行序列到右侧，共 {len(normalized)} 个动作"
            )
            return

        from PySide6.QtCore import QTimer

        if replace:
            self.workflow_view.sequence_list.render_entries(())
            self._publish_current_sequence()
        self._notifications.info(
            f"正在将 {len(normalized)} 个动作载入右侧序列区（逐项显示）..."
        )

        for i, item in enumerate(normalized):
            item.status = SequenceItemStatus.PENDING

            def make_add(seq_item: SequenceItem) -> Callable[[], None]:
                def _add() -> None:
                    self.workflow_view.sequence_list.insert_entry(seq_item)

                return _add

            QTimer.singleShot(stagger_interval_ms * i, make_add(item))

    def clear_sequence(self) -> None:
        if self._notifications.confirm("确定要清空所有序列吗？"):
            self.workflow_view.sequence_list.render_entries(())
            self._publish_current_sequence()
            self._notifications.info("序列已清空")

    def refresh_sequence_numbers(
        self,
        selected_row: int | None = None,
    ) -> None:
        """Keep the selected canvas node visible after external operations."""
        if selected_row is not None:
            self.workflow_view.sequence_list.set_current_entry_row(selected_row)

    def test_camera(self) -> None:
        """
        在后台逐路验证已配置相机，完成后关闭全部采集管线。
        """
        self.action_library_view.set_camera_test_running(True)

        class _TestWorker(QThread):
            result = Signal(bool, str)

            def __init__(self, services: ApplicationServices):
                super().__init__()
                self._services = services

            def run(self) -> None:
                try:
                    status = self._services.camera_access.probe_all()
                    healthy = [
                        str(camera.get("name", "?"))
                        for camera in status.cameras
                        if camera.get("frame_received")
                    ]
                    failed = [
                        f"{camera.get('name', '?')}: {camera.get('error', '未获得帧')}"
                        for camera in status.cameras
                        if not camera.get("frame_received")
                    ]
                    summary = f"正常 {len(healthy)} 路"
                    if healthy:
                        summary += f" ({', '.join(healthy)})"
                    if failed:
                        summary += f"；异常 {len(failed)} 路 ({'; '.join(failed)})"
                    self.result.emit(status.available, summary)
                    return

                except Exception as e:
                    self.result.emit(False, f"测试异常: {str(e)}")
                    return

        def on_result(success: bool, msg: str) -> None:
            message = f"[相机测试] {msg}"
            self._render_device_state()
            if success:
                self._notifications.info(message)
            else:
                self._notifications.warning(message, modal=False)
            self.action_library_view.set_camera_test_running(False)

        self._camera_test_thread = _TestWorker(self._services)
        self._camera_test_thread.result.connect(on_result)
        self._camera_test_thread.start()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        dialog = getattr(self, "_recording_dialog", None)
        if dialog is not None:
            dialog.reject()
            event.ignore()
            return
        self.prepare_shutdown()
        event.accept()

    def prepare_shutdown(self) -> None:
        """Stop GUI producers before the event loop can accept late callbacks."""
        if self.startup_state is GuiStartupState.CLOSED:
            return
        begin_gui_shutdown("主窗口正在关闭")
        logger.info("应用正在关闭，后台资源将按顺序释放")
        self._notifications.begin_shutdown()
        self._notifications.info("应用正在关闭，后台资源将按顺序释放...")
        self._startup_begin_timer.stop()
        self._unsubscribe_execution()
        self._pause_pose_refresh()
        self._pose_poller.prepare_shutdown()
        self._teaching_controller.prepare_shutdown()
        self._end_effector_status.prepare_shutdown()
        execution_state = self._execution_view_model.snapshot()
        if execution_state.active:
            self._execution_view_model.cancel()
        camera_thread = self._camera_test_thread
        if camera_thread is not None and camera_thread.isRunning():
            camera_thread.requestInterruption()
        if self._hardware_startup_worker is not None:
            self._hardware_startup_worker.request_stop()
        self.ai_assistant_view.prepare_shutdown()
        self.workbench_view.persist_layout()
        self._composition_bridge.close()
        self._startup_lifecycle.close()

    def shutdown_after_event_loop(self) -> None:
        """Join GUI workers before their Qt owners and services are destroyed."""
        self._pose_poller.shutdown()
        self._teaching_controller.shutdown()
        self._end_effector_status.shutdown()
        hardware_thread = self._hardware_startup_thread
        if hardware_thread is not None and hardware_thread.isRunning():
            if self._hardware_startup_worker is not None:
                self._hardware_startup_worker.request_stop()
            hardware_thread.quit()
            if not hardware_thread.wait(10_000):
                logger.warning(
                    "设备初始化线程未在 10 秒内退出；继续等待资源释放，"
                    "避免在线程运行时销毁 Qt 对象"
                )
                hardware_thread.wait()
        camera_thread = self._camera_test_thread
        if camera_thread is not None and camera_thread.isRunning():
            camera_thread.requestInterruption()
            if not camera_thread.wait(2000):
                logger.warning(
                    "相机测试线程未在 2 秒内退出；继续等待资源释放，"
                    "避免在线程运行时销毁 Qt 对象"
                )
                camera_thread.wait()
        self.ai_assistant_view.shutdown()
