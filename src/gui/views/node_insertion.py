"""Choose a node kind before opening its dedicated editor."""

from __future__ import annotations

from enum import Enum
from uuid import uuid4

from PySide6.QtCore import Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QDialog, QFormLayout, QLabel, QSpinBox, QWidget

from ...application.workflow_validation import DEFAULT_MAX_PARALLEL_BRANCHES
from ...domain.models import LoopBlock, ParallelBlock, ParallelBranch
from ..app_dialogs import AppDialog, create_dialog_button_box
from ..icons import IconName, themed_icon
from ..widget_style import RoundedMenu
from .workflow_canvas import InsertionTarget, WorkflowCanvasWidget


MAX_LOOP_REPEATS = 999


class InsertKind(Enum):
    ACTION = "基础动作", IconName.ACTIONS
    LOOP = "创建循环", IconName.LOOP
    PARALLEL = "创建并行", IconName.WORKFLOW

    def __init__(self, label: str, icon: IconName) -> None:
        self.label = label
        self.icon = icon


class NodeInsertionMenu(RoundedMenu):
    """One lightweight popup for root, loop and branch insertion points."""

    kind_selected = Signal(object, object)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("nodeInsertionMenu")
        self.setAccessibleName("插入节点类型")
        self._target: InsertionTarget | None = None
        for kind in InsertKind:
            command = QAction(kind.label, self)
            command.setData(kind)
            self.addAction(command)
        self.triggered.connect(self._select)

    def show_at(self, target: InsertionTarget, canvas: WorkflowCanvasWidget) -> None:
        self._target = target
        for command in self.actions():
            kind = command.data()
            command.setIcon(themed_icon(self, kind.icon, size=16))
        self.popup(canvas.insertion_anchor(target, self.sizeHint()))

    def _select(self, command: QAction) -> None:
        target, self._target = self._target, None
        if target is not None:
            self.kind_selected.emit(target, command.data())

    def invalidate(self) -> None:
        self._target = None
        if self.isVisible():
            self.close()


class BlockCountDialog(AppDialog):
    """Only the count for the chosen block is editable."""

    def __init__(self, kind: InsertKind, parent: QWidget | None = None) -> None:
        if kind is InsertKind.LOOP:
            label, unit, maximum = "循环次数", "次", MAX_LOOP_REPEATS
            hint = "创建后，点击循环体内的 + 或拖入节点。每轮按顺序执行循环体中的节点。"
        elif kind is InsertKind.PARALLEL:
            label, unit, maximum = "并行分支数", "个", DEFAULT_MAX_PARALLEL_BRANCHES
            hint = "各分支同时执行，全部完成后汇合。不同分支不能使用同一机械臂。"
        else:
            raise ValueError(f"Not a control-flow block: {kind}")

        super().__init__(parent)
        self.setWindowTitle(kind.label)
        self.setMinimumWidth(360)
        self.count = QSpinBox()
        self.count.setAccessibleName(label)
        self.count.setRange(2, maximum)
        self.count.setSuffix(f" {unit}")
        self.count.selectAll()
        form = QFormLayout()
        form.addRow(f"{label}（2～{maximum}）", self.count)
        self.content_layout.addLayout(form)
        description = QLabel(hint)
        description.setWordWrap(True)
        self.content_layout.addWidget(description)
        self.buttons = create_dialog_button_box(self.content, accept_text=kind.label)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self.content_layout.addWidget(self.buttons)
        self.count.setFocus()

    @classmethod
    def choose(cls, kind: InsertKind, parent: QWidget) -> LoopBlock | ParallelBlock | None:
        dialog = cls(kind, parent)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return None
            count = dialog.count.value()
            if kind is InsertKind.LOOP:
                return LoopBlock(str(uuid4()), [], count)
            branches = [ParallelBranch(str(uuid4()), []) for _ in range(count)]
            return ParallelBlock(str(uuid4()), branches)
        finally:
            dialog.deleteLater()
