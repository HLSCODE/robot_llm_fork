from __future__ import annotations

from collections.abc import Callable, Sequence

from PySide6.QtCore import QEvent, QMimeData, QPoint, QSize, Qt, Signal
from PySide6.QtGui import QAction, QDrag
from PySide6.QtWidgets import (
    QApplication,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from ...domain.models import ActionDefinition, ActionType
from ...devices import StopMode
from .action_tree import ACTION_LIBRARY_CATEGORIES, ActionCategoryTree
from .control_panel import ControlPanel
from .node_insertion import NodeInsertionMenu
from .workflow_canvas import InsertionTarget, WorkflowCanvasWidget
from ..icons import IconName, themed_icon
from ..drag_preview import create_drag_card_preview, execute_library_drag
from ..toolbars import PaneHeader
from ..widget_style import RoundedMenu


class TaskLibraryListWidget(QListWidget):
    _ALLOW_REMOTE_ROLE = Qt.ItemDataRole.UserRole + 1

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setDragEnabled(True)
        self.setViewMode(QListWidget.ViewMode.ListMode)
        self.setIconSize(QSize(28, 28))
        self.setSpacing(2)
        self.setResizeMode(QListWidget.ResizeMode.Adjust)
        self._canvas_scale_provider: Callable[[], float] = lambda: 1.0

    def set_canvas_scale_provider(self, provider: Callable[[], float]) -> None:
        self._canvas_scale_provider = provider

    def set_task_access(self, item: QListWidgetItem, *, allow_remote: bool) -> None:
        item.setData(self._ALLOW_REMOTE_ROLE, allow_remote)
        self._refresh_task_icon(item)

    def _refresh_task_icon(self, item: QListWidgetItem) -> None:
        allow_remote = item.data(self._ALLOW_REMOTE_ROLE) is True
        item.setIcon(themed_icon(
            self,
            IconName.TASK_REMOTE if allow_remote else IconName.TASK_LOCAL,
            size=20,
            color=self.palette().highlight().color(),
        ))

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() not in {
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
        }:
            return
        for index in range(self.count()):
            self._refresh_task_icon(self.item(index))

    def startDrag(self, supported_actions: Qt.DropAction) -> None:  # noqa: N802
        del supported_actions
        current_item = self.currentItem()
        if current_item is None:
            return
        task_name = current_item.data(Qt.ItemDataRole.UserRole)
        if not task_name:
            return

        mime = QMimeData()
        mime.setData("application/x-task-name", task_name.encode("utf-8"))
        drag = QDrag(self)
        drag.setMimeData(mime)
        accent = QApplication.palette().highlight().color()
        preview = create_drag_card_preview(
            self,
            title=current_item.text(),
            subtitle="已保存任务 · 拖入画布",
            icon=current_item.icon(),
            accent=accent,
            canvas_scale=self._canvas_scale_provider(),
        )
        execute_library_drag(drag, self, preview)


class _ActionCategoryMenu(RoundedMenu):
    """Offer the same creation categories from either toolbar."""

    category_selected = Signal(object)

    def __init__(self, button: QWidget) -> None:
        super().__init__(button)
        for category, title in ACTION_LIBRARY_CATEGORIES:
            command = QAction(title, self)
            command.setData(category)
            self.addAction(command)
        self.triggered.connect(self._select_category)

    def _select_category(self, command: QAction) -> None:
        self.category_selected.emit(command.data())

    def popup_below_button(self) -> None:
        button = self.parentWidget()
        self.popup(button.mapToGlobal(QPoint(0, button.height())))


class ActionLibraryView(QWidget):
    create_requested = Signal()
    edit_requested = Signal()
    delete_requested = Signal()
    camera_test_requested = Signal()
    action_insert_requested = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pending_reveal_id: str | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        self.header = PaneHeader("基础动作")
        self.create_button = self.header.add_action(
            IconName.ADD, "新建动作", self._request_create,
        )
        self.edit_button = self.header.add_action(
            IconName.EDIT, "修改选中动作", self.edit_requested.emit,
        )
        self.delete_button = self.header.add_action(
            IconName.DELETE, "删除选中动作", self.delete_requested.emit,
        )
        self.camera_test_button = self.header.add_action(
            IconName.CAMERA, "重新检测相机", self.camera_test_requested.emit,
        )
        self.collapse_button = self.header.add_action(
            IconName.COLLAPSE_ALL, "全部折叠", self._collapse_all,
        )
        layout.addWidget(self.header)
        self.action_tree = ActionCategoryTree()
        self.action_tree.action_selected.connect(self.action_insert_requested.emit)
        self.action_tree.create_requested.connect(self.create_requested.emit)
        self.action_tree.itemSelectionChanged.connect(self._update_commands)
        self.action_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.action_tree.customContextMenuRequested.connect(self._show_action_context_menu)
        self.category_menu = _ActionCategoryMenu(self.create_button)
        self.category_menu.category_selected.connect(self._create_in_category)
        layout.addWidget(self.action_tree, stretch=1)
        self._update_commands()

    def _request_create(self) -> None:
        if self.current_category_type() is None:
            self.category_menu.popup_below_button()
            return
        self.create_requested.emit()

    def _create_in_category(self, category: ActionType) -> None:
        self.action_tree.select_category(category)
        self.create_requested.emit()

    def current_category_type(self) -> ActionType | None:
        return self.action_tree.current_category()

    def selected_action(self) -> ActionDefinition | None:
        return self.action_tree.selected_action()

    def render_actions(self, actions: Sequence[ActionDefinition]) -> None:
        self.action_tree.render_actions(actions)
        if self._pending_reveal_id is not None:
            self.reveal_action(self._pending_reveal_id)

    def reveal_action(self, action_id: str) -> None:
        self._pending_reveal_id = (
            None if self.action_tree.reveal_action(action_id) else action_id
        )

    def _collapse_all(self) -> None:
        self.action_tree.collapseAll()

    def _update_commands(self) -> None:
        selected = self.selected_action() is not None
        self.edit_button.setEnabled(selected)
        self.delete_button.setEnabled(selected)
        category = self.current_category_type()
        title = dict(ACTION_LIBRARY_CATEGORIES).get(category) if category is not None else None
        label = f"新建{title}动作" if title else "新建动作（选择分类）"
        self.create_button.setToolTip(label)
        self.create_button.setAccessibleName(label)

    def set_canvas_scale_provider(self, provider: Callable[[], float]) -> None:
        self.action_tree.set_canvas_scale_provider(provider)

    def set_camera_test_running(self, running: bool) -> None:
        self.camera_test_button.setEnabled(not running)
        label = "正在重新检测相机" if running else "重新检测相机"
        self.camera_test_button.setToolTip(label)
        self.camera_test_button.setAccessibleName(label)

    def _show_action_context_menu(self, position: QPoint) -> None:
        item = self.action_tree.itemAt(position)
        if item is None:
            return
        self.action_tree.setCurrentItem(item)
        action = self.selected_action()
        if action is None:
            return
        menu = self._create_action_context_menu(action)
        menu.exec(self.action_tree.viewport().mapToGlobal(position))

    def _create_action_context_menu(self, action: ActionDefinition) -> QMenu:
        menu = RoundedMenu(self)
        insert = menu.addAction(
            themed_icon(self, IconName.INSERT, size=16), "插入到画布",
        )
        insert.triggered.connect(
            lambda _checked=False: self.action_insert_requested.emit(action)
        )
        edit = menu.addAction(themed_icon(self, IconName.EDIT, size=16), "修改动作")
        edit.triggered.connect(lambda _checked=False: self.edit_requested.emit())
        menu.addSeparator()
        delete = menu.addAction(themed_icon(self, IconName.DELETE, size=16), "删除动作")
        delete.triggered.connect(lambda _checked=False: self.delete_requested.emit())
        return menu


class TaskLibraryView(QWidget):
    task_open_requested = Signal()
    task_insert_requested = Signal()
    task_properties_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        header = PaneHeader("已保存任务")
        self.open_button = header.add_action(
            IconName.OPEN,
            "打开选中任务",
            self.task_open_requested.emit,
        )
        self.properties_button = header.add_action(
            IconName.EDIT, "编辑任务属性", self.task_properties_requested.emit,
        )
        self.insert_button = header.add_action(
            IconName.INSERT,
            "插入到当前任务",
            self.task_insert_requested.emit,
        )
        layout.addWidget(header)
        self.task_library_list = TaskLibraryListWidget()
        self.task_library_list.setMinimumHeight(140)
        self.task_library_list.itemDoubleClicked.connect(
            lambda _: self.task_open_requested.emit()
        )
        self.task_library_list.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )
        self.task_library_list.customContextMenuRequested.connect(
            self._show_context_menu
        )
        self.properties_button.setEnabled(False)
        self.task_library_list.itemSelectionChanged.connect(
            lambda: self.properties_button.setEnabled(self.task_library_list.currentItem() is not None)
        )
        layout.addWidget(self.task_library_list, stretch=1)

    def set_canvas_scale_provider(self, provider: Callable[[], float]) -> None:
        self.task_library_list.set_canvas_scale_provider(provider)

    def _show_context_menu(self, position: QPoint) -> None:
        item = self.task_library_list.itemAt(position)
        if item is None:
            return
        self.task_library_list.setCurrentItem(item)
        menu = QMenu(self)
        menu.addAction("打开", self.task_open_requested.emit)
        menu.addAction("编辑任务属性…", self.task_properties_requested.emit)
        menu.addAction("插入到当前任务", self.task_insert_requested.emit)
        menu.exec(self.task_library_list.viewport().mapToGlobal(position))


