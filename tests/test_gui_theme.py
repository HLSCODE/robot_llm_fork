from __future__ import annotations

import unittest
from typing import ClassVar
from unittest.mock import patch

from PySide6.QtCore import QFile, QPoint
from PySide6.QtTest import QSignalSpy
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QComboBox, QStyle, QWidget

from src.domain.models import ActionDefinition, ActionType
from src.gui.icons import IconName, _render_themed_icon, themed_icon
from src.gui.theme import (
    DARK_COLORS,
    LIGHT_COLORS,
    ThemeController,
    ThemeMode,
    ThemeTransitionOverlay,
    apply_consistent_base_style,
)
from src.gui.tooltips import TOOLTIP_SERVICE_OBJECT_NAME, ToolTipService
from src.gui.views.workflow import ActionLibraryView, WorkflowEditorView
from src.gui.widget_style import COMBO_POPUP_GAP, QT_BASE_STYLE_NAME


class GuiThemeTests(unittest.TestCase):
    application: ClassVar[QApplication]

    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.original_palette = QApplication.palette()
        self.original_stylesheet = self.application.styleSheet()
        self.original_window_icon = self.application.windowIcon()

    def tearDown(self) -> None:
        QApplication.setPalette(self.original_palette)
        self.application.setStyleSheet(self.original_stylesheet)
        self.application.setWindowIcon(self.original_window_icon)
        QApplication.processEvents()

    def test_light_and_dark_modes_apply_one_application_palette(self) -> None:
        controller = ThemeController(self.application, ThemeMode.LIGHT)

        self.assertEqual(
            QColor(LIGHT_COLORS.window),
            QApplication.palette().color(QPalette.ColorRole.Window),
        )
        light_icon_key = self.application.windowIcon().cacheKey()
        controller.set_mode(ThemeMode.DARK)
        self.assertEqual(ThemeMode.DARK, controller.mode)
        self.assertEqual(
            QColor(DARK_COLORS.window),
            QApplication.palette().color(QPalette.ColorRole.Window),
        )
        self.assertEqual(
            QColor(DARK_COLORS.text),
            QApplication.palette().color(QPalette.ColorRole.Text),
        )
        self.assertEqual(
            QColor(DARK_COLORS.tooltip),
            QApplication.palette().color(QPalette.ColorRole.ToolTipBase),
        )
        self.assertNotEqual(light_icon_key, self.application.windowIcon().cacheKey())
        self.assertIn(
            'QPushButton[themeRole="danger"]',
            self.application.styleSheet(),
        )

    def test_theme_uses_fusion_before_stylesheet_decorates_the_style(self) -> None:
        self.application.setStyleSheet("")
        apply_consistent_base_style(self.application)

        self.assertEqual(
            QT_BASE_STYLE_NAME.casefold(),
            self.application.style().objectName().casefold(),
        )

    def test_dropdowns_and_menus_share_complete_subcontrol_styles(self) -> None:
        ThemeController(self.application, ThemeMode.LIGHT)
        light_stylesheet = self.application.styleSheet()

        for selector in (
            "QComboBox::drop-down",
            "QComboBox::down-arrow",
            "QComboBoxPrivateContainer",
            "QComboBox QAbstractItemView::item",
            "QSpinBox::up-arrow",
            "QDoubleSpinBox::down-arrow",
            "QMenuBar::item:pressed",
            "QMenu::separator",
            "QMenu::right-arrow",
            "QToolButton::menu-indicator",
        ):
            self.assertIn(selector, light_stylesheet)
        self.assertIn(f"border: 1px solid {LIGHT_COLORS.border}", light_stylesheet)
        self.assertIn(":/icons/chevron-down-on-light.svg", light_stylesheet)
        self.assertIn(":/icons/chevron-up-on-light.svg", light_stylesheet)
        self.assertIn("width: 24px; height: 14px", light_stylesheet)
        self.assertNotIn("height: 50%", light_stylesheet)
        self.assertTrue(QFile.exists(":/icons/chevron-down-on-light.svg"))
        self.assertTrue(QFile.exists(":/icons/chevron-up-on-light.svg"))

        ThemeController(self.application, ThemeMode.DARK)
        dark_stylesheet = self.application.styleSheet()
        self.assertIn(f"background: {DARK_COLORS.surface}", dark_stylesheet)
        self.assertIn(f"border: 1px solid {DARK_COLORS.border}", dark_stylesheet)
        self.assertIn(":/icons/chevron-down-on-dark.svg", dark_stylesheet)
        self.assertIn(":/icons/chevron-up-on-dark.svg", dark_stylesheet)
        self.assertTrue(QFile.exists(":/icons/chevron-down-on-dark.svg"))
        self.assertTrue(QFile.exists(":/icons/chevron-up-on-dark.svg"))

    def test_action_popups_keep_transparent_corners_after_theme_change(self) -> None:
        controller = ThemeController(self.application, ThemeMode.LIGHT)
        editor = WorkflowEditorView()
        library = ActionLibraryView()
        self.addCleanup(editor.close)
        self.addCleanup(library.close)
        action = ActionDefinition("wait", "等待", ActionType.WAIT, {"wait_seconds": 1.0})
        menus = {
            "canvas": editor.insertion_menu,
            "toolbar": editor.create_action_menu,
            "library": library.category_menu,
            "action": library._create_action_context_menu(action),
        }
        for mode, colors in ((ThemeMode.LIGHT, LIGHT_COLORS), (ThemeMode.DARK, DARK_COLORS)):
            controller.set_mode(mode)
            for name, menu in menus.items():
                with self.subTest(mode=mode, menu=name):
                    menu.popup(QPoint(20, 20))
                    self.application.processEvents()
                    image = menu.grab().toImage()
                    menu.close()
                    rect = image.rect()
                    corners = (
                        rect.topLeft(),
                        rect.topRight(),
                        rect.bottomLeft(),
                        rect.bottomRight(),
                    )
                    self.assertEqual([image.pixelColor(p).alpha() for p in corners], [0, 0, 0, 0])
                    inset = round(4 * image.devicePixelRatio())
                    self.assertEqual(
                        image.pixelColor(rect.center().x(), inset), QColor(colors.surface)
                    )

    def test_combo_popup_uses_dropdown_behavior_below_the_input(self) -> None:
        ThemeController(self.application, ThemeMode.LIGHT)
        combo = QComboBox()
        combo.addItems(["选项一", "选项二", "选项三"])
        combo.resize(240, 32)
        combo.move(100, 100)
        combo.show()
        QApplication.processEvents()

        self.assertEqual(
            0,
            combo.style().styleHint(QStyle.StyleHint.SH_ComboBox_Popup, None, combo),
        )
        combo.showPopup()
        QApplication.processEvents()
        input_bottom = combo.mapToGlobal(QPoint(0, combo.height())).y()
        popup = combo.view().window()
        self.assertGreaterEqual(
            popup.geometry().top(),
            input_bottom + COMBO_POPUP_GAP - 1,
        )
        self.assertFalse(popup.mask().isEmpty())
        self.assertFalse(popup.mask().contains(QPoint(0, 0)))
        self.assertTrue(popup.mask().contains(popup.rect().center()))

        combo.hidePopup()
        combo.close()
        combo.deleteLater()

    def test_tooltips_are_compact_rounded_and_follow_each_theme(self) -> None:
        controller = ThemeController(self.application, ThemeMode.LIGHT)
        light_stylesheet = self.application.styleSheet()

        self.assertEqual(
            QColor(LIGHT_COLORS.tooltip),
            QApplication.palette().color(QPalette.ColorRole.ToolTipBase),
        )
        self.assertNotIn("QToolTip", light_stylesheet)
        tooltip_service = self.application.findChild(
            ToolTipService,
            TOOLTIP_SERVICE_OBJECT_NAME,
        )
        self.assertIsNotNone(tooltip_service)

        controller.set_mode(ThemeMode.DARK)
        self.assertEqual(
            QColor(DARK_COLORS.tooltip),
            QApplication.palette().color(QPalette.ColorRole.ToolTipBase),
        )
        self.assertEqual(
            QColor(DARK_COLORS.tooltip_text),
            QApplication.palette().color(QPalette.ColorRole.ToolTipText),
        )

    def test_surface_hierarchy_avoids_repeated_decorative_borders(self) -> None:
        ThemeController(self.application, ThemeMode.DARK)
        stylesheet = self.application.styleSheet()

        self.assertIn("QTabWidget::pane { border: none", stylesheet)
        self.assertIn('QFrame[frameShape="6"] { border: none', stylesheet)
        self.assertIn("QFrame#workbenchActivityBar {", stylesheet)
        self.assertIn(
            "QFrame#aboutRuntimeDetails {\n    background: transparent; border: none;",
            stylesheet,
        )
        self.assertNotIn("border-right", stylesheet)
        self.assertNotIn(
            "QListWidget::item:selected { background: #1e3a5f; "
            "color: #f1f5f9; border:",
            stylesheet,
        )

    def test_mode_change_is_emitted_only_for_an_actual_change(self) -> None:
        controller = ThemeController(self.application, ThemeMode.LIGHT)
        changes: list[ThemeMode] = []
        controller.mode_changed.connect(changes.append)

        controller.set_mode(ThemeMode.LIGHT)
        controller.set_mode(ThemeMode.DARK)

        self.assertEqual([ThemeMode.DARK], changes)

    def test_theme_mode_parser_rejects_unknown_values(self) -> None:
        self.assertIs(ThemeMode.SYSTEM, ThemeMode.parse(" SYSTEM "))
        with self.assertRaisesRegex(ValueError, "system, light, dark"):
            ThemeMode.parse("midnight")

    def test_system_mode_resolves_from_qt_system_color_scheme(self) -> None:
        controller = ThemeController(self.application, ThemeMode.DARK)

        controller.set_mode(ThemeMode.SYSTEM)

        expected = (
            ThemeMode.DARK
            if self.application.styleHints().colorScheme().name == "Dark"
            else ThemeMode.LIGHT
        )
        self.assertIs(expected, controller.effective_mode)

    def test_themed_icon_reuses_rendered_variant(self) -> None:
        _render_themed_icon.cache_clear()
        widget = QWidget()

        first = themed_icon(widget, IconName.SAVE, size=18, color=QColor("#2563eb"))
        after_first = _render_themed_icon.cache_info()
        second = themed_icon(widget, IconName.SAVE, size=18, color=QColor("#2563eb"))
        after_second = _render_themed_icon.cache_info()

        self.assertFalse(first.isNull())
        self.assertEqual(first.cacheKey(), second.cacheKey())
        self.assertEqual(after_first.misses, after_second.misses)
        self.assertEqual(after_first.hits + 1, after_second.hits)

    def test_visible_window_uses_theme_reveal_overlay(self) -> None:
        controller = ThemeController(self.application, ThemeMode.LIGHT)
        window = QWidget()
        window.resize(320, 180)
        window.show()
        self.application.processEvents()
        overlay = ThemeTransitionOverlay(window)

        overlay.apply_mode(controller, ThemeMode.DARK, QPoint(24, 24))

        self.assertIs(ThemeMode.DARK, controller.mode)
        self.assertTrue(overlay.isVisible())
        self.assertTrue(overlay.is_active)
        overlay.finish()
        self.assertFalse(overlay.isVisible())
        self.assertFalse(overlay.is_active)
        window.close()

    def test_theme_request_is_deferred_until_menu_can_repaint(self) -> None:
        controller = ThemeController(self.application, ThemeMode.LIGHT)
        window = QWidget()
        window.resize(320, 180)
        window.show()
        self.application.processEvents()
        overlay = ThemeTransitionOverlay(window)
        changed = QSignalSpy(controller.mode_changed)

        overlay.request_mode(controller, ThemeMode.DARK, QPoint(24, 24))

        self.assertIs(ThemeMode.LIGHT, controller.mode)
        self.assertTrue(changed.wait(500))
        self.assertIs(ThemeMode.DARK, controller.mode)
        overlay.finish()
        window.close()

    def test_theme_apply_failure_releases_transition_overlay(self) -> None:
        controller = ThemeController(self.application, ThemeMode.LIGHT)
        window = QWidget()
        window.resize(320, 180)
        window.show()
        self.application.processEvents()
        overlay = ThemeTransitionOverlay(window)

        with (
            patch.object(controller, "set_mode", side_effect=RuntimeError("theme failed")),
            self.assertRaisesRegex(RuntimeError, "theme failed"),
        ):
            overlay.apply_mode(controller, ThemeMode.DARK, QPoint(24, 24))

        self.assertTrue(window.updatesEnabled())
        self.assertFalse(overlay.isVisible())
        self.assertFalse(overlay.is_active)
        window.close()

    def test_system_mode_does_not_reapply_matching_effective_theme(self) -> None:
        system_mode = (
            ThemeMode.DARK
            if self.application.styleHints().colorScheme().name == "Dark"
            else ThemeMode.LIGHT
        )
        controller = ThemeController(self.application, system_mode)
        original_stylesheet = self.application.styleSheet()

        controller.set_mode(ThemeMode.SYSTEM)

        self.assertEqual(original_stylesheet, self.application.styleSheet())
        self.assertIs(ThemeMode.SYSTEM, controller.mode)


if __name__ == "__main__":
    unittest.main()
