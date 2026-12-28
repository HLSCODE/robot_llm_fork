"""Constrained workflow canvas with snapshot-based undo commands."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from functools import partial
from math import hypot
from uuid import uuid4
from weakref import ref
from ....domain.outputs import NodeOutput
from ....domain.parallel_resources import ParallelConflict, ParallelResourceValidator

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSignalBlocker, QSize, Qt, Signal
from PySide6.QtGui import QAction, QColor, QPainterPath, QPen, QUndoCommand, QUndoStack
from PySide6.QtWidgets import (
    QGraphicsPathItem,
    QGraphicsScene,
    QMenu,
    QVBoxLayout,
    QWidget,
)

from ....application import CompiledWorkflow
from ....application.workflow_validation import DEFAULT_MAX_PARALLEL_BRANCHES
from ....domain.models import (
    ActionDefinition,
    LoopBlock,
    ParallelBlock,
    ParallelBranch,
    SequenceEntry,
    SequenceItem,
    SequenceItemStatus,
    SubworkflowBlock,
)
from ....domain.workflow import (
    CanvasPosition,
    WorkflowDocument,
)
from ...app_dialogs import ask_confirmation, ask_text
from ...widget_style import RoundedMenu
from .breadcrumbs import WorkflowBreadcrumb
from .items import InsertionItem, StartEndItem, WorkflowNodeItem
from .layout import stack_rows
from .placements import InsertionTarget, SiblingSelection
from .scopes import Scope, ScopePath, scope_chain, subworkflow_path
from .tokens import (
    CANVAS_MARGIN,
    INSERT_TARGET_ACTIVATION_DISTANCE,
    INSERT_TARGET_SIZE,
    TOOLBAR_SPACING,
    canvas_colors,
)
from .view import ViewportState, WorkflowCanvasView


_UNWRAP_LOOP_LABEL = "解除循环（保留内部节点）"
_UNWRAP_PARALLEL_LABEL = "解除并行（转为串行）"


class _ReplaceEntriesCommand(QUndoCommand):
    def __init__(
        self,
        canvas: WorkflowCanvasWidget,
        before: tuple[SequenceEntry, ...],
        after: tuple[SequenceEntry, ...],
        text: str,
        selected_node_ids: tuple[str, ...] = (),
    ) -> None:
        super().__init__(text)
        # The canvas owns the Qt stack, which owns this command. A strong
        # back-reference can destroy the stack and its commands twice during GC.
        self._canvas = ref(canvas)
        self._before = before
        self._after = after
        self._selected_node_ids = selected_node_ids
        self._previous_ids = canvas.selected_entry_ids()

    def redo(self) -> None:
        if (canvas := self._canvas()) is not None:
            canvas._apply_entries(  # noqa: SLF001
                self._after,
                selected_node_ids=self._selected_node_ids,
                publish=True,
            )

    def undo(self) -> None:
        if (canvas := self._canvas()) is not None:
            canvas._apply_entries(self._before, selected_node_ids=self._previous_ids, publish=True)


class WorkflowCanvasWidget(QWidget):
    sequence_changed = Signal()
    insertion_invalidated = Signal()
    edit_requested = Signal()
    insert_action_requested = Signal(int)
    insert_loop_action_requested = Signal(str, int)
    insert_parallel_action_requested = Signal(str, str, int)
    add_parallel_branch_requested = Signal(str)
    insert_subworkflow_requested = Signal(str, int)
    insert_subworkflow_in_loop_requested = Signal(str, str, int)
    insert_subworkflow_in_parallel_requested = Signal(str, str, str, int)
    wrap_selection_requested = Signal()
    deletion_blocked = Signal(str)
    can_undo_changed = Signal(bool)
    can_redo_changed = Signal(bool)
    start_from_selected_requested = Signal()
    execution_start_available_changed = Signal(bool)
    parallel_available_changed = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._root_entries: tuple[SequenceEntry, ...] = ()
        self._entries: tuple[SequenceEntry, ...] = ()
        self._scopes: tuple[Scope, ...] = ()
        self._scope_views: dict[ScopePath, ViewportState] = {}
        self._node_items: dict[str, WorkflowNodeItem] = {}
        self._collapsed_node_ids: set[str] = set()
        self._edges: list[QGraphicsPathItem] = []
        self._insertion_items: list[InsertionItem] = []
        self._insertion_revision = 0
        self._endpoint_items: tuple[StartEndItem, ...] = ()
        self._drop_target: InsertionTarget | None = None
        self._drag_source: tuple[str, str] | None = None
        self._selection: SiblingSelection | None = None
        self._marquee_base: tuple[str, ...] = ()
        self._marquee_path: tuple[str, ...] | None = None
        self._compiled: CompiledWorkflow | None = None
        self._skipped_node_ids: set[str] = set()
        self._parallel_branch_states: dict[tuple[str, str], str] = {}
        self._check_parallel: Callable[
            [Sequence[SequenceEntry]], tuple[ParallelConflict, ...]
        ] = ParallelResourceValidator().check_entries
        self._conflict_hints: dict[str, str] = {}
        self._editing_enabled = True
        self._undo_stack = QUndoStack(self)

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(TOOLBAR_SPACING)
        self.breadcrumb = WorkflowBreadcrumb(self)
        self.root_scope_button = self.breadcrumb.root_button
        self.breadcrumb.level_requested.connect(self.go_to_scope)
        self.breadcrumb.back_action.triggered.connect(self.leave_scope)
        self._layout.addWidget(self.breadcrumb)

        self.scene = QGraphicsScene(self)
        self.scene.setItemIndexMethod(QGraphicsScene.ItemIndexMethod.BspTreeIndex)
        self.view = WorkflowCanvasView(self)
        self.view.setScene(self.scene)
        self.view.setAccessibleName("任务工作流画布")
        self.view.setMinimumHeight(220)
        self.view.setMinimumWidth(240)
        self._layout.addWidget(self.view, stretch=1)

        self.view.action_dropped.connect(self._on_action_dropped)
        self.view.task_dropped.connect(self._on_task_dropped)
        self.view.external_action_drag_moved.connect(
            self._on_external_action_drag_moved
        )
        self.view.external_task_drag_moved.connect(self._on_external_action_drag_moved)
        self.view.external_drag_finished.connect(self._clear_insertion_target)
        self.view.drag_cancel_requested.connect(self._cancel_active_node_drag)
        self.view.drag_scrolled.connect(self._on_drag_scrolled)
        self.view.move_preview.delay.timeout.connect(self._show_move_preview)
        self.view.delete_requested.connect(self.delete_selected)
        self.view.undo_requested.connect(self.undo)
        self.view.redo_requested.connect(self.redo)
        self.view.select_all_requested.connect(self._select_all_nodes)
        self.view.clear_selection_requested.connect(self.scene.clearSelection)
        self.view.marquee_started.connect(self._start_marquee)
        self.view.marquee_changed.connect(self._select_in_marquee)
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._show_context_menu)
        self.scene.selectionChanged.connect(self._on_selection_changed)
        self._undo_stack.canUndoChanged.connect(self.can_undo_changed)
        self._undo_stack.canRedoChanged.connect(self.can_redo_changed)
        self._apply_palette()
        self._rebuild_scene()

    def fit_workflow(self) -> None:
        self.view.fit_workflow()

    def reset_zoom(self) -> None:
        self.view.reset_zoom()

    def display_scale(self) -> float:
        return self.view.transform().m11()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in {
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
        }:
            self._refresh_theme()

    def set_parallel_checker(
        self, checker: Callable[[Sequence[SequenceEntry]], tuple[ParallelConflict, ...]]
    ) -> None:
        self._check_parallel = checker
        self._conflict_hints = self._conflicts_for(self._root_entries)
        self._rebuild_scene()

    def _conflicts_for(self, entries: Sequence[SequenceEntry]) -> dict[str, str]:
        hints: dict[str, str] = {}
        try:
            conflicts = self._check_parallel(entries)
        except ValueError as error:
            # Keep the document repairable even when a local rack catalog is invalid.
            return {e.uuid: str(error) for e in entries if not isinstance(e, SequenceItem)}
        for conflict in conflicts:
            for use in (conflict.first, conflict.second):
                for uid in use.node_ids:
                    hints.setdefault(uid, conflict.message)
        return hints

    def render_entries(
        self,
        entries: Sequence[SequenceEntry],
        *,
        clear_history: bool = True,
    ) -> None:
        self._root_entries = _clone_entries(entries)
        self._conflict_hints = self._conflicts_for(self._root_entries)
        self._reset_scope()
        self._compiled = None
        self._skipped_node_ids.clear()
        self._parallel_branch_states.clear()
        if clear_history:
            self._undo_stack.clear()
            self._collapsed_node_ids.clear()
        self._rebuild_scene(selected_node_ids=() if clear_history else None)

    def get_entries(self) -> list[SequenceEntry]:
        return list(_clone_entries(self._root_entries))

    def current_scope_entries(self) -> list[SequenceEntry]:
        """Return the entries the user is currently editing on the canvas."""
        return list(_clone_entries(self._entries))

    @property
    def current_scope_name(self) -> str | None:
        # Navigation labels for loops and branches must not become task save names.
        if self._scopes and isinstance(self._scopes[-1].container, SubworkflowBlock):
            return self._scopes[-1].container.name
        return None

    @property
    def _scope_path(self) -> ScopePath:
        return self._scopes[-1].path if self._scopes else ()

    def document(
        self,
        *,
        workflow_id: str,
        name: str,
        revision: int,
    ) -> WorkflowDocument:
        return WorkflowDocument.from_entries(
            workflow_id=workflow_id,
            name=name,
            revision=revision,
            entries=self._root_entries,
            positions=self._document_positions(),
        )

    def _document_positions(self) -> dict[str, CanvasPosition]:
        """Keep saved coordinates independent of this view's collapsed sections."""
        if self._scope_path:
            return {}
        positions: dict[str, CanvasPosition] = {}
        hidden_height = 0.0
        for node in self._node_items.values():
            positions[node.node_id] = CanvasPosition(0.0, node.scenePos().y() + hidden_height)
            hidden_height += node.expanded_height - node.node_height
        return positions

    @property
    def insertion_revision(self) -> int:
        """A modal editor can outlive the canvas markers it was opened from."""
        return self._insertion_revision

    def _invalidate_insertions(self) -> None:
        self.view.cancel_marquee()
        self._insertion_revision += 1
        self.insertion_invalidated.emit()

    def _insertion_center(self, target: InsertionTarget) -> QPointF:
        if target.container_id is None:
            return self._insertion_items[target.index].sceneBoundingRect().center()
        owner = self._container_item(target.container_id)
        if owner is None:
            raise ValueError("Insertion container is not visible")
        return owner.insertion_center(target)

    def insertion_anchor(self, target: InsertionTarget, menu_size: QSize) -> QPoint:
        """Anchor popups beside the marker, including after zooming or scrolling."""
        center = self._insertion_center(target)
        viewport = self.view.viewport()
        point = self.view.mapFromScene(center)
        offset = round(INSERT_TARGET_SIZE / 2 * self.view.transform().m11())
        x = point.x() + offset
        if x + menu_size.width() > viewport.width():
            x = max(0, point.x() - offset - menu_size.width())
        y = max(0, min(point.y() - menu_size.height() // 2, viewport.height() - menu_size.height()))
        return viewport.mapToGlobal(QPoint(x, y))

    def insert_entry(self, entry: SequenceEntry, index: int | None = None) -> None:
        self.insert_at(entry, InsertionTarget(self.entry_count() if index is None else index))

    def insert_after_selection(self, entry: SequenceEntry) -> bool:
        """Insert a library card immediately after the selected sibling."""
        selected = self._selection
        if selected is None:
            return self.insert_at(entry, InsertionTarget(self.entry_count()))
        slot = selected.first
        target = InsertionTarget(selected.rows[-1] + 1, slot.container_id, slot.branch_id)
        return self.insert_at(entry, target)

    def insert_at(self, entry: SequenceEntry, target: InsertionTarget) -> bool:
        """Insert one action or container at a visible marker in the current scope."""
        if not self._editing_enabled:
            return False
        updated = list(_clone_entries(self._entries))
        destination = target.resolve(updated)
        if destination is None:
            return False
        index = _require_insert_index(target.index, len(destination))
        destination.insert(index, _clone_canvas_entry(entry))
        self._push(updated, "插入节点", (entry.uuid,))
        return True

    def enter_subworkflow(self, subworkflow_uuid: str) -> bool:
        path = subworkflow_path(self._entries, subworkflow_uuid)
        return path is not None and self._enter_scope((*self._scope_path, *path))

    def enter_parallel_branch(self, parallel_uuid: str, branch_id: str) -> bool:
        node = self._container_item(parallel_uuid)
        path = node.visible_path(parallel_uuid) if node is not None else None
        if path is None:
            return False
        return self._enter_scope((*self._scope_path, *path, parallel_uuid, branch_id))

    def go_to_scope(self, level: int) -> bool:
        """Jump directly to an ancestor. The main workflow is level zero."""
        if not 0 <= level < len(self._scopes):
            return False
        return self._navigate(self._scopes[:level])

    def leave_scope(self) -> None:
        self.go_to_scope(len(self._scopes) - 1)

    def _bind_scope(self, chain: tuple[Scope, ...]) -> None:
        """Keep the displayed entries and path tied to the same document snapshot."""
        self._scopes = chain
        self._entries = _clone_entries(chain[-1].container.items) if chain else self._root_entries
        self.breadcrumb.set_path(tuple(scope.label for scope in chain))

    def _reset_scope(self) -> None:
        self._scope_views.clear()
        self._bind_scope(())

    def _refresh_scope(self) -> None:
        chain = scope_chain(self._root_entries, self._scope_path)
        if chain is None:
            # Undo can remove the node whose contents are currently displayed.
            self._reset_scope()
        else:
            self._bind_scope(chain)

    def _enter_scope(self, path: ScopePath) -> bool:
        chain = scope_chain(self._root_entries, path)
        return chain is not None and self._navigate(chain)

    def _navigate(self, chain: tuple[Scope, ...]) -> bool:
        previous = self._scope_path
        path = chain[-1].path if chain else ()
        if path == previous or self._drag_source is not None:
            return False
        self._scope_views[previous] = self.view.viewport_state()
        self._bind_scope(chain)
        # On return the first ID beyond the prefix is the child card, not a branch ID.
        returning = len(path) < len(previous)
        focus = (previous[len(path)],) if returning else ()
        self._rebuild_scene(selected_node_ids=focus)
        self._layout.activate()
        anchor = self._node_items[focus[0]].navigation_rect() if focus else None
        self.view.restore_viewport(self._scope_views.get(path), anchor)
        self.view.setFocus(Qt.FocusReason.OtherFocusReason)
        return True

    def insert_action(self, action: ActionDefinition, index: int | None = None) -> None:
        self.insert_entry(SequenceItem.from_definition(action), index)

    def insert_action_into_loop(
        self, loop_uuid: str, child_index: int, action: ActionDefinition,
    ) -> bool:
        return self.insert_at(
            SequenceItem.from_definition(action), InsertionTarget(child_index, loop_uuid),
        )

    def insert_subworkflow_into_loop(
        self, loop_uuid: str, child_index: int, subworkflow: SubworkflowBlock,
    ) -> bool:
        return self.insert_at(subworkflow, InsertionTarget(child_index, loop_uuid))

    def insert_action_into_parallel(
        self, parallel_uuid: str, branch_id: str, child_index: int, action: ActionDefinition,
    ) -> bool:
        return self.insert_entry_into_parallel(
            parallel_uuid, branch_id, child_index, SequenceItem.from_definition(action)
        )

    def insert_entry_into_parallel(
        self, parallel_uuid: str, branch_id: str, child_index: int, entry: SequenceEntry,
    ) -> bool:
        return self.insert_at(entry, InsertionTarget(child_index, parallel_uuid, branch_id))

    def add_parallel_branch(
        self,
        parallel_uuid: str,
        action: ActionDefinition,
    ) -> bool:
        updated = list(_clone_entries(self._entries))
        parallel = _find_parallel(updated, parallel_uuid)
        if parallel is None:
            return False
        if len(parallel.branches) >= DEFAULT_MAX_PARALLEL_BRANCHES:
            raise ValueError(f"并行节点最多支持 {DEFAULT_MAX_PARALLEL_BRANCHES} 个分支")
        parallel.branches.append(
            ParallelBranch(
                branch_id=str(uuid4()),
                items=[SequenceItem.from_definition(action)],
            )
        )
        self._push(updated, "新增并行分支", (parallel_uuid,))
        return True

    def _parallel_selection_error(self, rows: Sequence[int]) -> str | None:
        if not self._editing_enabled:
            return "执行期间无法创建并行"
        if len(rows) < 2:
            return "创建并行至少需要选择两个节点"
        if len(rows) > DEFAULT_MAX_PARALLEL_BRANCHES:
            return f"并行节点最多支持 {DEFAULT_MAX_PARALLEL_BRANCHES} 个分支"
        if rows[-1] - rows[0] + 1 != len(rows):
            return "只能将连续节点创建为并行分支"
        return None

    def wrap_selected_in_parallel(self) -> ParallelBlock:
        rows = self.selected_entry_rows()
        if error := self._parallel_selection_error(rows):
            raise ValueError(error)
        selected = self._selection
        if selected is None:
            raise ValueError("请选择要并行的连续节点")
        updated = list(_clone_entries(self._entries))
        siblings = selected.first.resolve(updated)
        if siblings is None:
            raise ValueError("选择的节点已不存在")
        parallel = ParallelBlock(
            uuid=str(uuid4()),
            branches=[ParallelBranch(str(uuid4()), [siblings[row]]) for row in rows],
        )
        siblings[rows[0] : rows[-1] + 1] = [parallel]
        self._push(updated, "创建并行", (parallel.uuid,))
        cloned = _clone_canvas_entry(parallel)
        if not isinstance(cloned, ParallelBlock):
            raise AssertionError("parallel clone changed entry type")
        return cloned

    def unwrap_selected_parallel(self) -> bool:
        return self._unwrap_selected(ParallelBlock)

    def rename_current_parallel_branch(self) -> bool:
        target = self._current_parallel_child()
        return target is not None and self._rename_parallel_branch(target[0], target[1])

    def _rename_parallel_branch(self, uid: str, branch_id: str) -> bool:
        if not self._editing_enabled:
            return False
        updated = self.current_scope_entries()
        parallel = _find_parallel(updated, uid)
        if parallel is None:
            return False
        branch = next((item for item in parallel.branches if item.branch_id == branch_id), None)
        if branch is None:
            return False
        revision = self.insertion_revision
        name, accepted = ask_text(self, "重命名分支", "分支名称（留空恢复编号）：", text=branch.name)
        if not accepted or revision != self.insertion_revision or name.strip() == branch.name:
            return False
        branch.name = name.strip()
        self._push(updated, "重命名并行分支", self.selected_entry_ids())
        return True

    def move_current_parallel_branch(self, offset: int) -> bool:
        target = self._current_parallel_child()
        return target is not None and self._move_parallel_branch(target[0], target[1], offset)

    def _move_parallel_branch(self, parallel_uuid: str, branch_id: str, offset: int) -> bool:
        if not self._editing_enabled:
            return False
        updated = self.current_scope_entries()
        parallel = _find_parallel(updated, parallel_uuid)
        if parallel is None:
            return False
        source = _branch_index(parallel, branch_id)
        if source is None:
            return False
        destination = source + offset
        if not 0 <= destination < len(parallel.branches):
            return False
        branch = parallel.branches.pop(source)
        parallel.branches.insert(destination, branch)
        self._push(updated, "移动并行分支", self.selected_entry_ids())
        return True

    def move_current_parallel_item(self, branch_offset: int) -> bool:
        target = self._current_parallel_child()
        if target is None:
            return False
        parallel_uuid, branch_id, item_uuid = target
        updated = list(_clone_entries(self._entries))
        parallel = _find_parallel(updated, parallel_uuid)
        if parallel is None:
            return False
        source_index = _branch_index(parallel, branch_id)
        if source_index is None:
            return False
        destination_index = source_index + branch_offset
        if not 0 <= destination_index < len(parallel.branches):
            return False
        source_branch = parallel.branches[source_index]
        if len(source_branch.items) <= 1:
            raise ValueError("并行分支至少需要保留一个节点")
        item_index = next(
            index for index, item in enumerate(source_branch.items) if item.uuid == item_uuid
        )
        moved = source_branch.items.pop(item_index)
        parallel.branches[destination_index].items.append(moved)
        self._push(updated, "移动节点到相邻分支", (item_uuid,))
        return True

    def delete_current_parallel_item(self) -> bool:
        return self._current_parallel_child() is not None and self.delete_selected()

    def remove_current_parallel_branch(self) -> bool:
        target = self._current_parallel_child()
        if target is None:
            return False
        parallel_uuid, branch_id, _item_uuid = target
        return self._remove_parallel_branch(parallel_uuid, branch_id)

    def _remove_parallel_branch(self, parallel_uuid: str, branch_id: str) -> bool:
        if not self._editing_enabled or self._drag_source is not None:
            return False
        updated = self.current_scope_entries()
        selection = SiblingSelection.find(updated, (parallel_uuid,))
        if selection is None:
            return False
        slot = selection.first
        siblings = slot.resolve(updated)
        if siblings is None:
            return False
        parallel = siblings[slot.index]
        if not isinstance(parallel, ParallelBlock) or len(parallel.branches) < 2:
            return False
        index = _branch_index(parallel, branch_id)
        if index is None:
            return False
        parallel.branches.pop(index)
        selected_ids: tuple[str, ...] = (parallel_uuid,)
        if len(parallel.branches) == 1:
            # A one-lane parallel is invalid. Splice only the surviving lane in place.
            remaining = parallel.branches[0].items
            siblings[slot.index : slot.index + 1] = remaining
            selected_ids = (remaining[0].uuid,) if remaining else ()
        self._push(updated, "删除并行分支", selected_ids)
        return True

    def _selected_slot(self) -> InsertionTarget | None:
        selected = self._selection
        return selected.first if selected is not None and len(selected.ids) == 1 else None

    def move_selected(self, offset: int) -> bool:
        selected = self._selection
        if not self._editing_enabled or selected is None or not selected.can_shift(offset):
            return False
        updated = list(_clone_entries(self._entries))
        if not selected.shift(updated, offset):
            return False
        self._push(updated, "移动节点", selected.ids)
        return True

    def _can_delete_selection(self) -> bool:
        selected = self._selection
        if not self._editing_enabled or selected is None:
            return False
        if len(selected.rows) < selected.sibling_count:
            return True
        if selected.first.container_id is not None:
            return selected.first.branch_id is None
        return not self._scopes or not isinstance(
            self._scopes[-1].container, (ParallelBranch, LoopBlock),
        )

    def delete_selected(self) -> bool:
        selected = self._selection
        if selected is None or not self._editing_enabled:
            return False
        if not self._can_delete_selection():
            self.deletion_blocked.emit("无法清空当前分支或循环体，请至少保留一个节点。")
            return False
        updated = list(_clone_entries(self._entries))
        siblings = selected.first.resolve(updated)
        if siblings is None:
            return False
        for row in reversed(selected.rows):
            siblings.pop(row)
        # Never promote a selection to the containing loop or parallel after deletion.
        next_ids: tuple[str, ...] = ()
        if selected.first.container_id is not None and siblings and len(selected.rows) == 1:
            next_ids = (siblings[min(selected.first.index, len(siblings) - 1)].uuid,)
        self._push(updated, "删除节点", next_ids)
        return True

    def wrap_selected_in_loop(self, repeat_count: int) -> int:
        if repeat_count < 2:
            raise ValueError("循环次数必须至少为 2")
        selected = self._selection
        if not self._editing_enabled or selected is None:
            raise ValueError("请选择要循环的连续动作")
        if not selected.contiguous:
            raise ValueError("只能循环连续选中的项目")
        updated = list(_clone_entries(self._entries))
        siblings = selected.first.resolve(updated)
        if siblings is None:
            raise ValueError("选择的节点已不存在")
        span = slice(selected.rows[0], selected.rows[-1] + 1)
        loop = LoopBlock(uuid=str(uuid4()), items=siblings[span], repeat_count=repeat_count)
        siblings[span] = [loop]
        self._push(updated, "创建循环块", (loop.uuid,))
        return loop.total_steps

    def current_sequence_item(self) -> SequenceItem | None:
        entry = self.current_entry()
        return entry if isinstance(entry, SequenceItem) else None

    def current_entry(self) -> SequenceEntry | None:
        """Return the exact nested entry last selected on the canvas."""
        if not self._current_item_uuid:
            return None
        for entry in self._entries:
            found = _find_entry_by_uuid(entry, self._current_item_uuid)
            if found is not None:
                return _clone_canvas_entry(found)
        return None

    def update_current_action(self, definition: ActionDefinition, *, output: NodeOutput | None = None,
                              update_output: bool = False) -> bool:
        if not self._editing_enabled or not self._current_item_uuid:
            return False
        updated = list(_clone_entries(self._entries))
        for entry in updated:
            item = _find_sequence_item(entry, self._current_item_uuid)
            if item is None:
                continue
            item.definition = definition
            if update_output:
                item.output = output
            self._push(updated, "修改动作参数", (item.uuid,))
            return True
        return False

    def entry_count(self) -> int:
        return len(self._entries)

    def current_entry_row(self) -> int:
        return self._selection.first.index if self._selection is not None else -1

    def current_loop_block(self) -> LoopBlock | None:
        entry = self.current_entry()
        if not isinstance(entry, LoopBlock):
            return None
        cloned = _clone_canvas_entry(entry)
        return cloned if isinstance(cloned, LoopBlock) else None

    def update_current_loop_count(self, repeat_count: int) -> bool:
        if repeat_count < 2:
            raise ValueError("循环次数必须至少为 2")
        slot = self._selected_slot()
        if not self._editing_enabled or slot is None:
            return False
        updated = list(_clone_entries(self._entries))
        siblings = slot.resolve(updated)
        if siblings is None or not isinstance(entry := siblings[slot.index], LoopBlock):
            return False
        entry.repeat_count = repeat_count
        entry.current_iteration = 0
        self._push(updated, "修改循环次数", (entry.uuid,))
        return True

    def unwrap_selected_loop(self) -> bool:
        return self._unwrap_selected(LoopBlock)

    def _unwrap_selected(self, kind: type[LoopBlock] | type[ParallelBlock]) -> bool:
        slot = self._selected_slot()
        if slot is None or not self._editing_enabled:
            return False
        updated = list(_clone_entries(self._entries))
        siblings = slot.resolve(updated)
        if siblings is None:
            return False
        entry = siblings[slot.index]
        if not isinstance(entry, kind):
            return False
        if isinstance(entry, ParallelBlock):
            children = [child for branch in entry.branches for child in branch.items]
            text = _UNWRAP_PARALLEL_LABEL
        else:
            children = entry.items
            text = _UNWRAP_LOOP_LABEL
        siblings[slot.index : slot.index + 1] = children
        self._push(updated, text, (children[0].uuid,) if children else ())
        return True

    def selected_entry_ids(self) -> tuple[str, ...]:
        """Exact visible cards, never the graphics item that happens to contain them."""
        return self._selection.ids if self._selection is not None else ()

    def selected_entry_rows(self) -> list[int]:
        """Indices relative to the selected cards' own loop, branch or current scope."""
        return list(self._selection.rows) if self._selection is not None else []

    @property
    def _current_item_uuid(self) -> str:
        ids = self.selected_entry_ids()
        return ids[0] if len(ids) == 1 else ""

    @_current_item_uuid.setter
    def _current_item_uuid(self, uid: str) -> None:
        self._set_selection((uid,) if uid else ())

    def selected_execution_start_node_id(self) -> str | None:
        """Only an exact, single root-node selection can start a new run."""
        slot = self._selected_slot()
        if not self._editing_enabled or self._scope_path or slot is None or slot.container_id is not None:
            return None
        return self._current_item_uuid

    def request_execution_from_selection(self) -> None:
        if self.selected_execution_start_node_id() is not None:
            self.start_from_selected_requested.emit()

    def set_current_entry_row(self, index: int) -> None:
        if not 0 <= index < self.entry_count():
            return
        self._current_item_uuid = self._entries[index].uuid
        self.view.centerOn(self._node_items[self._current_item_uuid])

    def set_selected_entry_rows(self, rows: Sequence[int]) -> None:
        if any(not 0 <= row < self.entry_count() for row in rows):
            raise IndexError("selected workflow row is outside the document")
        self._set_selection(tuple(self._entries[row].uuid for row in rows))

    def undo(self) -> None:
        if self._editing_enabled:
            self._undo_stack.undo()

    def redo(self) -> None:
        if self._editing_enabled:
            self._undo_stack.redo()

    def begin_execution(self, compiled: CompiledWorkflow) -> None:
        self._compiled = compiled
        self._parallel_branch_states.clear()
        self._editing_enabled = False
        self._root_entries = _clone_entries((*compiled.skipped_entries, *compiled.entries))
        self._skipped_node_ids = {entry.uuid for entry in compiled.skipped_entries}
        self._reset_scope()
        self.view.setAcceptDrops(False)
        self.can_undo_changed.emit(False)
        self.can_redo_changed.emit(False)
        self._rebuild_scene()

    @property
    def execution_mapping_active(self) -> bool:
        return self._compiled is not None

    def update_execution_step(
        self,
        runtime_index: int,
        item: SequenceItem,
    ) -> None:
        if self._compiled is None:
            return
        node_id = self._compiled.node_id_for_step(runtime_index)
        if node_id is None:
            return
        updated = list(_clone_entries(self._root_entries))
        for entry in updated:
            rendered_item = _find_sequence_item(entry, item.uuid)
            if rendered_item is not None:
                rendered_item.status = item.status
                node_id = entry.uuid
                break
        self._root_entries = tuple(updated)
        self._refresh_scope()
        # Status refreshes must not steal selection or scroll from inspection.
        self._rebuild_scene()

    def update_loop_progress(
        self,
        loop_uuid: str,
        current_iteration: int,
    ) -> None:
        if self._compiled is None:
            return
        node_id = self._compiled.node_id_for_loop(loop_uuid)
        if node_id is None:
            return
        updated = list(_clone_entries(self._root_entries))
        for entry in updated:
            loop = _find_loop(entry, loop_uuid)
            if loop is not None:
                loop.current_iteration = current_iteration
                break
        self._root_entries = tuple(updated)
        self._refresh_scope()
        self._rebuild_scene()

    def update_parallel_branch_state(
        self,
        parallel_uuid: str,
        branch_id: str,
        state: str,
    ) -> None:
        if self._compiled is None:
            return
        node_id = self._compiled.node_id_for_parallel(parallel_uuid)
        if node_id is None:
            return
        self._parallel_branch_states[(parallel_uuid, branch_id)] = state
        self._rebuild_scene()

    def finish_execution(self) -> None:
        # Cancellation has no STEP_COMPLETED/STEP_FAILED event. Clear only
        # transient running states in our presentation copy, including nested
        # entries; successful and failed results must remain visible.
        pending = list(self._root_entries)
        while pending:
            entry = pending.pop()
            if isinstance(entry, SequenceItem):
                if entry.status is SequenceItemStatus.RUNNING:
                    entry.status = SequenceItemStatus.PENDING
            elif isinstance(entry, ParallelBlock):
                for branch in entry.branches:
                    pending.extend(branch.items)
            elif isinstance(entry, (LoopBlock, SubworkflowBlock)):
                pending.extend(entry.items)
        self._editing_enabled = True
        self._compiled = None
        self._parallel_branch_states.clear()
        self.view.setAcceptDrops(True)
        self._refresh_scope()
        self._rebuild_scene()
        self.can_undo_changed.emit(self._undo_stack.canUndo())
        self.can_redo_changed.emit(self._undo_stack.canRedo())

    def _push(
        self,
        entries: Sequence[SequenceEntry],
        text: str,
        selected_node_ids: tuple[str, ...] = (),
    ) -> None:
        if not self._editing_enabled:
            return
        command = _ReplaceEntriesCommand(
            self,
            _clone_entries(self._root_entries),
            _replace_scope(
                self._root_entries,
                self._scope_path,
                entries,
            ),
            text,
            selected_node_ids,
        )
        self._undo_stack.push(command)

    def _apply_entries(
        self,
        entries: Sequence[SequenceEntry],
        *,
        selected_node_ids: tuple[str, ...] = (),
        publish: bool,
    ) -> None:
        self._root_entries = _clone_entries(entries)
        self._conflict_hints = self._conflicts_for(self._root_entries)
        self._refresh_scope()
        self._compiled = None
        self._skipped_node_ids.clear()
        self._rebuild_scene(selected_node_ids=selected_node_ids)
        if publish:
            self.sequence_changed.emit()

    def _container_item(self, node_id: str) -> WorkflowNodeItem | None:
        """All inline containers in a row share one graphics item."""
        return next(
            (node for node in self._node_items.values() if node.foldable_entry(node_id) is not None),
            None,
        )

    def toggle_container(self, node_id: str) -> bool:
        """Fold in place: the item receiving a mouse release must stay alive."""
        node = self._container_item(node_id)
        if self._drag_source or node is None:
            return False
        entry = node.foldable_entry(node_id)
        if entry is None:
            return False
        anchor = self.view.mapFromScene(node.mapToScene(node.fold_toggle_rect(node_id).center()))
        self._invalidate_insertions()
        self._clear_insertion_target()
        collapse = node_id not in self._collapsed_node_ids
        if collapse:
            self._collapsed_node_ids.add(node_id)
            if any(node_id in (node.visible_path(uid) or ()) for uid in self.selected_entry_ids()):
                self._set_selection(())
        else:
            self._collapsed_node_ids.discard(node_id)
        node.set_collapsed(collapse, node_id)
        self._layout_scene()
        # Keep the header under the pointer when the new scroll range allows it.
        self.view.keep_anchor(node.mapToScene(node.fold_toggle_rect(node_id).center()), anchor)
        return True

    def _make_node(self, entry: SequenceEntry, hints: dict[str, str]) -> WorkflowNodeItem:
        return WorkflowNodeItem(
            entry.uuid,
            entry,
            editing_enabled=self._editing_enabled,
            collapsed=entry.uuid in self._collapsed_node_ids,
            collapsed_children=self._collapsed_node_ids,
            execution_skipped=entry.uuid in self._skipped_node_ids,
            conflict_hints=hints if self._editing_enabled else None,
            parallel_branch_states=self._parallel_branch_states,
        )

    def _rebuild_scene(
        self,
        *,
        selected_node_ids: tuple[str, ...] | None = None,
    ) -> None:
        self._invalidate_insertions()
        if selected_node_ids is None:
            selected_node_ids = self.selected_entry_ids()
        self._clear_insertion_target()
        self.view.stop_drag_scroll()
        self._drag_source = None
        self.scene.blockSignals(True)
        self._endpoint_items = ()
        self.scene.clear()
        self._node_items.clear()
        self._insertion_items.clear()
        self._edges.clear()
        start = StartEndItem("开始", QColor("#16a34a"))
        end = StartEndItem("结束", QColor("#64748b"))
        self.scene.addItem(start)
        self.scene.addItem(end)
        self._endpoint_items = (start, end)
        for entry in self._entries:
            node = self._make_node(_clone_canvas_entry(entry), self._conflict_hints)
            node.fold_requested.connect(self.toggle_container)
            node.focused.connect(self._on_node_focused)
            node.edit_requested.connect(self._on_node_edit_requested)
            node.subworkflow_open_requested.connect(self.enter_subworkflow)
            node.parallel_open_requested.connect(self.enter_parallel_branch)
            node.drag_position_changed.connect(self._on_node_drag_position)
            node.drag_ended.connect(self._on_node_drag_ended)
            node.loop_insert_requested.connect(self.insert_loop_action_requested.emit)
            node.parallel_insert_requested.connect(self.insert_parallel_action_requested.emit)
            self.scene.addItem(node)
            self._node_items[entry.uuid] = node

        for index in range(len(self._entries) + 1):
            edge = QGraphicsPathItem()
            edge.setPen(QPen(canvas_colors().edge, 2.0))
            edge.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            edge.setZValue(-10.0)
            self.scene.addItem(edge)
            self._edges.append(edge)
            if self._editing_enabled:
                insertion = InsertionItem(index)
                insertion.insert_requested.connect(self.insert_action_requested.emit)
                self.scene.addItem(insertion)
                self._insertion_items.append(insertion)
        self._layout_scene()
        self.scene.blockSignals(False)
        self._set_selection(selected_node_ids)

    def _layout_scene(self) -> None:
        start, end = self._endpoint_items
        items = (start, *self._node_items.values(), end)
        rows = stack_rows([item.boundingRect() for item in items])
        for item, row in zip(items, rows, strict=True):
            item.setPos(row.topLeft())
        for index, row in enumerate(rows[1:]):
            center_x = row.center().x()
            previous_bottom = rows[index].bottom()
            midpoint = (previous_bottom + row.top()) / 2
            path = QPainterPath(QPointF(center_x, previous_bottom))
            path.lineTo(center_x, row.top())
            self._edges[index].setPath(path)
            if self._editing_enabled:
                self._insertion_items[index].setPos(
                    center_x - INSERT_TARGET_SIZE / 2, midpoint - INSERT_TARGET_SIZE / 2,
                )
        bounds = self.scene.itemsBoundingRect().adjusted(
            -CANVAS_MARGIN,
            -CANVAS_MARGIN,
            CANVAS_MARGIN,
            CANVAS_MARGIN,
        )
        self.scene.setSceneRect(bounds)
        self.view.setSceneRect(bounds)

    def _apply_palette(self) -> None:
        self.scene.setBackgroundBrush(canvas_colors(self.palette()).canvas)

    def _refresh_theme(self) -> None:
        """Refresh cached nodes and edges immediately when the app palette changes."""
        self._apply_palette()
        colors = canvas_colors(self.palette())
        for node in self._node_items.values():
            node.refresh_theme()
        for item in (*self._insertion_items, *self._endpoint_items):
            item.update()
        for edge in self._edges:
            edge.setPen(QPen(colors.edge, 2.0))
        self.scene.update()
        self.view.viewport().update()

    def _on_drag_scrolled(self, position: QPointF) -> None:
        if self._drag_source is None:
            self._on_external_action_drag_moved(position.x(), position.y())
        else:
            # A long empty lane can map to the same slot for many scroll ticks.
            # Wait until the view settles before projecting a new layout.
            preview = self.view.move_preview
            if preview.has_layout:
                self._clear_insertion_target()
            elif preview.delay.isActive():
                preview.delay.start()
            self._node_items[self._drag_source[0]].update_drag_position(position)

    def _on_node_drag_position(
        self,
        node_id: str,
        scene_x: float,
        scene_y: float,
    ) -> None:
        node = self._node_items.get(node_id)
        if node is None or not self._editing_enabled:
            self._clear_insertion_target()
            return
        item_id = node.dragged_item_uuid
        self._drag_source = (node_id, item_id)
        pointer = QPointF(scene_x, scene_y)
        if node.drag_preview is not None:
            visible = self.view.mapToScene(self.view.viewport().rect()).boundingRect()
            node.drag_preview.follow(pointer, visible)
        if not self.view.track_drag(pointer):
            self._clear_insertion_target()
            return
        target = self._drop_target_at(scene_x, scene_y)
        selected = self._drag_selection(item_id)
        if target is None or selected is None:
            self._leave_move_target()
            return
        if target.container_id is not None:
            owner = self._container_item(target.container_id)
            path = owner.visible_path(target.container_id) if owner is not None else None
            if path is None or any(uid == target.container_id or uid in path for uid in selected.ids):
                self._leave_move_target()
                return
        final_index = selected.drop_index(target)
        if final_index is None:
            self._leave_move_target()
            return
        label = ""
        if target.container_id is None:
            if selected.first.container_id is None:
                label = f"移动到第 {final_index + 1} 位"
            else:
                parent = "并行" if selected.first.branch_id is not None else "循环"
                label = f"移出{parent}至第 {final_index + 1} 位"
        if self._drop_target != target:
            self._set_drop_target(target, label)
            self.view.move_preview.retarget()

    def _leave_move_target(self) -> None:
        if self._drop_target is None:
            return
        # Crossing a narrow gutter should not reset all the lanes for one frame.
        # Invalidate the drop immediately, even while retaining that frame.
        if self.view.move_preview.has_layout:
            self._stop_drop_marker(self._drop_target)
            self._drop_target = None
            self.view.move_preview.retarget()
        else:
            self._clear_insertion_target()

    def _show_move_preview(self) -> None:
        if self._drag_source is None or self._drop_target is None:
            self.view.move_preview.clear()
            return
        proposal = self._proposed_move(self._drag_source[1], self._drop_target)
        if proposal is None:
            self._clear_insertion_target()
            return
        entries, selection = proposal
        # Reordering siblings does not change resource ownership. Only check
        # a new branch assignment once, not on every animation frame.
        hints = self._conflict_hints
        if not self._drop_target.same_sequence(selection.first):
            root = (
                _replace_scope(self._root_entries, self._scope_path, entries)
                if self._scopes else entries
            )
            hints = self._conflicts_for(root)
        # Only changed rows need a separate renderer. Never remove or move
        # the actual mouse grabber while it is delivering drag events.
        container = self._drop_target.container_id
        receiver = self._container_item(container) if container is not None else None
        changed = {self._drag_source[0], *selection.ids}
        if receiver is not None:
            changed.add(receiver.node_id)
        rows = [
            self._make_node(entry, hints) if entry.uuid in changed else self._node_items[entry.uuid]
            for entry in entries
        ]
        start, end = self._endpoint_items
        self.view.move_preview.show_move(
            self._node_items, rows, (start, end), selection.ids,
            self._insertion_center(self._drop_target),
            self.view,
        )
        # The foreground has taken over. Do not keep a hidden marker animating
        # indefinitely (it would invalidate the entire loop/parallel row).
        self._stop_drop_marker(self._drop_target)

    def _on_node_drag_ended(self, node_id: str, committed: bool) -> None:
        self.view.stop_drag_scroll()
        source, target = self._drag_source, self._drop_target
        destination = self.view.move_preview.destinations.get(source[1]) if source else None
        anchor = self.view.mapFromScene(destination.header.center()) if destination else None
        self._drag_source = None
        self._clear_insertion_target()
        if not committed or source is None or source[0] != node_id or target is None:
            return
        if self._move_entry(source[1], target) and anchor is not None:
            # The preview may have revealed a short lane above the viewport.
            # Only a committed edit may move the actual scrollbars.
            for node in self._node_items.values():
                if card := node.card_layouts.get(source[1]):
                    self.view.keep_anchor(node.mapToScene(card.header.center()), anchor)
                    break

    def _drag_selection(self, item_id: str) -> SiblingSelection | None:
        if self._selection is not None and item_id in self._selection.ids:
            return self._selection
        return SiblingSelection.find(self._entries, (item_id,))

    def _proposed_move(
        self, item_id: str, target: InsertionTarget,
    ) -> tuple[list[SequenceEntry], SiblingSelection] | None:
        if not self._editing_enabled:
            return None
        selected = self._drag_selection(item_id)
        updated = self.current_scope_entries()
        if selected is None or not selected.move_to(updated, target):
            return None
        return updated, selected

    def _move_entry(self, item_id: str, target: InsertionTarget, *, text: str = "拖动节点") -> bool:
        proposal = self._proposed_move(item_id, target)
        if proposal is None:
            return False
        updated, selection = proposal
        self._push(updated, text, selection.ids)
        return True

    def _cancel_active_node_drag(self) -> None:
        self.view.stop_drag_scroll()
        source, self._drag_source = self._drag_source, None
        if source is not None and (node := self._node_items.get(source[0])) is not None:
            node.cancel_drag()
        self._clear_insertion_target()

    def _on_external_action_drag_moved(self, scene_x: float, scene_y: float) -> None:
        target = self._drop_target_at(scene_x, scene_y)
        if target is None:
            self._clear_insertion_target()
            return
        self._set_drop_target(target, f"插入到第 {target.index + 1} 位")

    def _drop_target_at(self, scene_x: float, scene_y: float) -> InsertionTarget | None:
        """Prioritize a branch or loop's own controls over a nearby root marker."""
        point = QPointF(scene_x, scene_y)
        for entry in self._entries:
            if not isinstance(entry, (ParallelBlock, LoopBlock)):
                continue
            node = self._node_items[entry.uuid]
            local = node.mapFromScene(point)
            if not node.boundingRect().contains(local):
                continue
            if target := node.drop_target_at(local):
                return target
        insertion = self._nearest_insertion_item(
            scene_x, scene_y, max_distance=INSERT_TARGET_ACTIVATION_DISTANCE,
        )
        return InsertionTarget(insertion.index) if insertion is not None else None

    def _nearest_insertion_item(
        self,
        scene_x: float,
        scene_y: float,
        *,
        max_distance: float | None = None,
    ) -> InsertionItem | None:
        if not self._insertion_items:
            return None

        def distance_to(item: InsertionItem) -> float:
            center = item.scenePos() + QPointF(
                INSERT_TARGET_SIZE / 2.0,
                INSERT_TARGET_SIZE / 2.0,
            )
            return hypot(scene_x - center.x(), scene_y - center.y())

        insertion = min(
            self._insertion_items,
            key=distance_to,
        )
        distance = distance_to(insertion)
        if max_distance is not None and distance > max_distance:
            return None
        return insertion

    def _set_drop_target(self, target: InsertionTarget, label: str) -> None:
        if self._drop_target == target:
            return
        if self._drop_target is not None:
            self._stop_drop_marker(self._drop_target)
        self._drop_target = target
        if target.container_id is None:
            self._insertion_items[target.index].set_drop_target_active(True, label)
        elif node := self._container_item(target.container_id):
            node.set_drop_target(target)

    def _clear_insertion_target(self) -> None:
        self.view.move_preview.clear()
        target, self._drop_target = self._drop_target, None
        if target is not None:
            self._stop_drop_marker(target)

    def _stop_drop_marker(self, target: InsertionTarget) -> None:
        if target.container_id is None:
            self._insertion_items[target.index].set_drop_target_active(False)
        elif node := self._container_item(target.container_id):
            node.set_drop_target(None)

    def _external_target_at(self, scene_x: float, scene_y: float) -> InsertionTarget | None:
        if not self._editing_enabled:
            return None
        target = self._drop_target_at(scene_x, scene_y)
        if target is not None:
            return target
        # Space between lanes is not a root insertion slot.
        for entry in self._entries:
            node = self._node_items[entry.uuid]
            if node.contains_parallel_at(node.mapFromScene(QPointF(scene_x, scene_y))):
                return None
        return InsertionTarget(self._insertion_index(scene_y))

    def _on_action_dropped(
        self, action: ActionDefinition, scene_x: float, scene_y: float,
    ) -> None:
        target = self._external_target_at(scene_x, scene_y)
        if target is not None:
            self.insert_at(SequenceItem.from_definition(action), target)

    def _on_task_dropped(self, task_name: str, scene_x: float, scene_y: float) -> None:
        target = self._external_target_at(scene_x, scene_y)
        if target is None:
            return
        if target.container_id is None:
            self.insert_subworkflow_requested.emit(task_name, target.index)
        elif target.branch_id is None:
            self.insert_subworkflow_in_loop_requested.emit(
                task_name, target.container_id, target.index,
            )
        else:
            self.insert_subworkflow_in_parallel_requested.emit(
                task_name, target.container_id, target.branch_id, target.index,
            )

    def _insertion_index(self, scene_y: float) -> int:
        for index, entry in enumerate(self._entries):
            node = self._node_items[entry.uuid]
            if scene_y < node.scenePos().y() + node.node_height / 2.0:
                return index
        return self.entry_count()

    def _start_marquee(self, additive: bool) -> None:
        self._marquee_base = self.selected_entry_ids() if additive else ()
        self._marquee_path = None
        if self._marquee_base:
            self._marquee_path = next(
                path for node in self._node_items.values()
                if (path := node.visible_path(self._marquee_base[0])) is not None
            )
        else:
            self._set_selection(())

    def _select_in_marquee(self, origin: QPointF, rect: QRectF) -> None:
        # Lock to the first touched sequence. If mouse events were coalesced,
        # the closest intersecting header decides, not the paint order.
        hits: list[tuple[float, tuple[str, ...], str]] = []
        for node in self._node_items.values():
            if not node.sceneBoundingRect().intersects(rect):
                continue
            start = node.mapFromScene(origin)
            for card in node.cards_intersecting(node.mapRectFromScene(rect)):
                header = card.header
                dx = max(0.0, header.left() - start.x(), start.x() - header.right())
                dy = max(0.0, header.top() - start.y(), start.y() - header.bottom())
                hits.append((dx * dx + dy * dy, card.path, card.entry.uuid))
        if self._marquee_path is None and hits:
            self._marquee_path = min(hits)[1]
        ids = set(self._marquee_base)
        ids.update(uid for _, path, uid in hits if path == self._marquee_path)
        if ids != set(self.selected_entry_ids()):
            self._set_selection(tuple(ids))

    def _on_node_focused(
        self,
        node_id: str,
        item_uuid: str,
        additive: bool,
    ) -> None:
        item = self._node_items.get(node_id)
        if item is None:
            return
        if item.visible_path(item_uuid) is None:
            return
        if not additive:
            self._current_item_uuid = item_uuid
            return
        selected = set(self.selected_entry_ids())
        selected.symmetric_difference_update((item_uuid,))
        self._set_selection(tuple(selected), keep_if_mixed=True)

    def _on_node_edit_requested(self, node_id: str, item_uuid: str) -> None:
        self._on_node_focused(node_id, item_uuid, False)
        entry = self.current_entry()
        if isinstance(entry, SubworkflowBlock):
            self.enter_subworkflow(entry.uuid)
            return
        if isinstance(entry, (LoopBlock, ParallelBlock)) and item_uuid != node_id:
            path = self._node_items[node_id].visible_path(item_uuid)
            if path:
                self._enter_scope((*self._scope_path, *path))
            return
        self.edit_requested.emit()

    def _select_all_nodes(self) -> None:
        if not self._editing_enabled or self._drag_source is not None:
            return
        if self._selection is not None:
            siblings = self._selection.first.resolve(list(self._entries))
            if siblings is not None:
                self._set_selection(tuple(entry.uuid for entry in siblings))
                return
        self.set_selected_entry_rows(range(len(self._entries)))

    def _show_context_menu(self, view_position: QPoint) -> None:
        menu = self._context_menu_at(view_position)
        if menu is not None:
            menu.exec(self.view.viewport().mapToGlobal(view_position))

    def _context_menu_at(self, view_position: QPoint) -> QMenu | None:
        pointed_item = self.view.itemAt(view_position)
        if not isinstance(pointed_item, WorkflowNodeItem) or self._drag_source is not None:
            return None
        local_position = pointed_item.mapFromScene(self.view.mapToScene(view_position))
        if label := pointed_item.branch_label_at(local_position):
            if not self._editing_enabled:
                return None
            layout, index = label
            menu = RoundedMenu(self.view)
            self._add_branch_context_actions(menu, layout.entry, index)
            return menu
        item_uuid = pointed_item.context_item_uuid_at(local_position)
        if item_uuid is None:
            return None
        if not self._editing_enabled and pointed_item.foldable_entry(item_uuid) is None:
            return None
        if item_uuid not in self.selected_entry_ids():
            self._on_node_focused(pointed_item.node_id, item_uuid, False)
        return self._create_context_menu()

    def _create_context_menu(self) -> QMenu | None:
        selected_rows = self.selected_entry_rows()
        if not selected_rows:
            return None
        entry = self.current_entry() if len(selected_rows) == 1 else None
        foldable = self._container_item(entry.uuid) if isinstance(entry, (LoopBlock, ParallelBlock)) else None
        if not self._editing_enabled and foldable is None:
            return None
        menu = RoundedMenu(self.view)
        if self._editing_enabled:
            start_action = QAction("从此节点执行", menu)
            menu.addAction(start_action)
            start_action.setEnabled(self.selected_execution_start_node_id() is not None)
            start_action.setToolTip("仅支持单个顶层节点；内部节点请先选择外层循环、子流程或并行块")
            start_action.triggered.connect(self.request_execution_from_selection)
        if foldable is not None and entry is not None:
            self._add_menu_action(
                menu, foldable.fold_label_for(entry.uuid), partial(self.toggle_container, entry.uuid),
            )
        if not self._editing_enabled:
            return menu
        menu.addSeparator()
        if isinstance(entry, SequenceItem):
            self._add_menu_action(menu, "编辑参数", self.edit_requested.emit)
        for label, offset in (("上移", -1), ("下移", 1)):
            self._add_menu_action(
                menu, label, partial(self.move_selected, offset),
                enabled=self._selection is not None and self._selection.can_shift(offset),
            )
        if len(selected_rows) == 1:
            if isinstance(entry, LoopBlock):
                self._add_menu_action(menu, "修改循环次数", self.edit_requested.emit)
            if isinstance(entry, SubworkflowBlock):
                self._add_menu_action(
                    menu,
                    "进入子流程",
                    partial(self.enter_subworkflow, entry.uuid),
                )
            if isinstance(entry, ParallelBlock):
                self._add_parallel_context_actions(menu, entry)
            if child := self._current_parallel_child():
                owner = _find_parallel(self._entries, child[0])
                if owner is not None and (index := _branch_index(owner, child[1])) is not None:
                    self._add_branch_context_actions(menu, owner, index, include_node_moves=True)
        contiguous = selected_rows[-1] - selected_rows[0] + 1 == len(selected_rows)
        if contiguous and not isinstance(entry, LoopBlock):
            self._add_menu_action(
                menu,
                "创建循环",
                self.wrap_selection_requested.emit,
            )
        if self._parallel_selection_error(selected_rows) is None:
            self._add_menu_action(menu, "创建并行", self.wrap_selected_in_parallel)
        menu.addSeparator()
        if isinstance(entry, LoopBlock):
            self._add_menu_action(menu, _UNWRAP_LOOP_LABEL, self.unwrap_selected_loop)
        if isinstance(entry, ParallelBlock):
            self._add_menu_action(menu, _UNWRAP_PARALLEL_LABEL, self.unwrap_selected_parallel)
        self._add_menu_action(
            menu, "删除所选", self.delete_selected, enabled=self._can_delete_selection(),
        )
        return menu

    def _add_parallel_context_actions(self, menu: QMenu, parallel: ParallelBlock) -> None:
        self._add_menu_action(
            menu,
            "新增并行分支",
            partial(self.add_parallel_branch_requested.emit, parallel.uuid),
            enabled=len(parallel.branches) < DEFAULT_MAX_PARALLEL_BRANCHES,
        )
        if len(parallel.branches) < 2:
            return
        submenu = RoundedMenu(menu)
        submenu.setTitle("删除分支")
        menu.addMenu(submenu)
        for index, branch in enumerate(parallel.branches):
            count = f"{len(branch.items)} 个节点" if branch.items else "空"
            label = f"{_branch_label(branch, index)} · {count}"
            self._add_branch_removal(submenu, label, parallel, index)

    def _add_branch_context_actions(
        self, menu: QMenu, parallel: ParallelBlock, index: int, *, include_node_moves: bool = False,
    ) -> None:
        branch = parallel.branches[index]
        ids = parallel.uuid, branch.branch_id
        self._add_menu_action(menu, "进入并行分支", partial(self.enter_parallel_branch, *ids))
        self._add_menu_action(menu, "重命名分支", partial(self._rename_parallel_branch, *ids))
        for offset, side in ((-1, "左"), (1, "右")):
            if not 0 <= index + offset < len(parallel.branches):
                continue
            self._add_menu_action(
                menu, f"分支{side}移", partial(self._move_parallel_branch, *ids, offset),
            )
            if include_node_moves and len(branch.items) > 1:
                self._add_menu_action(
                    menu, f"节点移至{side}侧分支", partial(self.move_current_parallel_item, offset),
                )
        if len(parallel.branches) >= 2:
            menu.addSeparator()
            self._add_branch_removal(menu, "删除当前分支", parallel, index)

    def _add_branch_removal(
        self, menu: QMenu, label: str, parallel: ParallelBlock, index: int,
    ) -> None:
        parallel_id = parallel.uuid
        branch_id = parallel.branches[index].branch_id
        revision = self.insertion_revision
        message = _branch_removal_message(parallel, index)

        def remove() -> None:
            if revision != self.insertion_revision or not self._editing_enabled:
                return
            if message and not ask_confirmation(self, "删除并行分支", message):
                return
            # The menu and confirmation both run nested event loops.
            if revision == self.insertion_revision:
                self._remove_parallel_branch(parallel_id, branch_id)

        self._add_menu_action(menu, label.replace("&", "&&"), remove)

    @staticmethod
    def _add_menu_action(
        menu: QMenu,
        text: str,
        callback: Callable[[], object],
        *,
        enabled: bool = True,
    ) -> None:
        action = QAction(text, menu)
        action.setEnabled(enabled)
        action.triggered.connect(callback)
        menu.addAction(action)

    def _on_selection_changed(self) -> None:
        # Native clearSelection() and programmatic Qt selections concern whole rows.
        self._set_selection(tuple(
            item.node_id for item in self.scene.selectedItems()
            if isinstance(item, WorkflowNodeItem)
        ))

    def _set_selection(self, ids: Sequence[str], *, keep_if_mixed: bool = False) -> None:
        selected = SiblingSelection.find(self._entries, ids)
        if ids and selected is None and keep_if_mixed:
            return
        owner = None
        if selected is not None and selected.first.container_id is not None:
            owner = self._container_item(selected.first.container_id)
            # A fold between an edit and its redo may have hidden the target.
            if owner is None or any(owner.visible_path(uid) is None for uid in selected.ids):
                selected = None
                owner = None
        self._selection = selected
        chosen = frozenset(self.selected_entry_ids())
        with QSignalBlocker(self.scene):
            for node in self._node_items.values():
                active = node is owner or node.node_id in chosen
                node.set_card_selection(
                    chosen if node is owner else frozenset(),
                    len(chosen) if active else 0,
                )
                node.setSelected(active)
        self.execution_start_available_changed.emit(
            self.selected_execution_start_node_id() is not None
        )
        self.parallel_available_changed.emit(
            self._parallel_selection_error(self.selected_entry_rows()) is None
        )

    def _current_parallel_child(self) -> tuple[str, str, str] | None:
        slot = self._selected_slot()
        if slot is None or slot.container_id is None or slot.branch_id is None:
            return None
        return slot.container_id, slot.branch_id, self._current_item_uuid


def _clone_entries(
    entries: Sequence[SequenceEntry],
) -> tuple[SequenceEntry, ...]:
    return tuple(_clone_canvas_entry(entry) for entry in entries)


def _clone_canvas_entry(entry: SequenceEntry) -> SequenceEntry:
    """Clone editor state while preserving transient execution presentation."""
    if isinstance(entry, LoopBlock):
        return LoopBlock(
            uuid=entry.uuid,
            items=[_clone_canvas_entry(child) for child in entry.items],
            repeat_count=entry.repeat_count,
            current_iteration=entry.current_iteration,
        )
    if isinstance(entry, ParallelBlock):
        return ParallelBlock(
            uuid=entry.uuid,
            branches=[
                ParallelBranch(
                    branch_id=branch.branch_id,
                    items=[_clone_canvas_entry(child) for child in branch.items],
                    name=branch.name,
                )
                for branch in entry.branches
            ],
            join_policy=entry.join_policy,
            failure_policy=entry.failure_policy,
        )
    if isinstance(entry, SubworkflowBlock):
        return SubworkflowBlock(
            uuid=entry.uuid,
            name=entry.name,
            items=[_clone_canvas_entry(child) for child in entry.items],
            source_workflow_id=entry.source_workflow_id,
            source_revision=entry.source_revision,
        )
    if isinstance(entry, SequenceItem):
        return SequenceItem.from_dict(entry.to_dict())
    raise TypeError(f"unsupported sequence entry: {type(entry).__name__}")


def _find_sequence_item(
    entry: SequenceEntry,
    item_uuid: str,
) -> SequenceItem | None:
    if isinstance(entry, SequenceItem):
        return entry if entry.uuid == item_uuid else None
    if isinstance(entry, (LoopBlock, SubworkflowBlock)):
        children = entry.items
    else:
        children = [child for branch in entry.branches for child in branch.items]
    return next(
        (
            found
            for child in children
            if (found := _find_sequence_item(child, item_uuid)) is not None
        ),
        None,
    )


def _find_entry_by_uuid(
    entry: SequenceEntry,
    item_uuid: str,
) -> SequenceEntry | None:
    if entry.uuid == item_uuid:
        return entry
    if isinstance(entry, (LoopBlock, SubworkflowBlock)):
        children = entry.items
    elif isinstance(entry, ParallelBlock):
        children = [child for branch in entry.branches for child in branch.items]
    else:
        return None
    return next(
        (
            found
            for child in children
            if (found := _find_entry_by_uuid(child, item_uuid)) is not None
        ),
        None,
    )


def _find_loop(entry: SequenceEntry, loop_uuid: str) -> LoopBlock | None:
    if isinstance(entry, LoopBlock) and entry.uuid == loop_uuid:
        return entry
    if isinstance(entry, SequenceItem):
        return None
    if isinstance(entry, (LoopBlock, SubworkflowBlock)):
        children = entry.items
    else:
        children = [child for branch in entry.branches for child in branch.items]
    return next(
        (found for child in children if (found := _find_loop(child, loop_uuid)) is not None),
        None,
    )


def _branch_index(parallel: ParallelBlock, branch_id: str) -> int | None:
    return next(
        (i for i, branch in enumerate(parallel.branches) if branch.branch_id == branch_id),
        None,
    )


def _branch_label(branch: ParallelBranch, index: int) -> str:
    return f"分支 {index + 1}" + (f"「{branch.name}」" if branch.name else "")


def _branch_removal_message(parallel: ParallelBlock, index: int) -> str:
    branch = parallel.branches[index]
    if not branch.items and len(parallel.branches) > 2:
        return ""
    target = _branch_label(branch, index)
    if branch.items:
        message = f"确定删除{target}吗？\n其中的 {len(branch.items)} 个节点及其内容将一并删除。"
    else:
        message = f"确定删除空{target}吗？"
    if len(parallel.branches) == 2:
        other = parallel.branches[1 - index]
        if other.items:
            message += f"\n{_branch_label(other, 1 - index)}的节点将按原顺序替代并行块。"
        else:
            message += "\n另一条分支为空，整个并行块也将移除。"
    return message


def _find_parallel(
    entries: Sequence[SequenceEntry],
    parallel_uuid: str,
) -> ParallelBlock | None:
    for entry in entries:
        if isinstance(entry, ParallelBlock):
            if entry.uuid == parallel_uuid:
                return entry
            found = _find_parallel(
                [child for branch in entry.branches for child in branch.items],
                parallel_uuid,
            )
            if found is not None:
                return found
        elif isinstance(entry, LoopBlock):
            found = _find_parallel(entry.items, parallel_uuid)
            if found is not None:
                return found
        elif isinstance(entry, SubworkflowBlock):
            found = _find_parallel(entry.items, parallel_uuid)
            if found is not None:
                return found
    return None


def _replace_scope(
    root: Sequence[SequenceEntry], path: ScopePath, replacement: Sequence[SequenceEntry],
) -> tuple[SequenceEntry, ...]:
    if not path:
        return _clone_entries(replacement)
    updated = _clone_entries(root)
    chain = scope_chain(updated, path)
    if not chain:
        raise ValueError("当前编辑位置已不存在")
    chain[-1].container.items[:] = _clone_entries(replacement)
    return updated


def _require_insert_index(index: int, length: int) -> int:
    if isinstance(index, bool) or not isinstance(index, int):
        raise TypeError("index must be an integer")
    if not 0 <= index <= length:
        raise IndexError(f"index {index} is outside insertion range 0..{length}")
    return index