class WorkflowEditorView(QWidget):
    save_requested = Signal()
    create_action_requested = Signal(object)
    clear_requested = Signal()
    start_requested = Signal()
    start_from_selected_requested = Signal()
    pause_requested = Signal()
    stop_requested = Signal()
    safety_stop_requested = Signal(object)
    move_up_requested = Signal()
    move_down_requested = Signal()
    edit_requested = Signal()
    repeat_requested = Signal()
    delete_requested = Signal()
    insert_node_requested = Signal(object, object)
    add_parallel_branch_requested = Signal(str)
    insert_subworkflow_requested = Signal(str, int)
    insert_subworkflow_in_loop_requested = Signal(str, str, int)
    insert_subworkflow_in_parallel_requested = Signal(str, str, str, int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(2)
        self.control_panel = ControlPanel()
        self.sequence_list = WorkflowCanvasWidget()
        self.sequence_list.setMinimumHeight(140)
        self._connect_control_panel()
        layout.addWidget(self.control_panel)
        layout.addWidget(self.sequence_list, stretch=1)
        self.sequence_list.edit_requested.connect(self.edit_requested)
        self.sequence_list.start_from_selected_requested.connect(self.start_from_selected_requested)
        self.insertion_menu = NodeInsertionMenu(self)
        self.insertion_menu.kind_selected.connect(self.insert_node_requested)
        self.sequence_list.insertion_invalidated.connect(self.insertion_menu.invalidate)
        self.sequence_list.insert_action_requested.connect(self._insert_at_root)
        self.sequence_list.insert_loop_action_requested.connect(self._insert_in_loop)
        self.sequence_list.insert_parallel_action_requested.connect(self._insert_in_branch)
        self.sequence_list.add_parallel_branch_requested.connect(
            self.add_parallel_branch_requested.emit
        )
        self.sequence_list.insert_subworkflow_requested.connect(
            self.insert_subworkflow_requested.emit
        )
        self.sequence_list.insert_subworkflow_in_loop_requested.connect(
            self.insert_subworkflow_in_loop_requested.emit
        )
        self.sequence_list.insert_subworkflow_in_parallel_requested.connect(
            self.insert_subworkflow_in_parallel_requested.emit
        )
        self.sequence_list.wrap_selection_requested.connect(
            self.repeat_requested.emit
        )

    def show_action_created(self) -> None:
        button = self.control_panel.create_action_btn
        if button.isVisible():
            QToolTip.showText(
                button.mapToGlobal(button.rect().bottomLeft()),
                "已添加到基础动作库", button, button.rect(), 2000,
            )

    def _insert_at_root(self, index: int) -> None:
        self._show_insertion_menu(InsertionTarget(index))

    def _insert_in_loop(self, loop: str, index: int) -> None:
        self._show_insertion_menu(InsertionTarget(index, loop))

    def _insert_in_branch(self, block: str, branch: str, index: int) -> None:
        self._show_insertion_menu(InsertionTarget(index, block, branch))

    def _show_insertion_menu(self, target: InsertionTarget) -> None:
        self.insertion_menu.show_at(target, self.sequence_list)

    def _request_quick_stop(self) -> None:
        self.safety_stop_requested.emit(StopMode.QUICK)

    def _request_emergency_stop(self) -> None:
        self.safety_stop_requested.emit(StopMode.EMERGENCY)

    def _connect_control_panel(self) -> None:
        controls = self.control_panel
        self.create_action_menu = _ActionCategoryMenu(controls.create_action_btn)
        controls.create_action_clicked.connect(self.create_action_menu.popup_below_button)
        self.create_action_menu.category_selected.connect(self.create_action_requested)
        for source, target in (
            (controls.save_clicked, self.save_requested),
            (controls.clear_clicked, self.clear_requested),
            (controls.start_clicked, self.start_requested),
            (controls.pause_clicked, self.pause_requested),
            (controls.stop_clicked, self.stop_requested),
            (controls.move_up_clicked, self.move_up_requested),
            (controls.move_down_clicked, self.move_down_requested),
            (controls.edit_clicked, self.edit_requested),
            (controls.repeat_clicked, self.repeat_requested),
            (controls.delete_clicked, self.delete_requested),
        ):
            source.connect(target.emit)
        controls.quick_stop_clicked.connect(self._request_quick_stop)
        controls.emergency_stop_clicked.connect(self._request_emergency_stop)
        controls.undo_clicked.connect(self.sequence_list.undo)
        controls.redo_clicked.connect(self.sequence_list.redo)
        controls.parallel_clicked.connect(self.sequence_list.wrap_selected_in_parallel)
        self.sequence_list.parallel_available_changed.connect(controls.parallel_btn.setEnabled)
        controls.fit_clicked.connect(self.sequence_list.fit_workflow)
        controls.reset_zoom_clicked.connect(self.sequence_list.reset_zoom)
        self.sequence_list.can_undo_changed.connect(controls.undo_btn.setEnabled)
        self.sequence_list.can_redo_changed.connect(controls.redo_btn.setEnabled)

    def render_execution_controls(self, text: str, can_toggle: bool, can_cancel: bool) -> None:
        self.control_panel.render_execution_state(text, can_toggle, can_cancel)
