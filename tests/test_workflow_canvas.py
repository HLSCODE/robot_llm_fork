from __future__ import annotations

import gc
import unittest
from unittest.mock import patch

from PySide6.QtCore import QEvent, QMimeData, QPoint, QPointF, Qt
from PySide6.QtGui import (
    QAction,
    QColor,
    QContextMenuEvent,
    QDragEnterEvent,
    QDragMoveEvent,
    QHelpEvent,
    QImage,
    QPainter,
    QPalette,
    QWheelEvent,
)
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsProxyWidget,
    QGraphicsScene,
    QGraphicsSceneHoverEvent,
    QGraphicsView,
    QMenu,
    QStyleOptionGraphicsItem,
)

from src.application import WorkflowCompiler
from src.domain.models import (
    ActionDefinition,
    ActionType,
    LoopBlock,
    ParallelBlock,
    ParallelBranch,
    SequenceItem,
    SequenceItemStatus,
    SubworkflowBlock,
)
from src.domain.workflow import WorkflowDocument
from src.gui.drag_preview_style import DRAG_CARD_OPACITY, DRAG_CARD_RELATIVE_SCALE
from src.gui.theme import DARK_COLORS, LIGHT_COLORS, build_palette
from src.gui.widget_style import RoundedMenu
from src.gui.views import WorkflowCanvasWidget
from src.gui.tooltips import install_tooltip_service
from src.gui.views.workflow_canvas.items import (
    InsertionItem,
    NodeDragPreviewItem,
    StartEndItem,
    WorkflowNodeItem,
)
from src.gui.views.workflow_canvas.placements import InsertionTarget
from src.gui.views.workflow_canvas.tokens import (
    ControlFlowKind,
    INSERT_HOVER_TRANSITION_MS,
    LOOP_CHILD_GAP,
    LOOP_CHILD_HEIGHT,
    LOOP_HEADER_HEIGHT,
    LOOP_NODE_WIDTH,
    LOOP_SECTION_GAP,
    NODE_DRAG_THRESHOLD,
    NODE_HEIGHT,
    NODE_WIDTH,
    PARALLEL_BODY_TOP,
    PARALLEL_BRANCH_BAR_HEIGHT,
    PARALLEL_BRANCH_GAP,
    PARALLEL_BRANCH_HEADER_HEIGHT,
    PARALLEL_BRANCH_PADDING,
    PARALLEL_BRANCH_TOP,
    PARALLEL_BRANCH_WIDTH,
    PARALLEL_CHILD_GAP,
    PARALLEL_CHILD_HEIGHT,
    PARALLEL_HEADER_HEIGHT,
    PARALLEL_ROW_HEIGHT,
    PARALLEL_SECTION_GAP,
    canvas_colors,
    contrasting_text,
    control_flow_colors,
)


class WorkflowCanvasTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.canvas = WorkflowCanvasWidget()

    def test_running_loop_children_remain_inspectable_beyond_five(self) -> None:
        children = [_item(f"child-{index}") for index in range(12)]
        loop = LoopBlock(uuid="loop", items=children, repeat_count=2)
        document = WorkflowDocument.from_entries(
            workflow_id="inspect", name="Inspect", revision=0, entries=[loop],
        )
        self.canvas.resize(620, 500)
        self.canvas.render_entries([loop])
        self.canvas.begin_execution(WorkflowCompiler().compile(document))
        self.canvas.show()
        QApplication.processEvents()
        node = self.canvas._node_items["loop"]
        position = QPointF(
            node.node_width / 2,
            LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP
            + 11 * (LOOP_CHILD_HEIGHT + LOOP_CHILD_GAP) + LOOP_CHILD_HEIGHT / 2,
        )
        self.assertEqual("child-11", node.item_uuid_at(position))
        self.assertGreater(node.node_height, position.y())
        self.assertIsNone(node._loop_insertion_index_at(position))
        self.canvas.view.centerOn(node.mapToScene(position))
        QApplication.processEvents()
        requests = []
        self.canvas.edit_requested.connect(lambda: requests.append(True))
        QTest.mouseDClick(
            self.canvas.view.viewport(), Qt.MouseButton.LeftButton,
            pos=self.canvas.view.mapFromScene(node.mapToScene(position)),
        )
        self.assertEqual([True], requests)
        self.assertEqual("child-11", self.canvas.current_sequence_item().uuid)
        running = _item("child-0")
        running.status = SequenceItemStatus.RUNNING
        self.canvas.update_execution_step(0, running)
        self.assertEqual("child-11", self.canvas.current_sequence_item().uuid)
        self.assertFalse(self.canvas.update_current_action(children[0].definition))

    def test_subworkflow_scope_edits_publish_the_root_document(self) -> None:
        subworkflow = SubworkflowBlock(
            uuid="subworkflow",
            name="Reusable task",
            items=[_item("inside")],
            source_workflow_id="source",
            source_revision=2,
        )
        self.canvas.render_entries((subworkflow,))

        self.assertTrue(self.canvas.enter_subworkflow("subworkflow"))
        self.canvas.insert_action(_action("added"))
        self.canvas.leave_scope()

        root = self.canvas.get_entries()
        self.assertEqual(1, len(root))
        restored = root[0]
        self.assertIsInstance(restored, SubworkflowBlock)
        assert isinstance(restored, SubworkflowBlock)
        self.assertEqual(
            ["inside", "added"],
            [item.definition.id for item in restored.items],
        )
        self.canvas.show()
        QApplication.processEvents()

    def test_execution_start_requires_exact_single_root_selection(self) -> None:
        loop = LoopBlock("loop", [_item("inside")], 2)
        subworkflow = SubworkflowBlock("sub", "Sub", [_item("child")])
        self.canvas.render_entries([_item("first"), loop, subworkflow])
        requests = []
        self.canvas.start_from_selected_requested.connect(lambda: requests.append(True))
        self.canvas.set_current_entry_row(1)
        self.assertEqual("loop", self.canvas.selected_execution_start_node_id())
        self.canvas._on_node_focused("loop", "inside", False)
        self.assertIsNone(self.canvas.selected_execution_start_node_id())
        menu = self.canvas._create_context_menu()
        self.assertIsNotNone(menu)
        self.assertFalse(menu.actions()[0].isEnabled())
        self.canvas.set_current_entry_row(0)
        menu = self.canvas._create_context_menu()
        menu.actions()[0].trigger()
        self.assertEqual([True], requests)
        self.canvas.set_selected_entry_rows([0, 1])
        self.assertIsNone(self.canvas.selected_execution_start_node_id())
        self.canvas.enter_subworkflow("sub")
        self.canvas.set_current_entry_row(0)
        self.assertIsNone(self.canvas.selected_execution_start_node_id())

    def test_partial_execution_keeps_skipped_nodes_and_subworkflow_progress(self) -> None:
        entries = [_item("skip"), SubworkflowBlock("sub", "Sub", [_item("inside")]), _item("last")]
        document = WorkflowDocument.from_entries(workflow_id="partial", name="Partial", revision=0, entries=entries)
        compiler = WorkflowCompiler()
        compiled = compiler.compile(document, start_node_id="sub")
        self.canvas.render_entries(entries)
        self.canvas.begin_execution(compiled)
        self.assertEqual([entry.uuid for entry in entries], [entry.uuid for entry in self.canvas.get_entries()])
        self.assertTrue(self.canvas._node_items["skip"].execution_skipped)
        self.assertIsNone(self.canvas.selected_execution_start_node_id())
        running = _item("inside")
        running.status = SequenceItemStatus.RUNNING
        self.canvas.update_execution_step(0, running)
        self.assertTrue(self.canvas._node_items["sub"].execution_pulse_active)
        running.status = SequenceItemStatus.SUCCESS
        self.canvas.update_execution_step(0, running)
        self.canvas.finish_execution()
        self.assertTrue(self.canvas._node_items["skip"].execution_skipped)
        self.assertEqual(SequenceItemStatus.SUCCESS, self.canvas.get_entries()[1].items[0].status)
        self.assertNotIn("已跳过", str(document.to_dict()))
        self.canvas.begin_execution(compiler.compile(document))
        self.assertFalse(self.canvas._node_items["skip"].execution_skipped)
        self.canvas.finish_execution()

    def tearDown(self) -> None:
        self.canvas.close()
        self.canvas.deleteLater()
        QApplication.processEvents()

    def test_canvas_view_uses_background_separation_without_outer_frame(self) -> None:
        self.assertEqual(QFrame.Shape.NoFrame, self.canvas.view.frameShape())
        self.assertEqual(
            self.canvas.view.ViewportUpdateMode.FullViewportUpdate,
            self.canvas.view.viewportUpdateMode(),
        )
        self.assertFalse(
            self.canvas.view.optimizationFlags()
            & self.canvas.view.OptimizationFlag.DontSavePainterState
        )

    def test_light_loop_header_uses_structural_surface_without_action_stripe(
        self,
    ) -> None:
        original_palette = self.application.palette()
        try:
            self.application.setPalette(build_palette(LIGHT_COLORS))
            loop = LoopBlock(
                uuid="loop-style",
                items=[_item("inside")],
                repeat_count=2,
            )
            node = WorkflowNodeItem("loop-style", loop)
            image = QImage(
                round(node.node_width),
                round(LOOP_HEADER_HEIGHT),
                QImage.Format.Format_ARGB32_Premultiplied,
            )
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            node.paint(painter, QStyleOptionGraphicsItem())
            painter.end()

            card_left = (LOOP_NODE_WIDTH - NODE_WIDTH) / 2.0
            sampled = image.pixelColor(
                round(card_left + 3.0),
                round(LOOP_HEADER_HEIGHT / 2.0),
            )
            colors = control_flow_colors(ControlFlowKind.LOOP)
            surface_distance = _color_distance(sampled, colors.header)
            accent_distance = _color_distance(sampled, colors.accent)
            self.assertLess(surface_distance, accent_distance)
        finally:
            self.application.setPalette(original_palette)

    def test_node_hover_paint_never_queries_global_mouse_position(self) -> None:
        entries = (
            _item("hover-action"),
            LoopBlock(uuid="hover-loop", items=[_item("inside")], repeat_count=2),
            SubworkflowBlock(uuid="hover-sub", name="Task", items=[_item("child")]),
            _parallel(),
        )
        for entry in entries:
            with self.subTest(entry=type(entry).__name__):
                node = WorkflowNodeItem("hover-test", entry)

                def render():
                    image = QImage(round(node.node_width), round(node.node_height),
                                   QImage.Format.Format_ARGB32_Premultiplied)
                    image.fill(Qt.GlobalColor.transparent)
                    painter = QPainter(image)
                    try:
                        node.paint(painter, QStyleOptionGraphicsItem())
                    finally:
                        painter.end()
                    return image

                with patch.object(WorkflowNodeItem, "isUnderMouse",
                                  side_effect=AssertionError("unsafe global mouse query")):
                    normal = render()
                    enter = QGraphicsSceneHoverEvent(QEvent.Type.GraphicsSceneHoverEnter)
                    enter.setPos(node._header_rect().center())
                    node.hoverEnterEvent(enter)
                    node._hover.setCurrentTime(node._hover.duration())
                    hovered = render()
                    self.assertNotEqual(normal, hovered)
                    node.hoverLeaveEvent(QGraphicsSceneHoverEvent(QEvent.Type.GraphicsSceneHoverLeave))
                    node._hover.setCurrentTime(node._hover.duration())
                    self.assertEqual(normal, render())
                    node.setSelected(True)
                    self.assertNotEqual(normal, render())
                node.deleteLater()

    def test_loop_children_are_connected_by_theme_edge(self) -> None:
        original_palette = self.application.palette()
        try:
            for palette in (
                build_palette(LIGHT_COLORS),
                _palette("#0f172a", "#111827", "#f1f5f9"),
            ):
                self.application.setPalette(palette)
                loop = LoopBlock(
                    uuid="loop-spine",
                    items=[_item("first"), _item("second")],
                    repeat_count=2,
                )
                node = WorkflowNodeItem("loop-spine", loop)
                image = QImage(
                    round(node.node_width),
                    round(node.node_height),
                    QImage.Format.Format_ARGB32_Premultiplied,
                )
                image.fill(Qt.GlobalColor.transparent)
                painter = QPainter(image)
                node.paint(painter, QStyleOptionGraphicsItem())
                painter.end()

                connector_y = round(
                    LOOP_HEADER_HEIGHT
                    + LOOP_SECTION_GAP
                    + LOOP_CHILD_HEIGHT
                    + 1.0
                )
                sampled = image.pixelColor(round(LOOP_NODE_WIDTH / 2.0), connector_y)
                self.assertLess(_color_distance(sampled, canvas_colors().edge), 4.0)
                self.assertGreater(sampled.alphaF(), 0.7)
        finally:
            self.application.setPalette(original_palette)

    def test_selected_loop_child_card_occludes_the_loop_spine(self) -> None:
        loop = LoopBlock(
            uuid="selected-loop-child",
            items=[_item("selected-child")],
            repeat_count=2,
        )
        node = WorkflowNodeItem(loop.uuid, loop)
        node.set_active_child_uuid("selected-child")
        image = QImage(
            round(node.node_width),
            round(node.node_height),
            QImage.Format.Format_ARGB32_Premultiplied,
        )
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        node.paint(painter, QStyleOptionGraphicsItem())
        painter.end()

        child_y = round(LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP + 8.0)
        center_x = round(LOOP_NODE_WIDTH / 2.0)
        center_pixel = image.pixelColor(center_x, child_y)
        adjacent_pixel = image.pixelColor(center_x + 20, child_y)

        self.assertGreater(center_pixel.alphaF(), 0.99)
        self.assertGreater(adjacent_pixel.alphaF(), 0.99)
        self.assertLess(_color_distance(center_pixel, adjacent_pixel), 4.0)

    def test_start_and_end_nodes_remain_visible_when_hovered(self) -> None:
        self.canvas.render_entries(())
        self.canvas.view.fit_workflow()
        QApplication.processEvents()
        endpoints = [item for item in self.canvas.scene.items() if isinstance(item, StartEndItem)]

        self.assertEqual(2, len(endpoints))
        endpoint_identities = {id(endpoint) for endpoint in endpoints}
        gc.collect()
        self.assertEqual(
            endpoint_identities,
            {
                id(endpoint)
                for endpoint in self.canvas._endpoint_items  # noqa: SLF001
            },
        )
        background = self.canvas.scene.backgroundBrush().color()
        for endpoint in endpoints:
            position = self.canvas.view.mapFromScene(endpoint.sceneBoundingRect().center())
            QTest.mouseMove(self.canvas.view.viewport(), position)
            QApplication.processEvents()
            tooltip_event = QHelpEvent(
                QEvent.Type.ToolTip,
                position,
                self.canvas.view.viewport().mapToGlobal(position),
            )
            QApplication.sendEvent(self.canvas.view.viewport(), tooltip_event)
            QTest.qWait(50)
            QApplication.processEvents()
            rendered = self.canvas.view.viewport().grab().toImage()
            self.assertTrue(endpoint.isVisible())
            # View coordinates are logical; the grabbed image stores physical pixels.
            sample = position * rendered.devicePixelRatio()
            self.assertNotEqual(background, rendered.pixelColor(sample))

    def test_insert_move_and_undo_redo_publish_canonical_entries(self) -> None:
        changes = []
        self.canvas.sequence_changed.connect(lambda: changes.append("changed"))
        first = _item("first")
        second = _item("second")
        self.canvas.render_entries((first, second))
        self.canvas.set_current_entry_row(1)

        self.assertTrue(self.canvas.move_selected(-1))
        self.assertEqual(
            ("second", "first"),
            tuple(entry.uuid for entry in self.canvas.get_entries()),
        )

        self.canvas.undo()
        self.assertEqual(
            ("first", "second"),
            tuple(entry.uuid for entry in self.canvas.get_entries()),
        )
        self.canvas.redo()
        self.assertEqual(
            ("second", "first"),
            tuple(entry.uuid for entry in self.canvas.get_entries()),
        )
        self.assertEqual(3, len(changes))

    def test_visual_insertion_target_forwards_the_requested_index(self) -> None:
        self.canvas.render_entries((_item("first"),))
        requested: list[int] = []
        self.canvas.insert_action_requested.connect(requested.append)
        insertions = sorted(
            (item for item in self.canvas.scene.items() if isinstance(item, InsertionItem)),
            key=lambda item: item.scenePos().y(),
        )

        for insertion in insertions:
            view_position = self.canvas.view.mapFromScene(insertion.sceneBoundingRect().center())
            QTest.mouseClick(
                self.canvas.view.viewport(),
                Qt.MouseButton.LeftButton,
                pos=view_position,
            )

        self.assertEqual([0, 1], requested)

    def test_insertion_target_animates_and_labels_mouse_hover(self) -> None:
        self.canvas.resize(620, 700)
        self.canvas.render_entries((_item("first"),))
        self.canvas.show()
        self.canvas.activateWindow()
        QApplication.processEvents()
        insertion = self.canvas._insertion_items[0]  # noqa: SLF001
        target = self.canvas.view.mapFromScene(
            insertion.scenePos() + QPointF(22.0, 22.0)
        )

        # Start outside the target even if a previous GUI test left the native
        # cursor at this exact position; otherwise Qt may omit the hover move.
        QTest.mouseMove(self.canvas.view.viewport(), QPoint(2, 2), delay=20)
        QTest.mouseMove(self.canvas.view.viewport(), target, delay=20)
        QTest.qWait(INSERT_HOVER_TRANSITION_MS + 30)

        self.assertTrue(insertion.is_hovered)
        self.assertGreater(insertion.hover_phase, 0.9)
        self.assertEqual("插入基础动作、循环或并行", insertion.toolTip())

        QTest.mouseMove(self.canvas.view.viewport(), QPoint(2, 2), delay=20)
        QTest.qWait(INSERT_HOVER_TRANSITION_MS + 30)
        self.assertFalse(insertion.is_hovered)
        self.assertLess(insertion.hover_phase, 0.1)

    def test_loop_container_supports_count_edit_and_unwrap(self) -> None:
        self.canvas.render_entries((_item("first"), _item("second")))
        self.canvas.set_selected_entry_rows((0, 1))

        total_steps = self.canvas.wrap_selected_in_loop(3)

        self.assertEqual(6, total_steps)
        loop = self.canvas.current_loop_block()
        self.assertIsNotNone(loop)
        assert loop is not None
        self.assertEqual(3, loop.repeat_count)
        self.assertTrue(self.canvas.update_current_loop_count(4))
        self.assertEqual(4, self.canvas.current_loop_block().repeat_count)
        self.assertTrue(self.canvas.unwrap_selected_loop())
        self.assertEqual(
            ("first", "second"),
            tuple(entry.uuid for entry in self.canvas.get_entries()),
        )

    def test_subworkflow_and_parallel_nodes_can_be_wrapped_in_a_loop(self) -> None:
        task = SubworkflowBlock(
            uuid="saved-task",
            name="已保存任务",
            items=[_item("task-action")],
        )
        parallel = ParallelBlock(
            uuid="parallel",
            branches=[ParallelBranch("branch", [_item("parallel-action")])],
        )
        self.canvas.render_entries((task, parallel))
        self.canvas.set_selected_entry_rows((0, 1))

        total_steps = self.canvas.wrap_selected_in_loop(3)

        self.assertEqual(6, total_steps)
        entries = self.canvas.get_entries()
        self.assertEqual(1, len(entries))
        self.assertIsInstance(entries[0], LoopBlock)
        assert isinstance(entries[0], LoopBlock)
        self.assertIsInstance(entries[0].items[0], SubworkflowBlock)
        self.assertIsInstance(entries[0].items[1], ParallelBlock)

    def test_loop_is_expanded_and_supports_precise_child_insertion(self) -> None:
        loop = LoopBlock(
            uuid="loop",
            items=[_item("first"), _item("second")],
            repeat_count=2,
        )
        self.canvas.render_entries((loop,))
        node = next(
            item for item in self.canvas.scene.items() if isinstance(item, WorkflowNodeItem)
        )

        self.assertGreater(node.node_width, 300)
        self.assertGreater(node.node_height, 200)
        self.assertLessEqual(NODE_HEIGHT, 60.0)
        self.assertGreaterEqual((LOOP_NODE_WIDTH - NODE_WIDTH) / 2.0, 80.0)
        self.assertEqual(
            0,
            node._loop_insertion_index_at(  # noqa: SLF001
                QPointF(
                    node.node_width / 2.0,
                    LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP / 2.0,
                ),
            ),
        )
        self.assertEqual(
            2,
            node._loop_insertion_index_at(  # noqa: SLF001
                QPointF(
                    node.node_width / 2.0,
                    LOOP_HEADER_HEIGHT
                    + LOOP_SECTION_GAP
                    + 2 * LOOP_CHILD_HEIGHT
                    + LOOP_CHILD_GAP
                    + LOOP_SECTION_GAP / 2.0,
                ),
            ),
        )
        requested: list[tuple[str, int]] = []
        self.canvas.insert_loop_action_requested.connect(
            lambda loop_uuid, index: requested.append((loop_uuid, index))
        )
        first_insert_position = self.canvas.view.mapFromScene(
            node.mapToScene(
                QPointF(
                    node.node_width / 2.0,
                    LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP / 2.0,
                )
            )
        )
        QTest.mouseClick(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=first_insert_position,
        )
        self.assertEqual([("loop", 0)], requested)
        self.assertTrue(
            self.canvas.insert_action_into_loop(
                "loop",
                1,
                _action("inserted"),
            )
        )
        rendered = self.canvas.get_entries()[0]
        assert isinstance(rendered, LoopBlock)
        self.assertEqual(
            ["first", "inserted", "second"],
            [item.definition.id for item in rendered.items],
        )
        self.canvas.undo()
        restored = self.canvas.get_entries()[0]
        assert isinstance(restored, LoopBlock)
        self.assertEqual(["first", "second"], [item.uuid for item in restored.items])

    def test_loop_insertion_marker_tooltip_takes_priority_over_loop_details(self) -> None:
        loop = LoopBlock(
            uuid="loop",
            items=[_item("inside")],
            repeat_count=2,
        )
        self.canvas.render_entries((loop,))
        self.canvas.show()
        QApplication.processEvents()
        node = self.canvas._node_items["loop"]  # noqa: SLF001
        marker_position = QPointF(
            LOOP_NODE_WIDTH / 2.0,
            LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP / 2.0,
        )

        self.assertEqual("插入基础动作、循环或并行", node.tooltip_at(marker_position))
        viewport_position = self.canvas.view.mapFromScene(
            node.mapToScene(marker_position)
        )
        tooltip_service = install_tooltip_service(self.application)
        tooltip_event = QHelpEvent(
            QEvent.Type.ToolTip,
            viewport_position,
            self.canvas.view.viewport().mapToGlobal(viewport_position),
        )
        QApplication.sendEvent(self.canvas.view.viewport(), tooltip_event)
        QApplication.processEvents()
        self.assertEqual("插入基础动作、循环或并行", tooltip_service.bubble.text)

    def test_loop_child_can_be_selected_and_double_clicked_for_editing(self) -> None:
        loop = LoopBlock(
            uuid="loop",
            items=[_item("child")],
            repeat_count=2,
        )
        self.canvas.resize(620, 700)
        self.canvas.render_entries((loop,))
        self.canvas.show()
        QApplication.processEvents()
        node = self.canvas._node_items["loop"]  # noqa: SLF001
        child_position = self.canvas.view.mapFromScene(
            node.mapToScene(
                QPointF(
                    node.node_width / 2.0,
                    LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP + LOOP_CHILD_HEIGHT / 2.0,
                )
            )
        )
        edit_requests: list[str] = []
        self.canvas.edit_requested.connect(lambda: edit_requests.append("edit"))
        node.setSelected(True)
        self.canvas._current_item_uuid = "loop"  # noqa: SLF001

        QTest.mouseClick(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=child_position,
        )
        current = self.canvas.current_sequence_item()
        self.assertIsNotNone(current)
        assert current is not None
        self.assertEqual("child", current.uuid)
        self.assertEqual("child", node._active_child_uuid)  # noqa: SLF001

        QTest.mouseDClick(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=child_position,
        )
        self.assertEqual(["edit"], edit_requests)

    def test_delete_targets_selected_loop_child_before_loop_container(self) -> None:
        loop = LoopBlock(
            uuid="loop",
            items=[_item("first-child"), _item("second-child")],
            repeat_count=2,
        )
        self.canvas.resize(620, 700)
        self.canvas.render_entries((loop,))
        self.canvas.show()
        QApplication.processEvents()
        node = self.canvas._node_items["loop"]  # noqa: SLF001
        first_child_position = self.canvas.view.mapFromScene(
            node.mapToScene(
                QPointF(
                    node.node_width / 2.0,
                    LOOP_HEADER_HEIGHT
                    + LOOP_SECTION_GAP
                    + LOOP_CHILD_HEIGHT / 2.0,
                )
            )
        )

        QTest.mouseClick(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=first_child_position,
        )
        self.assertEqual("first-child", self.canvas.current_entry().uuid)

        self.assertTrue(self.canvas.delete_selected())
        entries = self.canvas.get_entries()
        self.assertEqual(1, len(entries))
        self.assertIsInstance(entries[0], LoopBlock)
        assert isinstance(entries[0], LoopBlock)
        self.assertEqual(["second-child"], [item.uuid for item in entries[0].items])

        self.canvas.undo()
        restored = self.canvas.get_entries()
        assert isinstance(restored[0], LoopBlock)
        self.assertEqual(
            ["first-child", "second-child"],
            [item.uuid for item in restored[0].items],
        )
        self.canvas.redo()
        redone = self.canvas.get_entries()
        assert isinstance(redone[0], LoopBlock)
        self.assertEqual(["second-child"], [item.uuid for item in redone[0].items])

        self.canvas.set_current_entry_row(0)
        self.assertTrue(self.canvas.delete_selected())
        self.assertEqual([], self.canvas.get_entries())

    def test_loop_child_uses_its_own_tooltip_and_drag_thumbnail(self) -> None:
        child = _item("child")
        child.definition.parameters["target"] = "sample"
        loop = LoopBlock(uuid="loop", items=[child], repeat_count=2)
        self.canvas.resize(620, 700)
        self.canvas.render_entries((loop,))
        self.canvas.show()
        QApplication.processEvents()
        node = self.canvas._node_items["loop"]  # noqa: SLF001
        child_position = self.canvas.view.mapFromScene(
            node.mapToScene(
                QPointF(
                    node.node_width / 2.0,
                    LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP + LOOP_CHILD_HEIGHT / 2.0,
                )
            )
        )

        child_local_position = QPointF(
            node.node_width / 2.0,
            LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP + LOOP_CHILD_HEIGHT / 2.0,
        )
        self.assertIn("child", node.tooltip_at(child_local_position))
        self.assertNotIn("循环 2 次", node.tooltip_at(child_local_position))
        tooltip_service = install_tooltip_service(self.application)
        tooltip_event = QHelpEvent(
            QEvent.Type.ToolTip,
            child_position,
            self.canvas.view.viewport().mapToGlobal(child_position),
        )
        QApplication.sendEvent(self.canvas.view.viewport(), tooltip_event)
        QApplication.processEvents()
        self.assertIn("child", tooltip_service.bubble.text)

        QTest.mousePress(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=child_position,
        )
        QTest.mouseMove(
            self.canvas.view.viewport(),
            child_position + QPoint(0, NODE_DRAG_THRESHOLD + 4),
            delay=20,
        )
        QApplication.processEvents()
        preview = node.drag_preview
        self.assertIsNotNone(preview)
        assert preview is not None
        self.assertEqual("child", preview.node_id)
        self.assertEqual(
            (
                round(NODE_WIDTH * DRAG_CARD_RELATIVE_SCALE),
                round(NODE_HEIGHT * DRAG_CARD_RELATIVE_SCALE),
            ),
            (preview.pixmap().width(), preview.pixmap().height()),
        )
        self.assertEqual(DRAG_CARD_OPACITY, preview.opacity())
        self.assertEqual(1.0, node.opacity())

        image = QImage(
            round(node.boundingRect().width()),
            round(node.boundingRect().height()),
            QImage.Format.Format_ARGB32_Premultiplied,
        )
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        try:
            node.paint(painter, QStyleOptionGraphicsItem())
        finally:
            painter.end()
        child_y = round(LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP + 8.0)
        center_x = round(node.node_width / 2.0)
        center_pixel = image.pixelColor(center_x, child_y)
        adjacent_pixel = image.pixelColor(center_x + 20, child_y)
        self.assertGreater(center_pixel.alphaF(), 0.99)
        self.assertLess(_color_distance(center_pixel, adjacent_pixel), 4.0)

        QTest.mouseRelease(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=child_position + QPoint(0, NODE_DRAG_THRESHOLD + 4),
        )

    def test_loop_container_drag_keeps_full_thumbnail_and_reorders(self) -> None:
        loop = LoopBlock(
            uuid="loop",
            items=[_item("inside-first"), _item("inside-second")],
            repeat_count=2,
        )
        self.canvas.resize(620, 900)
        self.canvas.render_entries((_item("before"), loop, _item("after")))
        self.canvas.show()
        QApplication.processEvents()
        loop_node = self.canvas._node_items["loop"]  # noqa: SLF001
        header_position = self.canvas.view.mapFromScene(
            loop_node.mapToScene(QPointF(loop_node.node_width / 2.0, 20.0))
        )
        insertion = self.canvas._insertion_items[-1]  # noqa: SLF001
        target = self.canvas.view.mapFromScene(
            insertion.scenePos() + QPointF(22.0, 22.0)
        )

        QTest.mousePress(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=header_position,
        )
        QTest.mouseMove(self.canvas.view.viewport(), target, delay=20)
        QApplication.processEvents()
        preview = loop_node.drag_preview
        self.assertIsNotNone(preview)
        assert preview is not None
        self.assertEqual("loop", preview.node_id)
        self.assertGreater(preview.pixmap().height(), 100)
        self.assertLess(loop_node.opacity(), 0.5)

        QTest.mouseRelease(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=target,
        )
        QApplication.processEvents()
        self.assertEqual(
            ("before", "after", "loop"),
            tuple(entry.uuid for entry in self.canvas.get_entries()),
        )

    def test_loop_container_cannot_be_dropped_into_its_own_body(self) -> None:
        loop = LoopBlock(
            uuid="loop",
            items=[_item("inside-first"), _item("inside-second")],
            repeat_count=2,
        )
        self.canvas.render_entries((_item("before"), loop, _item("after")))
        loop_node = self.canvas._node_items["loop"]  # noqa: SLF001
        target = loop_node.mapToScene(
            QPointF(
                loop_node.node_width / 2.0,
                LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP + LOOP_CHILD_HEIGHT / 2.0,
            )
        )

        self.canvas._on_node_drag_position("loop", target.x(), target.y())  # noqa: SLF001
        self.assertIsNone(self.canvas._drop_target)  # noqa: SLF001
        self.canvas._on_node_drag_ended("loop", True)  # noqa: SLF001

        entries = self.canvas.get_entries()
        self.assertEqual(("before", "loop", "after"), tuple(item.uuid for item in entries))
        assert isinstance(entries[1], LoopBlock)
        self.assertEqual(
            ("inside-first", "inside-second"),
            tuple(item.uuid for item in entries[1].items),
        )

    def test_container_cannot_be_moved_into_its_descendant_loop(self) -> None:
        nested_loop = LoopBlock(
            uuid="nested-loop",
            items=[_item("inside")],
            repeat_count=2,
        )
        task = SubworkflowBlock(
            uuid="task",
            name="包含循环的任务",
            items=[nested_loop],
        )
        self.canvas.render_entries((task, _item("after")))

        moved = self.canvas._move_entry("task", InsertionTarget(1, "nested-loop"))

        self.assertFalse(moved)
        entries = self.canvas.get_entries()
        self.assertEqual(("task", "after"), tuple(item.uuid for item in entries))
        assert isinstance(entries[0], SubworkflowBlock)
        self.assertEqual(("nested-loop",), tuple(item.uuid for item in entries[0].items))

    def test_double_clicking_subworkflow_inside_loop_enters_its_scope(self) -> None:
        subworkflow = SubworkflowBlock(
            uuid="nested-task",
            name="嵌套任务",
            items=[_item("nested-action")],
        )
        loop = LoopBlock(
            uuid="loop",
            items=[subworkflow],
            repeat_count=2,
        )
        self.canvas.resize(620, 700)
        self.canvas.render_entries((loop,))
        self.canvas.show()
        QApplication.processEvents()
        node = self.canvas._node_items["loop"]  # noqa: SLF001
        node.setSelected(True)
        self.canvas._current_item_uuid = "loop"  # noqa: SLF001
        subworkflow_position = self.canvas.view.mapFromScene(
            node.mapToScene(
                QPointF(
                    node.node_width / 2.0,
                    LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP + LOOP_CHILD_HEIGHT / 2.0,
                )
            )
        )

        QTest.mouseDClick(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=subworkflow_position,
        )
        QTest.mouseRelease(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=subworkflow_position,
        )

        self.assertEqual(1, self.canvas.entry_count())
        self.assertEqual("nested-action", self.canvas._entries[0].uuid)  # noqa: SLF001
        self.canvas.leave_scope()
        self.assertEqual([subworkflow], self.canvas.current_scope_entries())
        self.assertEqual(("nested-task",), self.canvas.selected_entry_ids())
        self.canvas.leave_scope()
        self.assertIsInstance(self.canvas.get_entries()[0], LoopBlock)
        self.assertEqual(1, self.canvas.entry_count())
        self.assertIn("loop", self.canvas._node_items)  # noqa: SLF001
        self.assertFalse(self.canvas.root_scope_button.isVisible())

    def test_dragging_actions_across_loop_boundary_preserves_entries(self) -> None:
        loop = LoopBlock(
            uuid="loop",
            items=[_item("inside")],
            repeat_count=2,
        )
        self.canvas.resize(620, 800)
        self.canvas.render_entries((_item("outside"), loop))
        self.canvas.show()
        QApplication.processEvents()
        loop_node = self.canvas._node_items["loop"]  # noqa: SLF001
        child_center = loop_node.mapToScene(
            QPointF(
                loop_node.node_width / 2.0,
                LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP + LOOP_CHILD_HEIGHT / 2.0,
            )
        )
        root_node = self.canvas._node_items["outside"]  # noqa: SLF001

        QTest.mousePress(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=self.canvas.view.mapFromScene(root_node.sceneBoundingRect().center()),
        )
        QTest.mouseMove(self.canvas.view.viewport(), self.canvas.view.mapFromScene(child_center), delay=20)
        QTest.mouseRelease(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=self.canvas.view.mapFromScene(child_center),
        )
        QApplication.processEvents()

        moved_into_loop = self.canvas.get_entries()
        self.assertEqual(1, len(moved_into_loop))
        assert isinstance(moved_into_loop[0], LoopBlock)
        self.assertEqual(["inside", "outside"], [item.uuid for item in moved_into_loop[0].items])

        loop_node = self.canvas._node_items["loop"]  # noqa: SLF001
        child_center = loop_node.mapToScene(
            QPointF(
                loop_node.node_width / 2.0,
                LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP + LOOP_CHILD_HEIGHT / 2.0,
            )
        )
        insertion = self.canvas._insertion_items[-1]  # noqa: SLF001
        root_target = insertion.scenePos() + QPointF(22.0, 22.0)
        QTest.mousePress(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=self.canvas.view.mapFromScene(child_center),
        )
        QTest.mouseMove(self.canvas.view.viewport(), self.canvas.view.mapFromScene(root_target), delay=20)
        QTest.mouseRelease(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=self.canvas.view.mapFromScene(root_target),
        )
        QApplication.processEvents()

        moved_out_of_loop = self.canvas.get_entries()
        assert isinstance(moved_out_of_loop[0], LoopBlock)
        self.assertEqual(["outside"], [item.uuid for item in moved_out_of_loop[0].items])
        self.assertEqual("inside", moved_out_of_loop[1].uuid)

    def test_dragging_root_subworkflow_into_loop_preserves_the_subworkflow(self) -> None:
        self.canvas.resize(620, 700)
        self.canvas.show()
        loop = LoopBlock(uuid="loop", items=[_item("inside")], repeat_count=2)
        task = SubworkflowBlock(
            uuid="task",
            name="可复用任务",
            items=[_item("task-action")],
        )
        self.canvas.render_entries((loop, task))
        loop_node = self.canvas._node_items["loop"]  # noqa: SLF001
        target = loop_node.mapToScene(
            QPointF(
                loop_node.node_width / 2.0,
                LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP + LOOP_CHILD_HEIGHT / 2.0,
            )
        )

        self.canvas._on_node_drag_position("task", target.x(), target.y())  # noqa: SLF001
        self.assertEqual(InsertionTarget(1, "loop"), self.canvas._drop_target)
        self.canvas._on_node_drag_ended("task", True)  # noqa: SLF001

        entries = self.canvas.get_entries()
        self.assertEqual(1, len(entries))
        self.assertIsInstance(entries[0], LoopBlock)
        assert isinstance(entries[0], LoopBlock)
        self.assertEqual(["inside", "task"], [entry.uuid for entry in entries[0].items])

    def test_compiled_event_mapping_updates_action_and_loop_progress(self) -> None:
        loop = LoopBlock(
            uuid="loop",
            items=[_item("child")],
            repeat_count=2,
        )
        plain = _item("plain")
        document = WorkflowDocument.from_entries(
            workflow_id="workflow",
            name="Workflow",
            revision=1,
            entries=(loop, plain),
        )
        compiled = WorkflowCompiler().compile(document)
        self.canvas.begin_execution(compiled)
        running_child = _item("child")
        running_child.status = SequenceItemStatus.RUNNING

        self.canvas.update_execution_step(0, running_child)
        self.canvas.update_loop_progress("loop", 1)

        rendered_loop = self.canvas.get_entries()[0]
        self.assertIsInstance(rendered_loop, LoopBlock)
        assert isinstance(rendered_loop, LoopBlock)
        self.assertIs(SequenceItemStatus.RUNNING, rendered_loop.items[0].status)
        self.assertEqual(1, rendered_loop.current_iteration)
        self.assertTrue(
            self.canvas._node_items["loop"].execution_pulse_active  # noqa: SLF001
        )
        before = tuple(entry.uuid for entry in self.canvas.get_entries())
        self.canvas.insert_action(_action("ignored-during-run"))
        self.assertEqual(before, tuple(entry.uuid for entry in self.canvas.get_entries()))
        self.canvas.finish_execution()

    def test_parallel_wrap_round_trip_and_undo_redo(self) -> None:
        self.canvas.render_entries((_item("first"), _item("second")))
        self.canvas.set_selected_entry_rows((0, 1))

        parallel = self.canvas.wrap_selected_in_parallel()

        self.assertEqual(2, len(parallel.branches))
        self.assertEqual(
            [["first"], ["second"]],
            [[item.uuid for item in branch.items] for branch in parallel.branches],
        )
        document = self.canvas.document(
            workflow_id="parallel-workflow",
            name="Parallel",
            revision=1,
        )
        restored = WorkflowDocument.from_dict(document.to_dict()).to_entries()[0]
        self.assertIsInstance(restored, ParallelBlock)
        self.canvas.undo()
        self.assertEqual(
            ("first", "second"),
            tuple(entry.uuid for entry in self.canvas.get_entries()),
        )
        self.canvas.redo()
        self.assertIsInstance(self.canvas.get_entries()[0], ParallelBlock)

    def test_loop_overview_draws_a_full_fork_instead_of_a_summary_card(self) -> None:
        self.addCleanup(QApplication.setPalette, QApplication.palette())
        for theme in (DARK_COLORS, LIGHT_COLORS):
            with self.subTest(window=theme.window):
                QApplication.setPalette(build_palette(theme))
                node = WorkflowNodeItem("outer", LoopBlock("outer", [_parallel()], 2))
                layout = node._parallels["parallel"]
                self.assertEqual(2, len(layout.lanes))
                self.assertLess(layout.bounds.width(), node.node_width)
                image = QImage(
                    round(node.node_width), round(node.node_height),
                    QImage.Format.Format_ARGB32_Premultiplied,
                )
                image.fill(QColor(theme.window))
                with QPainter(image) as painter:
                    node.paint(painter, QStyleOptionGraphicsItem())
                colors = control_flow_colors(ControlFlowKind.PARALLEL)
                x = round(layout.center_x)
                self.assertEqual(colors.header, image.pixelColor(x, round(layout.top + 4)))
                self.assertEqual(colors.footer, image.pixelColor(x, round(layout.footer.top() + 4)))
                for lane in layout.lanes:
                    y = round(lane.rows[0].top() + 5)
                    self.assertEqual(canvas_colors().surface, image.pixelColor(round(lane.center_x), y))
                    self.assertEqual(QColor(theme.window), image.pixelColor(x, y))

    def test_nested_parallel_opens_from_loop_and_returns_without_losing_the_root(self) -> None:
        block = _parallel()
        self.canvas.render_entries((LoopBlock("loop", [block], 2),))
        self.canvas._on_node_edit_requested("loop", block.uuid)
        self.assertIn(block.uuid, self.canvas._node_items)
        self.assertIsNone(self.canvas.current_scope_name)
        self.assertTrue(self.canvas.enter_parallel_branch(block.uuid, block.branches[0].branch_id))
        self.canvas.insert_action(_action("new"))
        self.assertIsNone(self.canvas.current_scope_name)
        self.assertIsNone(self.canvas.selected_execution_start_node_id())
        self.canvas.leave_scope()
        self.assertIn(block.uuid, self.canvas._node_items)
        self.canvas.leave_scope()
        self.assertIn("loop", self.canvas._node_items)
        loop = self.canvas.get_entries()[0]
        self.assertEqual(2, len(loop.items[0].branches[0].items))

    def test_parallel_wrap_enforces_runtime_branch_limit(self) -> None:
        self.canvas.render_entries(tuple(_item(f"branch-{index}") for index in range(9)))
        self.canvas.set_selected_entry_rows(tuple(range(9)))

        with self.assertRaisesRegex(ValueError, "最多支持 8 个分支"):
            self.canvas.wrap_selected_in_parallel()

        self.assertEqual(9, self.canvas.entry_count())

    def test_parallel_branch_insertion_and_library_drop_use_branch_coordinates(self) -> None:
        parallel = _parallel()
        self.canvas.render_entries((parallel,))
        node = self.canvas._node_items[parallel.uuid]  # noqa: SLF001
        requested: list[tuple[str, str, int]] = []
        self.canvas.insert_parallel_action_requested.connect(
            lambda parallel_id, branch_id, index: requested.append((parallel_id, branch_id, index))
        )
        marker = QPointF(
            PARALLEL_BRANCH_PADDING + PARALLEL_BRANCH_WIDTH / 2.0,
            PARALLEL_HEADER_HEIGHT
            + PARALLEL_SECTION_GAP
            + PARALLEL_BRANCH_HEADER_HEIGHT
            - PARALLEL_CHILD_GAP / 2.0,
        )
        position = self.canvas.view.mapFromScene(node.mapToScene(marker))

        QTest.mouseClick(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=position,
        )

        self.assertEqual(
            [(parallel.uuid, parallel.branches[0].branch_id, 0)],
            requested,
        )
        second_branch_point = node.mapToScene(
            QPointF(
                node.node_width - PARALLEL_BRANCH_PADDING - PARALLEL_BRANCH_WIDTH / 2.0,
                marker.y() + 70.0,
            )
        )
        self.canvas._on_action_dropped(  # noqa: SLF001
            _action("dropped"),
            second_branch_point.x(),
            second_branch_point.y(),
        )
        rendered = self.canvas.get_entries()[0]
        assert isinstance(rendered, ParallelBlock)
        self.assertEqual(
            ["right", "dropped"],
            [item.definition.id for item in rendered.branches[1].items],
        )

    def test_saved_task_drop_into_branch_and_nested_scope_undo(self) -> None:
        parallel = _parallel()
        self.canvas.render_entries((parallel,))
        task = SubworkflowBlock("embedded", "取管", [_item("inside")])
        self.canvas.insert_subworkflow_in_parallel_requested.connect(
            lambda name, uid, branch, index: self.canvas.insert_entry_into_parallel(
                uid, branch, index, task
            )
        )
        node = self.canvas._node_items[parallel.uuid]
        top = PARALLEL_HEADER_HEIGHT + PARALLEL_SECTION_GAP
        point = node.mapToScene(QPointF(
            PARALLEL_BRANCH_PADDING + PARALLEL_BRANCH_WIDTH / 2,
            top + PARALLEL_BRANCH_HEADER_HEIGHT + 50,
        ))
        self.canvas._on_task_dropped("取管", point.x(), point.y())
        self.assertTrue(self.canvas.enter_subworkflow("embedded"))
        self.canvas.insert_action(_action("new"))
        self.assertEqual(self.canvas.entry_count(), 2)
        self.canvas.leave_scope()
        self.assertIsNone(self.canvas.current_scope_name)
        self.assertEqual(self.canvas.entry_count(), 2)
        self.canvas.undo()
        self.canvas.leave_scope()
        root = self.canvas.get_entries()[0]
        self.assertEqual([item.uuid for item in root.branches[0].items], ["left", "embedded"])
        self.assertEqual(len(root.branches[0].items[1].items), 1)
        self.assertEqual(root.branches[1].items[0].uuid, "right")
        self.canvas.redo()
        self.assertEqual(len(self.canvas.get_entries()[0].branches[0].items[1].items), 2)

    def test_parallel_conflict_hints_and_named_branch_survive_undo_and_round_trip(self) -> None:
        parallel = _parallel()
        for branch in parallel.branches:
            item = branch.items[0]
            item.definition = ActionDefinition(
                item.uuid, item.uuid, ActionType.MOVE,
                {"目标": "机械臂", "臂": "左", "模式": "move_l", "点位": [0.0] * 6},
            )
        self.canvas.render_entries((parallel,))
        self.canvas._on_node_focused("parallel", "right", False)
        with patch("src.gui.views.workflow_canvas.widget.ask_text", return_value=("工位回位", True)):
            self.assertTrue(self.canvas.rename_current_parallel_branch())
        node = self.canvas._node_items["parallel"]
        center_x = PARALLEL_BRANCH_PADDING + PARALLEL_BRANCH_WIDTH / 2
        top = PARALLEL_HEADER_HEIGHT + PARALLEL_SECTION_GAP
        child = QPointF(center_x, top + PARALLEL_BRANCH_HEADER_HEIGHT + 28)
        self.assertIn("左机械臂", node.tooltip_at(child))
        self.assertIn("工位回位", node.toolTip())
        header = node.mapToScene(QPointF(center_x, top + 8))
        QTest.mouseDClick(
            self.canvas.view.viewport(), Qt.MouseButton.LeftButton,
            pos=self.canvas.view.mapFromScene(header),
        )
        self.assertEqual(self.canvas.entry_count(), 1)
        self.canvas.set_current_entry_row(0)
        self.assertFalse(self.canvas.delete_selected())
        self.assertTrue(self.canvas.update_current_action(_action("delay")))
        self.canvas.leave_scope()
        self.assertNotIn("资源冲突", self.canvas._node_items["parallel"].toolTip())
        self.canvas.undo()
        self.assertIn("资源冲突", self.canvas._node_items["parallel"].toolTip())
        self.canvas.redo()
        doc = self.canvas.document(workflow_id="named", name="named", revision=0)
        compiled = WorkflowCompiler().compile(WorkflowDocument.from_dict(doc.to_dict()))
        self.assertEqual(compiled.entries[0].branches[1].name, "工位回位")
        self.assertEqual(compiled.plan.root.children[0].branches[1].name, "工位回位")

    def test_parallel_branch_commands_preserve_invariants_and_are_undoable(self) -> None:
        parallel = ParallelBlock(
            uuid="parallel",
            branches=[
                ParallelBranch("left", [_item("left-a"), _item("left-b")]),
                ParallelBranch("middle", [_item("middle")]),
                ParallelBranch("right", [_item("right")]),
            ],
        )
        self.canvas.render_entries((parallel,))
        self.canvas.set_current_entry_row(0)
        self.canvas._current_item_uuid = "left-b"  # noqa: SLF001

        self.assertTrue(self.canvas.move_current_parallel_item(1))
        moved = self.canvas.get_entries()[0]
        assert isinstance(moved, ParallelBlock)
        self.assertEqual(["left-a"], [item.uuid for item in moved.branches[0].items])
        self.assertEqual(
            ["middle", "left-b"],
            [item.uuid for item in moved.branches[1].items],
        )
        self.assertTrue(self.canvas.move_current_parallel_branch(1))
        reordered = self.canvas.get_entries()[0]
        assert isinstance(reordered, ParallelBlock)
        self.assertEqual(
            ("left", "right", "middle"),
            tuple(branch.branch_id for branch in reordered.branches),
        )
        self.assertTrue(self.canvas.remove_current_parallel_branch())
        reduced = self.canvas.get_entries()[0]
        assert isinstance(reduced, ParallelBlock)
        self.assertEqual(2, len(reduced.branches))
        self.canvas.undo()
        self.assertEqual(3, len(self.canvas.get_entries()[0].branches))

    def test_parallel_execution_updates_branch_and_nested_action_state(self) -> None:
        parallel = _parallel()
        compiled = WorkflowCompiler().compile(
            WorkflowDocument.from_entries(
                workflow_id="parallel-workflow",
                name="Parallel",
                revision=1,
                entries=(parallel,),
            )
        )
        self.canvas.begin_execution(compiled)
        running = _item("left")
        running.status = SequenceItemStatus.RUNNING

        self.canvas.update_parallel_branch_state("parallel", "left-branch", "started")
        self.canvas.update_execution_step(0, running)

        rendered = self.canvas.get_entries()[0]
        assert isinstance(rendered, ParallelBlock)
        self.assertIs(
            SequenceItemStatus.RUNNING,
            rendered.branches[0].items[0].status,
        )
        self.assertEqual(
            "started",
            self.canvas._parallel_branch_states[("parallel", "left-branch")],  # noqa: SLF001
        )
        self.assertFalse(self.canvas._editing_enabled)  # noqa: SLF001
        self.canvas.finish_execution()
        self.assertFalse(self.canvas._parallel_branch_states)  # noqa: SLF001
        rendered = self.canvas.get_entries()[0]
        assert isinstance(rendered, ParallelBlock)
        self.assertIs(SequenceItemStatus.PENDING, rendered.branches[0].items[0].status)

    def test_finish_execution_clears_only_running_states_in_nested_entries(self) -> None:
        running = _item("running")
        succeeded = _item("succeeded")
        failed = _item("failed")
        nested = SubworkflowBlock(
            uuid="sub", name="Sub", items=[running, succeeded, failed],
        )
        loop = LoopBlock(uuid="loop", items=[nested], repeat_count=2)
        compiled = WorkflowCompiler().compile(WorkflowDocument.from_entries(
            workflow_id="cancel", name="Cancel", revision=1, entries=(loop,),
        ))
        self.canvas.begin_execution(compiled)
        for index, (item, status) in enumerate((
            (running, SequenceItemStatus.RUNNING),
            (succeeded, SequenceItemStatus.SUCCESS),
            (failed, SequenceItemStatus.FAILED),
        )):
            item.status = status
            self.canvas.update_execution_step(index, item)
        self.canvas.finish_execution()
        self.canvas.finish_execution()
        rendered = self.canvas.get_entries()[0]
        assert isinstance(rendered, LoopBlock)
        sub = rendered.items[0]
        assert isinstance(sub, SubworkflowBlock)
        self.assertEqual(
            [SequenceItemStatus.PENDING, SequenceItemStatus.SUCCESS, SequenceItemStatus.FAILED],
            [item.status for item in sub.items],
        )
        self.assertFalse(self.canvas._node_items["loop"].execution_pulse_active)

    def test_parallel_overview_paints_loop_body_and_footer_before_next_card(self) -> None:
        self.addCleanup(QApplication.setPalette, QApplication.palette())
        for theme in (DARK_COLORS, LIGHT_COLORS):
            QApplication.setPalette(build_palette(theme))
            for count in (1, 12):
                with self.subTest(window=theme.window, count=count):
                    block = _parallel()
                    loop = LoopBlock("inner", [_item(f"body-{i}") for i in range(count)], 2)
                    block.branches[1].items.insert(0, loop)
                    node = WorkflowNodeItem(block.uuid, block)
                    image = QImage(
                        round(node.node_width), round(node.node_height),
                        QImage.Format.Format_ARGB32_Premultiplied,
                    )
                    image.fill(QColor(theme.window))
                    with QPainter(image) as painter:
                        node.paint(painter, QStyleOptionGraphicsItem())
                    layout = node._loops["inner"]
                    control = control_flow_colors(ControlFlowKind.LOOP)
                    x = round(layout.center_x)
                    self.assertEqual(control.header, image.pixelColor(x, round(layout.top + 4)))
                    self.assertEqual(control.footer, image.pixelColor(x, round(layout.footer.top() + 4)))
                    last = layout.child_rect(count - 1)
                    self.assertEqual(canvas_colors().surface, image.pixelColor(x, round(last.top() + 5)))
                    # A long return curve must stay outside the final card.
                    for inset in (6, 12, 18):
                        self.assertEqual(
                            canvas_colors().surface,
                            image.pixelColor(round(last.right() - inset), round(last.bottom() - 7)),
                        )
                    after = node._lanes[1].rows[1]
                    self.assertGreater(after.top(), layout.footer.bottom())
                    self.assertEqual(canvas_colors().surface, image.pixelColor(x, round(after.top() + 5)))

    def test_short_parallel_branch_stays_connected_to_join_in_both_themes(self) -> None:
        self.addCleanup(QApplication.setPalette, QApplication.palette())
        x = round(PARALLEL_BRANCH_PADDING + PARALLEL_BRANCH_WIDTH / 2)
        y = round(PARALLEL_BODY_TOP + PARALLEL_ROW_HEIGHT + PARALLEL_CHILD_HEIGHT / 2)
        for theme in (DARK_COLORS, LIGHT_COLORS):
            QApplication.setPalette(build_palette(theme))
            for editing in (True, False):
                with self.subTest(window=theme.window, editing=editing):
                    block = _parallel()
                    block.branches[1].items.append(_item("extra"))
                    if editing:
                        block.branches.append(ParallelBranch("empty", []))
                    node = WorkflowNodeItem(block.uuid, block, editing_enabled=editing)
                    node.set_active_child_uuid("left")
                    image = QImage(
                        round(node.node_width), round(node.node_height),
                        QImage.Format.Format_ARGB32_Premultiplied,
                    )
                    image.fill(QColor(theme.window))
                    with QPainter(image) as painter:
                        node.paint(painter, QStyleOptionGraphicsItem())

                    # Only the spine should cross the unused space; the canvas
                    # must show through at both the old lane edge and its interior.
                    background = QColor(theme.window)
                    label_y = round(PARALLEL_BRANCH_TOP + PARALLEL_BRANCH_BAR_HEIGHT / 2)
                    self.assertEqual(background, image.pixelColor(int(PARALLEL_BRANCH_PADDING) + 4, label_y))
                    self.assertEqual(
                        control_flow_colors(ControlFlowKind.PARALLEL).header,
                        image.pixelColor(x, int(PARALLEL_BRANCH_TOP) + 3),
                    )
                    self.assertEqual(background, image.pixelColor(x + 10, y))
                    self.assertEqual(background, image.pixelColor(int(PARALLEL_BRANCH_PADDING), y))
                    self.assertGreater(_color_distance(image.pixelColor(x, y), background), 40)
                    card_y = round(PARALLEL_BODY_TOP + 8)
                    self.assertEqual(image.pixelColor(x, card_y), image.pixelColor(x + 10, card_y))
                    if editing:
                        hint_x = x + round(2 * (PARALLEL_BRANCH_WIDTH + PARALLEL_BRANCH_GAP))
                        hint_y = round(PARALLEL_BODY_TOP + PARALLEL_CHILD_HEIGHT / 2)
                        self.assertTrue(any(
                            image.pixelColor(hint_x, row) == background
                            for row in range(hint_y - 10, hint_y + 11)
                        ))

    def test_parallel_header_is_compact_centered_and_has_no_full_width_conflict_outline(self) -> None:
        self.addCleanup(QApplication.setPalette, QApplication.palette())
        QApplication.setPalette(_palette("#0f172a", "#111827", "#f1f5f9"))
        for count, has_conflict in ((2, False), (3, True), (8, False)):
            with self.subTest(branches=count, conflict=has_conflict):
                block = _parallel()
                block.branches.extend(ParallelBranch(str(i), []) for i in range(2, count))
                conflicts = {block.uuid: "左机械臂资源冲突"} if has_conflict else {}
                node = WorkflowNodeItem(block.uuid, block, conflict_hints=conflicts)
                image = QImage(
                    round(node.node_width), round(node.node_height),
                    QImage.Format.Format_ARGB32_Premultiplied,
                )
                image.fill(Qt.GlobalColor.transparent)
                with QPainter(image) as painter:
                    node.paint(painter, QStyleOptionGraphicsItem())
                y = round(PARALLEL_HEADER_HEIGHT / 2)
                occupied = [x for x in range(image.width()) if image.pixelColor(x, y).alpha()]
                self.assertAlmostEqual((min(occupied) + max(occupied)) / 2, node.node_width / 2, delta=1)
                self.assertLess(len(occupied), node.node_width / 2)
                self.assertTrue(node.contains(QPointF(node.node_width / 2, y)))
                self.assertFalse(node.contains(QPointF(16, y)))
                self.assertEqual(0, image.pixelColor(int(PARALLEL_BRANCH_PADDING), 1).alpha())
                if has_conflict:
                    self.assertIn("资源冲突", node.tooltip_at(QPointF(node.node_width / 2, y)))
                else:
                    self.assertIn("全部分支完成后汇合", node.toolTip())

    def test_parallel_branch_labels_fit_names_without_shrinking_drop_lanes(self) -> None:
        block = _parallel()
        long_name = "右臂从试管架上依次抓取并放入指定位置" * 3
        block.branches[1].name = long_name
        node = WorkflowNodeItem(
            block.uuid, block, parallel_branch_states={(block.uuid, "right-branch"): "started"},
        )
        center = PARALLEL_BRANCH_PADDING + PARALLEL_BRANCH_WIDTH / 2
        rect, label, _ = node._parallel_branch_label(0, block.branches[0])
        self.assertEqual("分支 1 · 等待", label)
        self.assertAlmostEqual(center, rect.center().x())
        self.assertLess(rect.width(), PARALLEL_BRANCH_WIDTH * 0.8)
        self.assertTrue(node.contains(rect.center()))
        self.assertIn("双击进入分支", node.tooltip_at(rect.center()))
        beside = QPointF(PARALLEL_BRANCH_PADDING + 4, rect.center().y())
        self.assertFalse(node.contains(beside))
        self.assertNotIn("双击进入分支", node.tooltip_at(beside))
        self.assertEqual(("left-branch", 0), node.parallel_drop_target(beside))

        rect, label, _ = node._parallel_branch_label(1, block.branches[1])
        self.assertAlmostEqual(center + PARALLEL_BRANCH_WIDTH + PARALLEL_BRANCH_GAP, rect.center().x())
        self.assertLess(rect.width(), PARALLEL_BRANCH_WIDTH)
        self.assertNotIn(long_name, label)
        self.assertTrue(label.endswith(" · 执行中"))
        self.assertIn(long_name, node.tooltip_at(rect.center()))

    def test_parallel_node_renders_in_light_dark_and_narrow_viewports(self) -> None:
        original = QApplication.palette()
        try:
            for window, base, text in (
                ("#f3f4f6", "#ffffff", "#111827"),
                ("#111827", "#1f2937", "#f9fafb"),
            ):
                palette = QPalette()
                palette.setColor(QPalette.ColorRole.Window, QColor(window))
                palette.setColor(QPalette.ColorRole.Base, QColor(base))
                palette.setColor(QPalette.ColorRole.Text, QColor(text))
                palette.setColor(QPalette.ColorRole.Mid, QColor("#64748b"))
                palette.setColor(QPalette.ColorRole.Highlight, QColor("#2563eb"))
                QApplication.setPalette(palette)
                self.canvas.resize(360, 640)
                self.canvas.render_entries((_parallel(),))
                QApplication.processEvents()
                node = self.canvas._node_items["parallel"]  # noqa: SLF001
                self.assertGreater(node.node_width, 400.0)
                self.assertGreater(node.node_height, 200.0)
                self.assertTrue(node.isVisible())
                self.assertGreater(self.canvas.scene.itemsBoundingRect().width(), 0)
        finally:
            QApplication.setPalette(original)
            QApplication.processEvents()

    def test_existing_cached_nodes_repaint_immediately_after_palette_change(self) -> None:
        original = QApplication.palette()
        try:
            light = _palette("#f1f5f9", "#ffffff", "#1e293b")
            dark = _palette("#0f172a", "#111827", "#f1f5f9")
            QApplication.setPalette(light)
            self.canvas.resize(900, 700)
            self.canvas.render_entries((_item("theme-refresh"),))
            self.canvas.show()
            QApplication.processEvents()

            node = self.canvas._node_items["theme-refresh"]  # noqa: SLF001
            sample_point = self.canvas.view.mapFromScene(
                node.scenePos() + QPointF(node.node_width - 18.0, 16.0)
            )
            before = self.canvas.view.viewport().grab().toImage().pixelColor(sample_point)

            QApplication.setPalette(dark)
            QApplication.processEvents()
            after = self.canvas.view.viewport().grab().toImage().pixelColor(sample_point)

            self.assertEqual(QColor("#ffffff"), before)
            self.assertEqual(QColor("#111827"), after)
        finally:
            QApplication.setPalette(original)
            self.canvas.close()
            QApplication.processEvents()

    def test_canvas_uses_lightweight_items_and_versioned_document(self) -> None:
        self.canvas.render_entries((_item("first"),))

        document = self.canvas.document(
            workflow_id="workflow",
            name="Workflow",
            revision=2,
        )

        self.assertEqual(
            ("first",),
            tuple(node.node_id for node in document.root.children),
        )
        self.assertFalse(
            any(isinstance(item, QGraphicsProxyWidget) for item in self.canvas.scene.items())
        )

    def test_canvas_follows_light_and_dark_system_palettes(self) -> None:
        original = QApplication.palette()
        try:
            for window, base, text in (
                ("#f3f4f6", "#ffffff", "#111827"),
                ("#111827", "#1f2937", "#f9fafb"),
            ):
                palette = QPalette()
                palette.setColor(QPalette.ColorRole.Window, QColor(window))
                palette.setColor(QPalette.ColorRole.Base, QColor(base))
                palette.setColor(QPalette.ColorRole.Text, QColor(text))
                palette.setColor(
                    QPalette.ColorRole.PlaceholderText,
                    QColor("#6b7280"),
                )
                palette.setColor(QPalette.ColorRole.Mid, QColor("#64748b"))
                palette.setColor(QPalette.ColorRole.Highlight, QColor("#2563eb"))
                QApplication.setPalette(palette)
                QApplication.processEvents()
                self.canvas.render_entries((_item("palette-node"),))

                self.assertEqual(
                    QColor(window),
                    self.canvas.scene.backgroundBrush().color(),
                )
        finally:
            QApplication.setPalette(original)
            QApplication.processEvents()

    def test_control_flow_nodes_have_distinct_theme_aware_visual_semantics(self) -> None:
        light = _palette("#f3f4f6", "#ffffff", "#111827")
        dark = _palette("#111827", "#1f2937", "#f9fafb")

        light_loop = control_flow_colors(ControlFlowKind.LOOP, light)
        dark_loop = control_flow_colors(ControlFlowKind.LOOP, dark)
        light_parallel = control_flow_colors(ControlFlowKind.PARALLEL, light)

        self.assertNotEqual(light_loop.header, dark_loop.header)
        self.assertNotEqual(light_loop.accent, light_parallel.accent)
        self.assertGreater(light_loop.header.lightnessF(), 0.75)
        self.assertLess(dark_loop.header.lightnessF(), 0.35)

    def test_offscreen_size_matrix_preserves_accessible_canvas_controls(self) -> None:
        self.canvas.render_entries(tuple(_item(f"node-{index}") for index in range(20)))

        for width, height in ((360, 640), (720, 1280), (1280, 720)):
            self.canvas.resize(width, height)
            QApplication.processEvents()
            self.assertEqual("任务工作流画布", self.canvas.view.accessibleName())
            self.assertTrue(self.canvas.view.accessibleDescription())
            self.assertGreater(self.canvas.scene.itemsBoundingRect().height(), 0)

    def test_ctrl_left_drag_pans_while_plain_left_drag_does_not(self) -> None:
        self.canvas.render_entries(tuple(_item(f"node-{index}") for index in range(20)))
        self.canvas.resize(420, 360)
        QApplication.processEvents()
        scrollbar = self.canvas.view.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum() // 2)
        initial_value = scrollbar.value()
        viewport = self.canvas.view.viewport()
        start = next(
            QPoint(x, y)
            for x in range(8, max(9, viewport.width()), 12)
            for y in range(8, max(9, viewport.height()), 12)
            if self.canvas.view.itemAt(QPoint(x, y)) is None
        )

        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(viewport, start + QPoint(0, 48), delay=20)
        QTest.mouseRelease(
            viewport,
            Qt.MouseButton.LeftButton,
            pos=start + QPoint(0, 48),
        )

        self.assertEqual(initial_value, scrollbar.value())

        QTest.mousePress(
            viewport,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.ControlModifier,
            start,
        )
        QTest.mouseMove(viewport, start + QPoint(0, 48), delay=20)
        QTest.mouseRelease(
            viewport,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.ControlModifier,
            start + QPoint(0, 48),
        )

        self.assertLess(scrollbar.value(), initial_value)

    def test_left_click_selects_and_shift_left_click_adds_selection(self) -> None:
        self.canvas.resize(620, 700)
        self.canvas.render_entries((_item("first"), _item("second"), _item("third")))
        QApplication.processEvents()
        nodes = [
            self.canvas._node_items[node_id]  # noqa: SLF001
            for node_id in ("first", "second", "third")
        ]
        positions = [
            self.canvas.view.mapFromScene(node.sceneBoundingRect().center()) for node in nodes
        ]
        initial_item_ids = [id(node) for node in nodes]
        initial_positions = [node.scenePos() for node in nodes]
        initial_scene_rect = self.canvas.scene.sceneRect()
        initial_scroll = self.canvas.view.verticalScrollBar().value()

        QTest.mouseClick(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=positions[0],
        )
        QTest.mouseClick(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.ShiftModifier,
            positions[1],
        )

        self.assertEqual([0, 1], self.canvas.selected_entry_rows())
        self.assertEqual(
            initial_item_ids,
            [
                id(self.canvas._node_items[node_id])
                for node_id in (  # noqa: SLF001
                    "first",
                    "second",
                    "third",
                )
            ],
        )
        self.assertEqual(
            initial_positions,
            [
                self.canvas._node_items[node_id].scenePos()  # noqa: SLF001
                for node_id in ("first", "second", "third")
            ],
        )
        self.assertEqual(initial_scene_rect, self.canvas.scene.sceneRect())
        self.assertEqual(initial_scroll, self.canvas.view.verticalScrollBar().value())

        QTest.mouseClick(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=positions[1],
        )
        self.assertEqual([1], self.canvas.selected_entry_rows())
        QTest.mouseClick(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.ShiftModifier,
            positions[0],
        )
        self.assertEqual([0, 1], self.canvas.selected_entry_rows())
        QTest.mouseClick(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=positions[0],
        )
        self.assertEqual([0], self.canvas.selected_entry_rows())
        self.assertEqual(initial_scene_rect, self.canvas.scene.sceneRect())
        self.assertEqual(initial_scroll, self.canvas.view.verticalScrollBar().value())

    def test_double_left_click_requests_node_editing(self) -> None:
        self.canvas.resize(620, 500)
        self.canvas.render_entries((_item("first"),))
        QApplication.processEvents()
        edit_requests: list[str] = []
        self.canvas.edit_requested.connect(lambda: edit_requests.append("edit"))
        node = self.canvas._node_items["first"]  # noqa: SLF001
        position = self.canvas.view.mapFromScene(node.sceneBoundingRect().center())

        QTest.mouseDClick(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=position,
        )

        self.assertEqual(["edit"], edit_requests)

    def test_left_drag_reorders_node_and_undo_restores_order(self) -> None:
        self.canvas.resize(620, 700)
        self.canvas.show()
        self.canvas.render_entries((_item("first"), _item("second"), _item("third")))
        QApplication.processEvents()
        first = self.canvas._node_items["first"]  # noqa: SLF001
        third = self.canvas._node_items["third"]  # noqa: SLF001
        start = self.canvas.view.mapFromScene(first.sceneBoundingRect().center())
        target = self.canvas.view.mapFromScene(
            third.sceneBoundingRect().center() + QPointF(0.0, 60.0)
        )

        QTest.mousePress(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=start,
        )
        QTest.mouseMove(self.canvas.view.viewport(), target, delay=20)
        QTest.mouseRelease(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=target,
        )
        QApplication.processEvents()

        self.assertEqual(
            ("second", "third", "first"),
            tuple(entry.uuid for entry in self.canvas.get_entries()),
        )
        self.assertEqual([2], self.canvas.selected_entry_rows())
        self.canvas.undo()
        self.assertEqual(
            ("first", "second", "third"),
            tuple(entry.uuid for entry in self.canvas.get_entries()),
        )

    def test_node_drag_uses_preview_and_pulsing_insertion_target(self) -> None:
        self.canvas.resize(620, 700)
        self.canvas.show()
        self.canvas.render_entries((_item("first"), _item("second"), _item("third")))
        QApplication.processEvents()
        first = self.canvas._node_items["first"]  # noqa: SLF001
        original_position = QPointF(first.scenePos())
        insertion = self.canvas._insertion_items[-1]  # noqa: SLF001
        insertion_center = insertion.scenePos() + QPointF(22.0, 22.0)
        start = self.canvas.view.mapFromScene(first.sceneBoundingRect().center())
        target = self.canvas.view.mapFromScene(insertion_center)

        QTest.mousePress(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=start,
        )
        QTest.mouseMove(self.canvas.view.viewport(), target, delay=20)
        QApplication.processEvents()

        preview = first.drag_preview
        self.assertIsInstance(preview, NodeDragPreviewItem)
        assert preview is not None
        self.assertEqual(
            (
                round(NODE_WIDTH * DRAG_CARD_RELATIVE_SCALE),
                round(NODE_HEIGHT * DRAG_CARD_RELATIVE_SCALE),
            ),
            (preview.pixmap().width(), preview.pixmap().height()),
        )
        self.assertEqual(DRAG_CARD_OPACITY, preview.opacity())
        self.assertIs(self.canvas.scene, preview.scene())
        self.assertEqual(original_position, first.scenePos())
        self.assertLess(first.opacity(), 0.5)
        self.assertAlmostEqual(
            insertion_center.y(),
            preview.sceneBoundingRect().center().y(),
            delta=2.0,
        )
        self.assertTrue(insertion.is_drop_target_active)
        self.assertTrue(insertion.is_pulsing)
        self.assertEqual("移动到第 3 位", insertion.target_label)
        self.assertEqual(
            1,
            sum(
                item.is_drop_target_active
                for item in self.canvas._insertion_items  # noqa: SLF001
            ),
        )

        QTest.mouseRelease(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=target,
        )
        QApplication.processEvents()

        self.assertEqual(
            ("second", "third", "first"),
            tuple(entry.uuid for entry in self.canvas.get_entries()),
        )
        self.assertFalse(
            any(
                item.is_drop_target_active
                for item in self.canvas._insertion_items  # noqa: SLF001
            )
        )

    def test_node_drag_cancel_restores_stationary_node_and_clears_target(self) -> None:
        self.canvas.resize(620, 700)
        self.canvas.render_entries((_item("first"), _item("second")))
        QApplication.processEvents()
        first = self.canvas._node_items["first"]  # noqa: SLF001
        original_position = QPointF(first.scenePos())
        insertion = self.canvas._insertion_items[-1]  # noqa: SLF001
        start = self.canvas.view.mapFromScene(first.sceneBoundingRect().center())
        target = self.canvas.view.mapFromScene(insertion.scenePos() + QPointF(22.0, 22.0))

        QTest.mousePress(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=start,
        )
        QTest.mouseMove(self.canvas.view.viewport(), target, delay=20)
        QApplication.processEvents()
        self.assertTrue(first.is_dragging)
        self.assertIsNotNone(first.drag_preview)

        QApplication.sendEvent(
            self.canvas.view,
            QEvent(QEvent.Type.WindowDeactivate),
        )
        QApplication.processEvents()

        self.assertFalse(first.is_dragging)
        self.assertIsNone(first.drag_preview)
        self.assertEqual(original_position, first.scenePos())
        self.assertEqual(1.0, first.opacity())
        self.assertEqual(
            ("first", "second"),
            tuple(entry.uuid for entry in self.canvas.get_entries()),
        )
        self.assertFalse(
            any(
                item.is_drop_target_active
                for item in self.canvas._insertion_items  # noqa: SLF001
            )
        )
        QTest.mouseRelease(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=target,
        )

    def test_node_drag_only_activates_an_insertion_target_when_pointer_is_nearby(
        self,
    ) -> None:
        self.canvas.render_entries((_item("first"), _item("second")))
        first = self.canvas._node_items["first"]  # noqa: SLF001
        insertion = self.canvas._insertion_items[-1]  # noqa: SLF001
        center = insertion.scenePos() + QPointF(22.0, 22.0)

        first.drag_position_changed.emit(
            first.node_id,
            center.x() + 10_000.0,
            center.y(),
        )

        self.assertFalse(
            any(
                item.is_drop_target_active
                for item in self.canvas._insertion_items  # noqa: SLF001
            )
        )
        first.drag_ended.emit(first.node_id, False)

    def test_node_drag_release_away_from_insertions_keeps_original_order(self) -> None:
        self.canvas.resize(620, 700)
        self.canvas.render_entries((_item("first"), _item("second"), _item("third")))
        QApplication.processEvents()
        first = self.canvas._node_items["first"]  # noqa: SLF001
        insertion = self.canvas._insertion_items[-1]  # noqa: SLF001
        start = self.canvas.view.mapFromScene(first.sceneBoundingRect().center())
        insertion_center = insertion.scenePos() + QPointF(22.0, 22.0)
        target = self.canvas.view.mapFromScene(
            QPointF(insertion_center.x() - 200.0, insertion_center.y())
        )

        QTest.mousePress(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=start,
        )
        QTest.mouseMove(self.canvas.view.viewport(), target, delay=20)
        QApplication.processEvents()
        self.assertTrue(first.is_dragging)
        self.assertFalse(
            any(
                item.is_drop_target_active
                for item in self.canvas._insertion_items  # noqa: SLF001
            )
        )

        QTest.mouseRelease(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=target,
        )
        QApplication.processEvents()

        self.assertEqual(
            ("first", "second", "third"),
            tuple(entry.uuid for entry in self.canvas.get_entries()),
        )

    def test_node_drag_lost_mouse_grab_clears_all_transient_feedback(self) -> None:
        self.canvas.resize(620, 700)
        self.canvas.render_entries((_item("first"), _item("second")))
        QApplication.processEvents()
        first = self.canvas._node_items["first"]  # noqa: SLF001
        insertion = self.canvas._insertion_items[-1]  # noqa: SLF001
        start = self.canvas.view.mapFromScene(first.sceneBoundingRect().center())
        target = self.canvas.view.mapFromScene(insertion.scenePos() + QPointF(22.0, 22.0))

        QTest.mousePress(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=start,
        )
        QTest.mouseMove(self.canvas.view.viewport(), target, delay=20)
        QApplication.processEvents()
        self.assertTrue(first.is_dragging)

        first.ungrabMouse()
        QApplication.processEvents()

        self.assertFalse(first.is_dragging)
        self.assertIsNone(first.drag_preview)
        self.assertEqual(1.0, first.opacity())
        self.assertFalse(insertion.is_drop_target_active)
        self.assertFalse(insertion.is_pulsing)

        QTest.mouseRelease(
            self.canvas.view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=target,
        )

    def test_external_drag_highlights_nearest_target_and_clears_on_leave(self) -> None:
        self.canvas.render_entries((_item("first"), _item("second")))
        insertion = self.canvas._insertion_items[1]  # noqa: SLF001
        scene_position = insertion.scenePos() + QPointF(22.0, 22.0)

        self.canvas.view.external_action_drag_moved.emit(
            scene_position.x(),
            scene_position.y(),
        )

        self.assertTrue(insertion.is_drop_target_active)
        self.assertTrue(insertion.is_pulsing)
        self.assertEqual("插入到第 2 位", insertion.target_label)

        self.canvas.view.external_drag_finished.emit()

        self.assertFalse(insertion.is_drop_target_active)
        self.assertFalse(insertion.is_pulsing)
        self.assertEqual("", insertion.target_label)

        self.canvas.view.external_action_drag_moved.emit(
            scene_position.x(),
            scene_position.y() + 10_000.0,
        )

        self.assertFalse(
            any(
                item.is_drop_target_active
                for item in self.canvas._insertion_items  # noqa: SLF001
            )
        )

        self.canvas.view.external_action_drag_moved.emit(
            scene_position.x() + 10_000.0,
            scene_position.y(),
        )

        self.assertFalse(
            any(
                item.is_drop_target_active
                for item in self.canvas._insertion_items  # noqa: SLF001
            )
        )

    def test_native_action_drag_events_activate_the_nearest_insertion_pulse(self) -> None:
        self.canvas.resize(620, 700)
        self.canvas.render_entries((_item("first"),))
        self.canvas.show()
        QApplication.processEvents()
        insertion = self.canvas._insertion_items[0]  # noqa: SLF001
        target = self.canvas.view.mapFromScene(
            insertion.scenePos() + QPointF(22.0, 22.0)
        )
        mime = QMimeData()
        mime.setData("application/x-action", b"{}")
        enter_event = QDragEnterEvent(
            target,
            Qt.DropAction.CopyAction,
            mime,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        move_event = QDragMoveEvent(
            target,
            Qt.DropAction.CopyAction,
            mime,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )

        self.canvas.view.dragEnterEvent(enter_event)
        self.canvas.view.dragMoveEvent(move_event)

        self.assertTrue(enter_event.isAccepted())
        self.assertTrue(move_event.isAccepted())
        self.assertTrue(insertion.is_drop_target_active)
        self.assertTrue(insertion.is_pulsing)
        self.assertEqual("插入到第 1 位", insertion.target_label)

    def test_external_action_drop_commits_to_the_highlighted_top_level_target(
        self,
    ) -> None:
        loop = LoopBlock(
            uuid="loop",
            items=[_item("child")],
            repeat_count=2,
        )
        self.canvas.render_entries((loop,))
        insertion = self.canvas._insertion_items[0]  # noqa: SLF001
        marker = insertion.scenePos() + QPointF(22.0, 22.0)

        self.canvas.view.external_action_drag_moved.emit(marker.x(), marker.y())
        self.assertTrue(insertion.is_drop_target_active)
        self.canvas.view.action_dropped.emit(
            _action("top-level"),
            marker.x(),
            marker.y(),
        )

        entries = self.canvas.get_entries()
        self.assertEqual(2, len(entries))
        self.assertIsInstance(entries[0], SequenceItem)
        assert isinstance(entries[0], SequenceItem)
        self.assertEqual("top-level", entries[0].definition.id)
        self.assertIsInstance(entries[1], LoopBlock)
        assert isinstance(entries[1], LoopBlock)
        self.assertEqual(["child"], [item.uuid for item in entries[1].items])

        self.canvas.render_entries((loop,))
        node = self.canvas._node_items["loop"]  # noqa: SLF001
        deep_inside_loop = node.mapToScene(
            QPointF(
                node.node_width / 2.0,
                LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP + 10.0,
            )
        )
        self.canvas.view.external_action_drag_moved.emit(
            deep_inside_loop.x(),
            deep_inside_loop.y(),
        )
        self.assertFalse(
            any(
                item.is_drop_target_active
                for item in self.canvas._insertion_items  # noqa: SLF001
            )
        )
        self.assertEqual(InsertionTarget(0, "loop"), self.canvas._drop_target)
        self.assertTrue(node.is_loop_drop_pulsing)
        self.canvas.view.action_dropped.emit(
            _action("loop-child"),
            deep_inside_loop.x(),
            deep_inside_loop.y(),
        )
        entries = self.canvas.get_entries()
        self.assertEqual(1, len(entries))
        self.assertIsInstance(entries[0], LoopBlock)
        assert isinstance(entries[0], LoopBlock)
        self.assertEqual(
            ["loop-child", "child"],
            [item.definition.id for item in entries[0].items],
        )

    def test_external_saved_task_pulses_and_inserts_at_loop_target(self) -> None:
        loop = LoopBlock(
            uuid="loop",
            items=[_item("existing-child")],
            repeat_count=2,
        )
        self.canvas.render_entries((loop,))
        node = self.canvas._node_items["loop"]  # noqa: SLF001
        target = node.mapToScene(
            QPointF(
                node.node_width / 2.0,
                LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP + 10.0,
            )
        )
        requests: list[tuple[str, str, int]] = []
        self.canvas.insert_subworkflow_in_loop_requested.connect(
            lambda task_name, loop_uuid, child_index: requests.append(
                (task_name, loop_uuid, child_index)
            )
        )

        self.canvas.view.external_task_drag_moved.emit(target.x(), target.y())

        self.assertEqual(InsertionTarget(0, "loop"), self.canvas._drop_target)
        self.assertTrue(node.is_loop_drop_pulsing)

        self.canvas.view.task_dropped.emit("saved-task", target.x(), target.y())

        self.assertEqual([("saved-task", "loop", 0)], requests)
        inserted = SubworkflowBlock(
            uuid="saved-task-instance",
            name="saved-task",
            items=[_item("nested-action")],
        )
        self.assertTrue(self.canvas.insert_subworkflow_into_loop("loop", 0, inserted))
        entries = self.canvas.get_entries()
        self.assertEqual(1, len(entries))
        assert isinstance(entries[0], LoopBlock)
        self.assertEqual(
            ("saved-task-instance", "existing-child"),
            tuple(item.uuid for item in entries[0].items),
        )
        self.assertIsInstance(entries[0].items[0], SubworkflowBlock)

    def test_insertion_target_release_outside_circle_does_not_insert(self) -> None:
        scene = QGraphicsScene()
        scene.setSceneRect(-250.0, -80.0, 500.0, 160.0)
        insertion = InsertionItem(3)
        insertion.setPos(-22.0, -22.0)
        scene.addItem(insertion)
        view = QGraphicsView(scene)
        view.resize(600, 220)
        view.show()
        QApplication.processEvents()
        insertions: list[int] = []
        insertion.insert_requested.connect(insertions.append)
        press = view.mapFromScene(QPointF(0.0, 0.0))
        release = view.mapFromScene(QPointF(120.0, 0.0))

        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=press)
        QTest.mouseMove(view.viewport(), release, delay=20)
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=release)
        QApplication.processEvents()

        self.assertEqual([], insertions)
        view.close()
        view.deleteLater()

    def test_plain_wheel_scrolls_and_ctrl_wheel_zooms(self) -> None:
        self.canvas.resize(420, 360)
        self.canvas.view.setFixedHeight(220)
        self.canvas.render_entries(tuple(_item(f"node-{index}") for index in range(20)))
        QApplication.processEvents()
        scrollbar = self.canvas.view.verticalScrollBar()
        self.assertGreater(scrollbar.maximum(), 0)
        scrollbar.setValue(scrollbar.maximum() // 2)
        initial_scroll = scrollbar.value()
        initial_scale = self.canvas.view.transform().m11()

        self.canvas.view.wheelEvent(_wheel_event(self.canvas, -120, Qt.KeyboardModifier.NoModifier))
        self.assertGreater(scrollbar.value(), initial_scroll)
        self.assertEqual(initial_scale, self.canvas.view.transform().m11())

        self.canvas.view.wheelEvent(
            _wheel_event(
                self.canvas,
                120,
                Qt.KeyboardModifier.ControlModifier,
            )
        )
        self.assertGreater(self.canvas.view.transform().m11(), initial_scale)

    def _right_click_menu(self, position: QPoint) -> QMenu:
        viewport = self.canvas.view.viewport()
        menus: list[QMenu] = []

        class RecordingMenu(RoundedMenu):
            def exec(self, *args: object) -> None:
                menus.append(self)

        with patch("src.gui.views.workflow_canvas.widget.RoundedMenu", RecordingMenu):
            QTest.mouseClick(viewport, Qt.MouseButton.RightButton, pos=position)
            if not menus:
                # Offscreen Qt does not synthesize the platform's context-menu event.
                QApplication.sendEvent(viewport, QContextMenuEvent(
                    QContextMenuEvent.Reason.Mouse, position, viewport.mapToGlobal(position),
                ))
        self.assertEqual(1, len(menus))
        return menus[0]

    def _branch_point(self, column: int, row: int) -> QPoint:
        node = self.canvas._node_items["parallel"]
        x = PARALLEL_BRANCH_PADDING + PARALLEL_BRANCH_WIDTH / 2
        x += column * (PARALLEL_BRANCH_WIDTH + PARALLEL_BRANCH_GAP)
        y = PARALLEL_BODY_TOP + row * PARALLEL_ROW_HEIGHT + PARALLEL_CHILD_HEIGHT / 2
        return self.canvas.view.mapFromScene(node.mapToScene(QPointF(x, y)))

    def _branch_menu(self, column: int, row: int) -> dict[str, QAction]:
        menu = self._right_click_menu(self._branch_point(column, row))
        return {a.text(): a for a in menu.actions()}

    def _branch_badge_menu(
        self, column: int, *, root: str = "parallel", uid: str = "parallel",
    ) -> dict[str, QAction]:
        node = self.canvas._node_items[root]
        layout = node._parallels[uid]
        branch = layout.entry.branches[column]
        badge, _, _ = node._parallel_branch_label(column, branch, layout)
        point = node.mapToScene(badge.center())
        self.canvas.view.centerOn(point)
        QApplication.processEvents()
        menu = self._right_click_menu(self.canvas.view.mapFromScene(point))
        return {a.text(): a for a in menu.actions() if not a.isSeparator()}

    def _click_fold_arrow(self, node_id: str) -> None:
        node = self.canvas._node_items[node_id]
        view = self.canvas.view
        point = node.mapToScene(node.fold_toggle_rect().center())
        view.centerOn(point)
        QApplication.processEvents()
        position = view.mapFromScene(point)
        self.assertIs(node, view.itemAt(position))
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=position)
        QApplication.processEvents()

    def _header_menu(self, node_id: str) -> dict[str, QAction]:
        node = self.canvas._node_items[node_id]
        point = node.mapToScene(node._header_rect().center())
        self.canvas.view.centerOn(point)
        QApplication.processEvents()
        menu = self._right_click_menu(self.canvas.view.mapFromScene(point))
        return {action.text(): action for action in menu.actions() if not action.isSeparator()}

    def test_folding_reflows_the_canvas_without_changing_the_document_or_history(self) -> None:
        entries = [LoopBlock("loop", [_item("a"), _item("b")], 3), _parallel(), _item("tail")]
        self.canvas.resize(760, 860)
        self.canvas.render_entries(entries)
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        changes = []
        self.canvas.sequence_changed.connect(lambda: changes.append(True))
        original = self.canvas.document(workflow_id="fold", name="Fold", revision=1)
        tail = self.canvas._node_items["tail"]
        original_y = tail.scenePos().y()
        expected_y = original_y
        for name, height, child_point in (
            ("loop", LOOP_HEADER_HEIGHT, QPointF(LOOP_NODE_WIDTH / 2, LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP + 8)),
            ("parallel", PARALLEL_HEADER_HEIGHT, QPointF(PARALLEL_BRANCH_WIDTH / 2, PARALLEL_BODY_TOP + 8)),
        ):
            node = self.canvas._node_items[name]
            self.assertNotEqual(name, node.item_uuid_at(child_point))
            self.assertIn("折叠", node.tooltip_at(node.fold_toggle_rect().center()))
            expected_y -= node.node_height - height
            self._click_fold_arrow(name)
            self.assertTrue(node.collapsed)
            self.assertEqual(height, node.node_height)
            self.assertEqual(expected_y, tail.scenePos().y())
            self.assertFalse(node.contains(child_point))
            self.assertIsNone(node.context_item_uuid_at(child_point))
            self.assertIsNone(node.loop_drop_target(child_point))
            self.assertIsNone(node.parallel_drop_target(child_point))
            self.assertIn("展开", node.tooltip_at(node.fold_toggle_rect().center()))
            folded = self.canvas.document(workflow_id="fold", name="Fold", revision=1)
            self.assertEqual(original.to_dict(), folded.to_dict())
        self.assertFalse(self.canvas.toggle_container("tail"))
        self._header_menu("loop")["展开"].trigger()
        self.assertTrue(self.canvas._node_items["parallel"].collapsed)
        self._header_menu("parallel")["展开"].trigger()
        self.assertEqual(original_y, tail.scenePos().y())
        self.assertEqual(entries, self.canvas.get_entries())
        self.assertEqual([], changes)
        self.assertEqual(0, self.canvas._undo_stack.count())

    def test_folding_deselects_hidden_child_and_unwrapping_is_a_separate_undoable_edit(self) -> None:
        self.canvas.resize(760, 840)
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        for block, label, children in (
            (_parallel(), "解除并行（转为串行）", [_item("left"), _item("right")]),
            (LoopBlock("loop", [_item("first")], 5), "解除循环（保留内部节点）", [_item("first")]),
        ):
            self.canvas.render_entries([block])
            self.canvas._on_node_focused(block.uuid, children[0].uuid, False)
            self._click_fold_arrow(block.uuid)
            self.assertIsNone(self.canvas.current_entry())
            self.assertFalse(self.canvas.delete_selected())
            menu = self._header_menu(block.uuid)
            self.assertIn("展开", menu)
            self.assertNotIn("折叠", menu)
            menu[label].trigger()
            self.assertEqual(children, self.canvas.get_entries())
            self.assertEqual(label, self.canvas._undo_stack.undoText())
            self.canvas.undo()
            self.assertEqual([block], self.canvas.get_entries())
            self.assertTrue(self.canvas._node_items[block.uuid].collapsed)
            self._click_fold_arrow(block.uuid)
            self.canvas.redo()
            self.assertEqual(children, self.canvas.get_entries())

    def test_nested_folds_follow_their_own_node_across_scope_and_sibling_edits(self) -> None:
        block = _parallel()
        loop = LoopBlock("inner", [_item("inner-step")], 4)
        block.branches[0].items.append(loop)
        self.canvas.render_entries([block])
        self.assertTrue(self.canvas.enter_parallel_branch("parallel", "left-branch"))
        self.assertTrue(self.canvas.toggle_container("inner"))
        self.canvas.insert_entry(_item("before"), 0)
        self.assertTrue(self.canvas._node_items["inner"].collapsed)
        self.canvas.leave_scope()
        self.assertFalse(self.canvas._node_items["parallel"].collapsed)
        node = self.canvas._node_items["parallel"]
        self.assertIn("展开", node.tooltip_at(node.fold_toggle_rect("inner").center()))
        self.assertTrue(self.canvas.toggle_container("inner"))
        self.assertIn("折叠", node.tooltip_at(node.fold_toggle_rect("inner").center()))
        self.assertFalse(node.collapsed)
        self.assertTrue(self.canvas.enter_parallel_branch("parallel", "left-branch"))
        self.assertFalse(self.canvas._node_items["inner"].collapsed)
        self.assertEqual([_item("before"), _item("left"), loop], self.canvas.current_scope_entries())

    def test_branch_loop_arrow_reflows_siblings_without_saving_or_selecting_hidden_content(self) -> None:
        block = _parallel()
        block.branches[1].items.insert(0, LoopBlock("inner", [_item("body")], 2))
        self.canvas.resize(760, 920)
        self.canvas.render_entries([block, _item("tail")])
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        QApplication.processEvents()
        node = self.canvas._node_items["parallel"]
        view = self.canvas.view
        before = self.canvas.document(workflow_id="fold", name="Fold", revision=1)
        tail_y = self.canvas._node_items["tail"].scenePos().y()
        point = node.mapToScene(node._loops["inner"].child_rect(0).center())
        view.centerOn(point)
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.mapFromScene(point))
        self.assertEqual("body", self.canvas.current_entry().uuid)
        arrow = node.mapToScene(node.fold_toggle_rect("inner").center())
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.mapFromScene(arrow))
        self.assertIsNone(self.canvas.current_entry())
        self.assertFalse(self.canvas.delete_selected())
        self.assertFalse(node.collapsed)
        self.assertTrue(node._loops["inner"].collapsed)
        self.assertLess(self.canvas._node_items["tail"].scenePos().y(), tail_y)
        self.assertEqual("right", node.item_uuid_at(node._lanes[1].rows[1].center()))
        self.assertTrue(self.canvas.toggle_container("parallel"))
        self.assertFalse(self.canvas.toggle_container("inner"))
        for toggle_id in ("parallel", "inner"):
            after = self.canvas.document(workflow_id="fold", name="Fold", revision=1)
            self.assertEqual(before.to_dict(), after.to_dict())
            self.assertTrue(self.canvas.toggle_container(toggle_id))
        self.assertEqual(self.canvas._node_items["tail"].scenePos().y(), tail_y)
        self.assertEqual(0, self.canvas._undo_stack.count())

    def test_branch_loop_child_menu_moves_only_the_inner_action(self) -> None:
        block = _parallel()
        block.branches[1].items.insert(0, LoopBlock("inner", [_item("a"), _item("b")], 2))
        self.canvas.resize(760, 920)
        self.canvas.render_entries([block])
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        QApplication.processEvents()
        node = self.canvas._node_items["parallel"]
        point = node.mapToScene(node._loops["inner"].child_rect(1).center())
        self.canvas.view.centerOn(point)
        menu = self._right_click_menu(self.canvas.view.mapFromScene(point))
        actions = {action.text(): action for action in menu.actions()}
        self.assertNotIn("新增并行分支", actions)
        self.assertNotIn("节点移至左侧分支", actions)
        self.assertFalse(actions["下移"].isEnabled())
        actions["上移"].trigger()
        self.assertEqual("b", self.canvas.current_entry().uuid)
        loop, sibling = self.canvas.get_entries()[0].branches[1].items
        self.assertEqual([_item("b"), _item("a")], loop.items)
        self.assertEqual(_item("right"), sibling)
        self.assertTrue(self.canvas.delete_selected())
        self.assertEqual([_item("a")], self.canvas.get_entries()[0].branches[1].items[0].items)
        self.canvas.undo()
        self.canvas.undo()
        self.assertEqual([block], self.canvas.get_entries())

    def test_loop_fork_menus_target_the_fork_and_its_selected_branch(self) -> None:
        block = _parallel()
        block.branches[1].items.append(_item("extra"))
        outer = LoopBlock("outer", [block], 2)
        self.canvas.resize(800, 920)
        self.canvas.render_entries([outer])
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        QApplication.processEvents()
        node = self.canvas._node_items["outer"]
        view = self.canvas.view
        header = node.mapToScene(node._parallels["parallel"].header.center())
        menu = self._right_click_menu(view.mapFromScene(header))
        actions = {action.text(): action for action in menu.actions()}
        self.assertIn("新增并行分支", actions)
        self.assertNotIn("修改循环次数", actions)
        actions["折叠"].trigger()
        self.assertFalse(node.collapsed)
        self.assertTrue(node._parallels["parallel"].collapsed)
        arrow = node.mapToScene(node.fold_toggle_rect("parallel").center())
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.mapFromScene(arrow))
        self.assertFalse(node._parallels["parallel"].collapsed)

        child = node.mapToScene(node._parallels["parallel"].lanes[1].rows[1].center())
        menu = self._right_click_menu(view.mapFromScene(child))
        actions = {action.text(): action for action in menu.actions()}
        self.assertIn("节点移至左侧分支", actions)
        self.assertNotIn("解除并行（转为串行）", actions)
        self.assertTrue(actions["上移"].isEnabled())
        actions["上移"].trigger()
        left, right = self.canvas.get_entries()[0].items[0].branches
        self.assertEqual([_item("left")], left.items)
        self.assertEqual([_item("extra"), _item("right")], right.items)
        self.canvas.undo()
        self.assertEqual([outer], self.canvas.get_entries())

    def test_running_fork_in_loop_keeps_branch_state_when_folded(self) -> None:
        self.canvas.render_entries([LoopBlock("outer", [_parallel()], 2), _item("tail")])
        doc = self.canvas.document(workflow_id="run", name="Run", revision=1)
        self.canvas.begin_execution(WorkflowCompiler().compile(doc))
        self.assertTrue(self.canvas.toggle_container("parallel"))
        self.canvas.update_loop_progress("outer", 2)
        self.canvas.update_parallel_branch_state("parallel", "right-branch", "started")
        node = self.canvas._node_items["outer"]
        self.assertFalse(node.collapsed)
        self.assertTrue(node._parallels["parallel"].collapsed)
        self.assertIsNone(node.visible_path("right"))
        self.assertEqual(2, node._loops["outer"].loop.current_iteration)
        self.assertTrue(self.canvas.toggle_container("parallel"))
        layout = node._parallels["parallel"]
        _, label, _ = node._parallel_branch_label(1, layout.entry.branches[1], layout)
        self.assertIn("执行中", label)
        point = layout.lanes[1].rows[0].center()
        self.assertEqual("right", node.item_uuid_at(point))
        self.assertIsNone(node.drop_target_at(point))
        self.canvas.finish_execution()

    def test_branch_loop_progress_and_read_only_context_menu_survive_folding(self) -> None:
        block = _parallel()
        block.branches[0].items = [LoopBlock("inner", [_item("body")], 3)]
        self.canvas.resize(760, 900)
        self.canvas.render_entries([block])
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        doc = self.canvas.document(workflow_id="run", name="Run", revision=1)
        self.canvas.begin_execution(WorkflowCompiler().compile(doc))
        QApplication.processEvents()
        node = self.canvas._node_items["parallel"]
        layout = node._loops["inner"]
        self.assertIsNone(node.loop_target_at(layout.child_rect(0).center()))
        header = self.canvas.view.mapFromScene(node.mapToScene(layout.header.center()))
        menu = self._right_click_menu(header)
        self.assertEqual(["折叠"], [action.text() for action in menu.actions()])
        menu.actions()[0].trigger()
        self.canvas.update_loop_progress("inner", 2)
        running = _item("body")
        running.status = SequenceItemStatus.RUNNING
        self.canvas.update_execution_step(0, running)
        node = self.canvas._node_items["parallel"]
        self.assertTrue(node._loops["inner"].collapsed)
        self.assertTrue(self.canvas.toggle_container("inner"))
        layout = node._loops["inner"]
        self.assertEqual(2, layout.loop.current_iteration)
        self.assertEqual("body", node.item_uuid_at(layout.child_rect(0).center()))
        self.assertIs(SequenceItemStatus.RUNNING, layout.loop.items[0].status)
        self.assertIsNone(node.loop_target_at(layout.child_rect(0).center()))
        self.assertFalse(self.canvas.insert_action_into_loop("inner", 0, _action("forbidden")))
        self.canvas.finish_execution()

    def test_running_containers_can_fold_without_unlocking_edits_or_losing_progress(self) -> None:
        entries = [LoopBlock("loop", [_item("a")], 3), _parallel()]
        self.canvas.resize(760, 840)
        self.canvas.render_entries(entries)
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        self._header_menu("loop")["折叠"].trigger()
        document = self.canvas.document(workflow_id="fold", name="Fold", revision=1)
        self.canvas.begin_execution(WorkflowCompiler().compile(document))
        self._click_fold_arrow("parallel")
        self.canvas.update_loop_progress("loop", 2)
        self.canvas.update_parallel_branch_state("parallel", "left-branch", "started")
        self.assertTrue(self.canvas._node_items["parallel"].collapsed)
        menu = self._header_menu("loop")
        self.assertEqual({"展开"}, set(menu))
        menu["展开"].trigger()
        self.assertEqual(2, self.canvas._node_items["loop"].entry.current_iteration)
        self._click_fold_arrow("parallel")
        node = self.canvas._node_items["parallel"]
        badge, label, _ = node._parallel_branch_label(0, node.entry.branches[0])
        self.assertEqual("分支 1 · 执行中", label)
        point = self.canvas.view.mapFromScene(node.mapToScene(badge.center()))
        self.assertIsNone(self.canvas._context_menu_at(point))
        self.assertNotIn("右键管理分支", node.tooltip_at(badge.center()))
        self.assertFalse(self.canvas._remove_parallel_branch("parallel", "left-branch"))
        self.assertEqual([], self.canvas._insertion_items)
        self._header_menu("parallel")["折叠"].trigger()
        self.canvas.finish_execution()
        self.assertTrue(self.canvas._node_items["parallel"].collapsed)
        self.canvas.render_entries(entries)
        self.assertFalse(self.canvas._node_items["parallel"].collapsed)

    def test_right_click_badge_removes_only_that_branch_despite_another_selection(self) -> None:
        block = _parallel()
        block.branches.insert(1, ParallelBranch(
            "middle", [_item("one"), LoopBlock("loop", [_item("inside")], 3)], "上料",
        ))
        self.canvas.resize(900, 900)
        self.canvas.render_entries([block])
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        self.canvas._current_item_uuid = "left"
        menu = self._branch_badge_menu(1)
        self.assertNotIn("删除所选", menu)
        self.assertNotIn("解除并行（转为串行）", menu)
        self.assertNotIn("节点移至左侧分支", menu)
        with patch("src.gui.views.workflow_canvas.widget.ask_confirmation", return_value=False) as ask:
            menu["删除当前分支"].trigger()
        self.assertIn("上料", ask.call_args.args[2])
        self.assertIn("2 个节点", ask.call_args.args[2])
        self.assertEqual([block], self.canvas.get_entries())
        self.assertFalse(self.canvas._undo_stack.canUndo())
        with patch("src.gui.views.workflow_canvas.widget.ask_confirmation", return_value=True):
            self._branch_badge_menu(1)["删除当前分支"].trigger()
        self.assertEqual([_parallel()], self.canvas.get_entries())
        self.canvas.undo()
        self.assertEqual([block], self.canvas.get_entries())
        self.canvas.redo()
        self.assertEqual([_parallel()], self.canvas.get_entries())

    def test_empty_branch_menu_uses_the_badge_for_rename_reorder_and_delete(self) -> None:
        block = _parallel()
        block.branches.append(ParallelBranch("third", []))
        self.canvas.resize(780, 720)
        self.canvas.render_entries([block])
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        self.canvas._current_item_uuid = "left"
        with patch("src.gui.views.workflow_canvas.widget.ask_text", return_value=("取管", True)):
            self._branch_badge_menu(2)["重命名分支"].trigger()
        self._branch_badge_menu(2)["分支左移"].trigger()
        self.assertEqual(
            ParallelBranch("third", [], "取管"), self.canvas.get_entries()[0].branches[1],
        )
        with patch("src.gui.views.workflow_canvas.widget.ask_confirmation") as ask:
            self._branch_badge_menu(1)["删除当前分支"].trigger()
            ask.assert_not_called()
        self.assertEqual([_parallel()], self.canvas.get_entries())

    def test_deleting_one_of_two_branches_inlines_only_the_survivor_in_place(self) -> None:
        block = _parallel()
        block.branches[1].name = "右臂"
        block.branches[1].items.append(SubworkflowBlock("task", "回位", [_item("inside")]))
        before, after = _item("before"), _item("after")
        original = [before, block, after]
        self.canvas.resize(800, 960)
        self.canvas.render_entries(original)
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        QApplication.processEvents()
        menu = self._branch_menu(0, 0)
        self.assertFalse(menu["删除所选"].isEnabled())
        with patch("src.gui.views.workflow_canvas.widget.ask_confirmation", return_value=True) as ask:
            menu["删除当前分支"].trigger()
        self.assertIn("右臂", ask.call_args.args[2])
        expected = [before, *block.branches[1].items, after]
        self.assertEqual(expected, self.canvas.get_entries())
        self.assertEqual(("right",), self.canvas.selected_entry_ids())
        self.assertEqual(1, self.canvas._undo_stack.count())
        self.canvas.undo()
        self.assertEqual(original, self.canvas.get_entries())
        self.canvas.redo()
        self.assertEqual(expected, self.canvas.get_entries())

    def test_nested_branch_removal_stays_in_the_current_subworkflow_and_loop(self) -> None:
        loop = LoopBlock("loop", [_item("first"), _parallel(), _item("last")], 3)
        task = SubworkflowBlock("task", "工位", [loop])
        self.canvas.resize(780, 740)
        self.canvas.render_entries([task, _item("tail")])
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        self.assertTrue(self.canvas.enter_subworkflow("task"))
        with patch("src.gui.views.workflow_canvas.widget.ask_confirmation", return_value=True):
            self._branch_badge_menu(1, root="loop")["删除当前分支"].trigger()
        expected = LoopBlock("loop", [_item("first"), _item("left"), _item("last")], 3)
        self.assertEqual([expected], self.canvas.current_scope_entries())
        self.assertEqual(
            [SubworkflowBlock("task", "工位", [expected]), _item("tail")],
            self.canvas.get_entries(),
        )
        self.canvas.undo()
        self.assertEqual([loop], self.canvas.current_scope_entries())

    def test_folded_parallel_menu_distinguishes_branches_with_identical_names(self) -> None:
        block = _parallel()
        for branch in block.branches:
            branch.name = "取放"
        self.canvas.render_entries([block])
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        self.assertTrue(self.canvas.toggle_container("parallel"))
        menu = self._header_menu("parallel")
        submenu = menu["删除分支"].menu()
        first, second = submenu.actions()
        self.assertIn("分支 1「取放」", first.text())
        self.assertIn("分支 2「取放」", second.text())
        with patch("src.gui.views.workflow_canvas.widget.ask_confirmation", return_value=True):
            second.trigger()
        self.assertEqual([_item("left")], self.canvas.get_entries())
        self.canvas.undo()
        self.assertEqual([block], self.canvas.get_entries())

    def test_empty_badge_is_actionable_and_removing_last_content_warns_about_empty_block(self) -> None:
        block = _parallel()
        block.branches[0].items.clear()
        self.canvas.resize(760, 680)
        self.canvas.render_entries([block, _item("tail")])
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        with patch("src.gui.views.workflow_canvas.widget.ask_confirmation", return_value=True) as ask:
            self._branch_badge_menu(0)["删除当前分支"].trigger()
            self.assertEqual([_item("right"), _item("tail")], self.canvas.get_entries())
            self.canvas.undo()
            self._branch_badge_menu(1)["删除当前分支"].trigger()
        self.assertIn("另一条分支为空", ask.call_args.args[2])
        self.assertEqual([_item("tail")], self.canvas.get_entries())
        self.canvas.undo()
        self.assertEqual([block, _item("tail")], self.canvas.get_entries())

    def test_confirming_an_old_branch_menu_cannot_remove_a_new_workflows_branch(self) -> None:
        self.canvas.resize(760, 680)
        self.canvas.render_entries([_parallel()])
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        replacement = _parallel()
        replacement.branches[1].items.append(_item("new"))

        def replace_while_confirming(*_args: object) -> bool:
            self.canvas.render_entries([replacement])
            return True

        with patch(
            "src.gui.views.workflow_canvas.widget.ask_confirmation", side_effect=replace_while_confirming,
        ):
            self._branch_badge_menu(1)["删除当前分支"].trigger()
        self.assertEqual([replacement], self.canvas.get_entries())
        self.assertFalse(self.canvas._undo_stack.canUndo())
        self.assertFalse(self.canvas._remove_parallel_branch("parallel", "missing"))

    def test_right_click_moves_only_the_pointed_branch_child_and_enforces_bounds(self) -> None:
        block = _parallel()
        task = SubworkflowBlock("task", "回位", [_item("nested")])
        block.branches[1].items.append(task)
        before, after = _item("before"), _item("after")
        self.canvas.resize(760, 940)
        self.canvas.render_entries([before, block, after])
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        QApplication.processEvents()
        changes = []
        self.canvas.sequence_changed.connect(lambda: changes.append(True))

        menu = self._branch_menu(1, 1)
        self.assertEqual(task, self.canvas.current_entry())
        menu["上移"].trigger()
        moved = self.canvas.get_entries()
        self.assertEqual(["before", "parallel", "after"], [entry.uuid for entry in moved])
        self.assertEqual(block.branches[0], moved[1].branches[0])
        self.assertEqual([task, _item("right")], moved[1].branches[1].items)
        self.assertEqual(task, self.canvas.current_entry())
        self.assertFalse(self.canvas.move_selected(-1))
        self.canvas.undo()
        self.assertEqual([before, block, after], self.canvas.get_entries())
        self.canvas.redo()
        self.assertEqual(moved, self.canvas.get_entries())
        self.assertEqual(task, self.canvas.current_entry())

        menu = self._branch_menu(1, 0)
        self.assertFalse(menu["上移"].isEnabled())
        menu["下移"].trigger()
        self.assertEqual([before, block, after], self.canvas.get_entries())
        self.assertFalse(self.canvas.move_selected(1))
        self.assertFalse(self._branch_menu(1, 1)["下移"].isEnabled())
        single = self._branch_menu(0, 0)
        self.assertFalse(single["上移"].isEnabled())
        self.assertFalse(single["下移"].isEnabled())
        self.assertFalse(single["删除所选"].isEnabled())
        self.assertEqual(4, len(changes))

    def test_child_menu_replaces_outer_multiselection_and_only_edits_that_card(self) -> None:
        block = _parallel()
        block.branches[0].items.append(_item("second"))
        self.canvas.resize(760, 900)
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        self.canvas.render_entries([_item("before"), block])
        QApplication.processEvents()
        self.canvas.set_selected_entry_rows((0, 1))
        menu = self._branch_menu(0, 1)
        self.assertEqual([1], self.canvas.selected_entry_rows())
        self.assertEqual("second", self.canvas._node_items["parallel"]._active_child_uuid)
        self.assertFalse(menu["从此节点执行"].isEnabled())
        self.assertNotIn("解除并行（转为串行）", menu)
        self.assertNotIn("折叠", menu)
        self.assertNotIn("创建并行", menu)
        self.assertNotIn("新增并行分支", menu)
        self.assertFalse(self.canvas.unwrap_selected_parallel())
        edited = []
        self.canvas.edit_requested.connect(lambda: edited.append(self.canvas.current_entry().uuid))
        menu["编辑参数"].trigger()
        self.assertEqual(["second"], edited)
        self.canvas.wrap_selection_requested.connect(lambda: self.canvas.wrap_selected_in_loop(3))
        menu["创建循环"].trigger()
        before, updated = self.canvas.get_entries()
        first, loop = updated.branches[0].items
        self.assertEqual(_item("before"), before)
        self.assertEqual(_item("left"), first)
        self.assertEqual([_item("second")], loop.items)
        self.assertEqual(3, loop.repeat_count)
        menu = self._branch_menu(0, 1)
        self.assertNotIn("创建循环", menu)
        menu["修改循环次数"].trigger()
        self.assertEqual(loop.uuid, edited[-1])
        self.assertTrue(self.canvas.update_current_loop_count(5))
        self.assertEqual(5, self.canvas.current_loop_block().repeat_count)
        self._branch_menu(0, 1)["解除循环（保留内部节点）"].trigger()
        self.assertEqual([before, block], self.canvas.get_entries())
        self._branch_menu(0, 1)["删除所选"].trigger()
        self.assertEqual([before, _parallel()], self.canvas.get_entries())
        self.assertEqual("left", self.canvas.current_entry().uuid)
        self.assertFalse(self.canvas.delete_selected())

    def test_library_insert_after_header_or_without_selection_stays_in_current_scope(self) -> None:
        block = _parallel()
        self.canvas.render_entries([block, _item("tail")])
        self.canvas.set_current_entry_row(0)
        self.assertTrue(self.canvas.insert_after_selection(_item("after")))
        self.assertEqual([block, _item("after"), _item("tail")], self.canvas.get_entries())
        self.assertTrue(self.canvas.enter_parallel_branch("parallel", "right-branch"))
        self.assertEqual([], self.canvas.selected_entry_rows())
        self.assertTrue(self.canvas.insert_after_selection(_item("new")))
        self.assertEqual([_item("right"), _item("new")], self.canvas.current_scope_entries())
        self.canvas.leave_scope()
        block.branches[1].items.append(_item("new"))
        self.assertEqual([block, _item("after"), _item("tail")], self.canvas.get_entries())

    def test_loop_child_menu_moves_siblings_and_opens_the_actual_subworkflow(self) -> None:
        task = SubworkflowBlock("task", "回位", [_item("nested")])
        loop = LoopBlock("loop", [_item("first"), task], 2)
        self.canvas.resize(760, 900)
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        self.canvas.render_entries([_item("before"), loop])
        QApplication.processEvents()

        def menu_at(row: int) -> dict[str, QAction]:
            node = self.canvas._node_items["loop"]
            y = LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP + LOOP_CHILD_HEIGHT / 2
            y += row * (LOOP_CHILD_HEIGHT + LOOP_CHILD_GAP)
            pos = self.canvas.view.mapFromScene(node.mapToScene(QPointF(node.node_width / 2, y)))
            return {a.text(): a for a in self._right_click_menu(pos).actions()}

        menu = menu_at(1)
        self.assertNotIn("解除循环（保留内部节点）", menu)
        self.assertFalse(self.canvas.unwrap_selected_loop())
        self.assertFalse(menu["下移"].isEnabled())
        menu["上移"].trigger()
        before, updated = self.canvas.get_entries()
        self.assertEqual(_item("before"), before)
        self.assertEqual([task, _item("first")], updated.items)
        menu_at(0)["进入子流程"].trigger()
        self.assertEqual(task.items, self.canvas.current_scope_entries())
        self.canvas.root_scope_button.click()
        self.assertEqual(("loop",), self.canvas.selected_entry_ids())
        menu_at(0)["下移"].trigger()
        self.assertEqual([before, loop], self.canvas.get_entries())

    def test_parallel_header_still_moves_the_block_but_marker_has_no_node_menu(self) -> None:
        block = _parallel()
        other = _item("other")
        self.canvas.resize(760, 900)
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        self.canvas.render_entries([other, block])
        QApplication.processEvents()
        self._branch_menu(0, 0)
        node = self.canvas._node_items[block.uuid]
        marker = QPointF(PARALLEL_BRANCH_PADDING + PARALLEL_BRANCH_WIDTH / 2, node._parallel_marker_y(0))
        with patch("src.gui.views.workflow_canvas.widget.RoundedMenu.exec") as show:
            self.canvas._show_context_menu(self.canvas.view.mapFromScene(node.mapToScene(marker)))
            show.assert_not_called()
        header = QPointF(node.node_width / 2, PARALLEL_HEADER_HEIGHT / 2)
        menu = self._right_click_menu(self.canvas.view.mapFromScene(node.mapToScene(header)))
        actions = {a.text(): a for a in menu.actions()}
        self.assertEqual(block, self.canvas.current_entry())
        self.assertTrue(actions["从此节点执行"].isEnabled())
        self.assertIn("解除并行（转为串行）", actions)
        self.assertIn("折叠", actions)
        self.assertIn("新增并行分支", actions)
        self.assertNotIn("重命名分支", actions)
        actions["上移"].trigger()
        self.assertEqual([block, other], self.canvas.get_entries())

    def test_right_click_preserves_shift_selection_for_parallel_creation(self) -> None:
        self.canvas.resize(640, 700)
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        for entries in (
            (_item("first"), _item("second")),
            (
                SubworkflowBlock("first", "左臂", [_item("left")]),
                SubworkflowBlock("second", "右臂", [_item("right")]),
            ),
        ):
            with self.subTest(kind=type(entries[0]).__name__):
                self.canvas.render_entries(entries)
                QApplication.processEvents()
                view = self.canvas.view
                first, second = [
                    view.mapFromScene(self.canvas._node_items[entry.uuid].sceneBoundingRect().center())
                    for entry in entries
                ]
                QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=first)
                QTest.mouseClick(
                    view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier, second,
                )
                self.assertEqual([0, 1], self.canvas.selected_entry_rows())
                menu = self._right_click_menu(second)
                self.assertEqual([0, 1], self.canvas.selected_entry_rows())
                next(action for action in menu.actions() if action.text() == "创建并行").trigger()
                (block,) = self.canvas.get_entries()
                self.assertIsInstance(block, ParallelBlock)
                self.assertEqual(["first", "second"], [branch.items[0].uuid for branch in block.branches])

    def test_right_click_outside_selection_targets_only_the_clicked_node(self) -> None:
        self.canvas.resize(640, 700)
        self.canvas.render_entries((_item("first"), _item("second"), _item("third")))
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        QApplication.processEvents()
        self.canvas.set_selected_entry_rows((0, 1))
        node = self.canvas._node_items["third"]
        menu = self._right_click_menu(self.canvas.view.mapFromScene(node.sceneBoundingRect().center()))
        self.assertEqual([2], self.canvas.selected_entry_rows())
        self.assertNotIn("创建并行", [action.text() for action in menu.actions()])

    def test_context_menu_adapts_to_single_and_multiple_selection(self) -> None:
        self.canvas.render_entries((_item("first"), _item("second")))
        self.canvas.set_selected_entry_rows((0,))
        single_menu = self.canvas._create_context_menu()  # noqa: SLF001
        assert single_menu is not None
        single_labels = [action.text() for action in single_menu.actions()]
        self.assertIn("编辑参数", single_labels)
        self.assertIn("上移", single_labels)
        self.assertIn("删除所选", single_labels)

        self.canvas.set_selected_entry_rows((0, 1))
        multiple_menu = self.canvas._create_context_menu()  # noqa: SLF001
        assert multiple_menu is not None
        multiple_labels = [action.text() for action in multiple_menu.actions()]
        self.assertNotIn("编辑参数", multiple_labels)
        self.assertIn("创建循环", multiple_labels)
        self.assertIn("创建并行", multiple_labels)
        self.assertIn("删除所选", multiple_labels)
        next(action for action in multiple_menu.actions() if action.text() == "删除所选").trigger()
        self.assertEqual(0, self.canvas.entry_count())

    def test_semantic_status_text_uses_contrasting_foreground(self) -> None:
        self.assertEqual(QColor("#111827"), contrasting_text(QColor("#f59e0b")))
        self.assertEqual(QColor("#ffffff"), contrasting_text(QColor("#dc2626")))


