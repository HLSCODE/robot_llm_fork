from __future__ import annotations

import unittest

from PySide6.QtCore import QPointF, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QListWidget, QSpinBox, QTabWidget, QWidget

from src.domain.models import ActionDefinition, ActionType, LoopBlock, ParallelBlock, ParallelBranch
from src.gui.views.action_picker import ActionPickerDialog
from src.gui.views.node_insertion import BlockCountDialog, InsertKind
from src.gui.views.workflow import WorkflowEditorView
from src.gui.views.workflow_canvas import InsertionTarget


class ActionPickerDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def test_actions_are_grouped_by_type_instead_of_flattened(self) -> None:
        move = _action("move", "移动", ActionType.MOVE)
        wait = _action("wait", "等待", ActionType.WAIT)
        second_wait = _action("wait-2", "继续等待", ActionType.WAIT)
        dialog = ActionPickerDialog(
            {
                ActionType.MOVE: [move],
                ActionType.WAIT: [wait, second_wait],
                ActionType.INSPECT: [],
            },
            title="插入动作",
        )

        self.assertEqual(2, dialog.category_list.count())
        self.assertEqual("机械臂移动  (1)", dialog.category_list.item(0).text())
        self.assertEqual(1, dialog.action_list.count())
        self.assertIs(move, dialog.selected_action)

        dialog.category_list.setCurrentRow(1)
        self.assertEqual("等待  (2)", dialog.category_list.item(1).text())
        self.assertEqual(2, dialog.action_list.count())
        self.assertIs(wait, dialog.selected_action)

        dialog.close()

    def test_action_picker_only_contains_actions_and_cannot_accept_an_empty_library(self) -> None:
        dialog = ActionPickerDialog({}, title="插入基础动作")
        self.addCleanup(dialog.close)
        self.assertIsNone(dialog.findChild(QTabWidget))
        self.assertIsNone(dialog.findChild(QSpinBox))
        self.assertIsNone(dialog.selected_action)
        self.assertFalse(dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).isEnabled())

    def test_block_editors_only_show_the_selected_parameter(self) -> None:
        for kind, label, maximum in (
            (InsertKind.LOOP, "循环次数", 999),
            (InsertKind.PARALLEL, "并行分支数", 8),
        ):
            with self.subTest(kind=kind):
                dialog = BlockCountDialog(kind)
                self.addCleanup(dialog.close)
                self.assertEqual(kind.label, dialog.windowTitle())
                self.assertIsNone(dialog.findChild(QTabWidget))
                self.assertIsNone(dialog.findChild(QListWidget))
                self.assertEqual([dialog.count], dialog.findChildren(QSpinBox))
                self.assertEqual(label, dialog.count.accessibleName())
                self.assertEqual((2, maximum), (dialog.count.minimum(), dialog.count.maximum()))
                self.assertEqual(2, dialog.count.value())
                button = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
                self.assertEqual(kind.label, button.text())

    def test_confirming_counts_creates_independent_empty_drafts(self) -> None:
        owner = QWidget()
        owner.show()
        self.addCleanup(owner.close)

        def submit_count() -> None:
            dialog = QApplication.activeModalWidget()
            if isinstance(dialog, BlockCountDialog):
                dialog.count.setValue(8)
                QTest.keyClick(dialog.count, Qt.Key.Key_Return)

        QTimer.singleShot(0, submit_count)
        loop = BlockCountDialog.choose(InsertKind.LOOP, owner)
        self.assertIsInstance(loop, LoopBlock)
        self.assertEqual(8, loop.repeat_count)
        self.assertEqual([], loop.items)
        QTimer.singleShot(0, submit_count)
        parallel = BlockCountDialog.choose(InsertKind.PARALLEL, owner)
        self.assertIsInstance(parallel, ParallelBlock)
        self.assertEqual(8, len({branch.branch_id for branch in parallel.branches}))
        self.assertTrue(all(not branch.items for branch in parallel.branches))
        self.assertEqual(8, len({id(branch.items) for branch in parallel.branches}))

    def test_nested_plus_after_pan_and_zoom_anchors_left_at_the_right_edge(self) -> None:
        editor = WorkflowEditorView()
        self.addCleanup(editor.close)
        editor.resize(480, 560)
        editor.show()
        received = []
        editor.insert_node_requested.connect(lambda target, kind: received.append((target, kind)))
        block = ParallelBlock("fork", [ParallelBranch("left", []), ParallelBranch("right", [])])
        canvas = editor.sequence_list
        canvas.render_entries([LoopBlock("loop", [block], 3)])
        view = canvas.view
        view.scale(1.1, 1.1)
        self.application.processEvents()
        node = canvas._node_items["loop"]
        lane = node._parallels["fork"].lanes[1]
        marker = node.mapToScene(QPointF(lane.center_x, lane.marker_y(0)))
        view.centerOn(marker)
        scroll = view.horizontalScrollBar()
        scroll.setValue(scroll.value() + view.mapFromScene(marker).x() - view.viewport().width() + 45)
        point = view.mapFromScene(marker)
        self.assertTrue(view.viewport().rect().contains(point))
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=point)
        menu = editor.insertion_menu
        self.assertTrue(menu.isVisible())
        self.assertLess(menu.geometry().right(), view.viewport().mapToGlobal(point).x())
        command = next(item for item in menu.actions() if item.data() is InsertKind.ACTION)
        QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(command).center())
        self.assertEqual([(InsertionTarget(0, "fork", "right"), InsertKind.ACTION)], received)
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.assertTrue(menu.isVisible())
        canvas.toggle_container("loop")
        self.assertFalse(menu.isVisible())
        command.trigger()
        self.assertEqual(1, len(received))

    def test_large_platform_font_keeps_category_and_action_rows_separate(self) -> None:
        parent = QWidget()
        font = parent.font()
        font.setPointSize(16)
        parent.setFont(font)
        actions = [
            _action(f"move-{index}", f"机械臂动作 {index}", ActionType.MOVE)
            for index in range(12)
        ]
        dialog = ActionPickerDialog(
            {ActionType.MOVE: actions},
            title="插入动作",
            parent=parent,
        )
        dialog.show()
        self.application.processEvents()

        for list_widget in (dialog.category_list, dialog.action_list):
            minimum_row_height = list_widget.fontMetrics().lineSpacing() + 12
            first_rect = list_widget.visualItemRect(list_widget.item(0))
            self.assertGreaterEqual(first_rect.height(), minimum_row_height)
            if list_widget.count() > 1:
                second_rect = list_widget.visualItemRect(list_widget.item(1))
                self.assertGreaterEqual(second_rect.top(), first_rect.bottom() + 1)

        dialog.close()
        parent.close()


def _action(
    action_id: str,
    name: str,
    action_type: ActionType,
) -> ActionDefinition:
    return ActionDefinition(
        id=action_id,
        name=name,
        type=action_type,
        parameters={},
    )


if __name__ == "__main__":
    unittest.main()