def _palette(window: str, base: str, text: str) -> QPalette:
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(window))
    palette.setColor(QPalette.ColorRole.Base, QColor(base))
    palette.setColor(QPalette.ColorRole.Text, QColor(text))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor("#94a3b8"))
    palette.setColor(QPalette.ColorRole.Mid, QColor("#64748b"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#2563eb"))
    return palette


def _action(action_id: str) -> ActionDefinition:
    return ActionDefinition(
        id=action_id,
        name=f"Action {action_id}",
        type=ActionType.WAIT,
        parameters={"wait_seconds": 1.0},
    )


def _item(item_uuid: str) -> SequenceItem:
    return SequenceItem(
        uuid=item_uuid,
        definition=_action(item_uuid),
    )


def _color_distance(first: QColor, second: QColor) -> int:
    return (
        abs(first.red() - second.red())
        + abs(first.green() - second.green())
        + abs(first.blue() - second.blue())
    )


def _parallel() -> ParallelBlock:
    return ParallelBlock(
        uuid="parallel",
        branches=[
            ParallelBranch("left-branch", [_item("left")]),
            ParallelBranch("right-branch", [_item("right")]),
        ],
    )


def _wheel_event(
    canvas: WorkflowCanvasWidget,
    angle_delta_y: int,
    modifiers: Qt.KeyboardModifier,
) -> QWheelEvent:
    center = QPointF(canvas.view.viewport().rect().center())
    return QWheelEvent(
        center,
        center,
        QPoint(),
        QPoint(0, angle_delta_y),
        Qt.MouseButton.NoButton,
        modifiers,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )


if __name__ == "__main__":
    unittest.main()
