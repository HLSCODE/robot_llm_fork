"""Manual reconciliation of profile-local rack records. No device calls."""

from __future__ import annotations

from collections.abc import Callable
import sqlite3

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QPersistentModelIndex, QTimer, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QWidget,
)

from ...domain.tube_rack import FourCornerRackGeometry
from ...persistence.tube_racks import InventorySnapshot, TubeRacks
from ..app_dialogs import AppDialog, ask_confirmation, show_warning
from ..theme import set_theme_role
from .rack_top_view import RackTopView

ModelIndex = QModelIndex | QPersistentModelIndex


def _row_name(row: int) -> str:
    name = ""
    while row >= 0:
        row, remainder = divmod(row, 26)
        name = chr(ord("A") + remainder) + name
        row -= 1
    return name


class RackGrid(QAbstractTableModel):
    """Rectangular projection of a flat, row-major inventory draft."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.columns = 0
        self.slots: list[bool | None] = []

    def load(self, columns: int, slots: list[bool | None]) -> None:
        self.beginResetModel()
        self.columns, self.slots = columns, slots
        self.endResetModel()

    def rowCount(self, parent: ModelIndex = QModelIndex()) -> int:  # noqa: N802
        return len(self.slots) // self.columns if self.columns and not parent.isValid() else 0

    def columnCount(self, parent: ModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else self.columns

    def headerData(  # noqa: N802
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> str | None:
        if role == Qt.ItemDataRole.DisplayRole:
            return (
                str(section + 1) if orientation == Qt.Orientation.Horizontal else _row_name(section)
            )
        return None

    def data(self, index: ModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> object:
        if not index.isValid():
            return None
        pos = index.row() * self.columns + index.column()
        value = self.slots[pos]
        if role == Qt.ItemDataRole.UserRole:
            return value
        if role == Qt.ItemDataRole.DisplayRole:
            return "待核对" if value is None else ("● 有管" if value else "○ 空孔")
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return Qt.AlignmentFlag.AlignCenter
        if role == Qt.ItemDataRole.ToolTipRole:
            return f"{_row_name(index.row())}{index.column() + 1} · 第 {pos + 1} 孔"
        return None

    def toggle(self, index: QModelIndex) -> None:
        pos = index.row() * self.columns + index.column()
        self.slots[pos] = not self.slots[pos]
        self.dataChanged.emit(index, index)


class TubeRackDialog(AppDialog):
    def __init__(
        self,
        racks: TubeRacks,
        *,
        simulation: bool,
        running: Callable[[], bool],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.racks = racks
        self.running = running
        self.mode = "仿真库存" if simulation else "真机库存"
        self.station = ""
        self.geometry_record: FourCornerRackGeometry | None = None
        self.baseline: InventorySnapshot | None = None
        self.initial: list[bool | None] = []
        self.setWindowTitle(f"试管架管理 · {self.mode}")
        self.resize(690, 510)
        selector = QHBoxLayout()
        selector.addWidget(QLabel("工位"))
        self.selector = QComboBox()
        self.selector.setAccessibleName("选择试管架工位")
        selector.addWidget(self.selector, 1)
        self.reload_button = QPushButton("重新载入")
        selector.addWidget(self.reload_button)
        self.content_layout.addLayout(selector)
        self.description = QLabel()
        self.description.setWordWrap(True)
        self.content_layout.addWidget(self.description)
        self.grid = RackGrid(self)
        scroll = QScrollArea()
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.rack_view = RackTopView(self.grid, scroll)
        zoom_controls = QHBoxLayout()
        zoom_controls.addWidget(QLabel("俯视图"))
        hover_info = QLabel()
        self.rack_view.hover_label.connect(hover_info.setText)
        zoom_controls.addWidget(hover_info)
        zoom_controls.addStretch()
        for label, hint, callback in (
            ("−", "缩小", lambda: self.rack_view.zoom(0.8)),
            ("+", "放大", lambda: self.rack_view.zoom(1.25)),
            ("恢复默认", "恢复打开时的孔位大小", self.rack_view.restore_default_zoom),
            ("整架概览", "缩放以显示完整试管架", self.rack_view.fit_window),
        ):
            button = QPushButton(label)
            button.setAccessibleName(hint)
            button.setToolTip(hint)
            button.clicked.connect(callback)
            zoom_controls.addWidget(button)
        self.content_layout.addLayout(zoom_controls)
        self.rack_view.hole_requested.connect(self._toggle)
        self.content_layout.addWidget(scroll, 1)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.content_layout.addWidget(self.summary)
        actions = QHBoxLayout()
        self.empty = QPushButton("全部空孔")
        self.full = QPushButton("全部有管")
        self.save = QPushButton("保存盘点")
        set_theme_role(self.save, "primary")
        for button, callback in (
            (self.empty, lambda: self._fill(False)),
            (self.full, lambda: self._fill(True)),
        ):
            button.clicked.connect(callback)
            actions.addWidget(button)
        actions.addStretch()
        actions.addWidget(self.save)
        self.content_layout.addLayout(actions)
        self.reload_button.clicked.connect(self._reload)
        self.save.clicked.connect(self._save)
        self.selector.currentIndexChanged.connect(self._switch)
        self._reload_catalog()
        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self._check_running)
        self.was_running = self.running()
        self.timer.start()

    def _reload_catalog(self) -> None:
        previous = self.station
        self.selector.blockSignals(True)
        try:
            self.selector.clear()
            for key, label in self.racks.station_choices():
                self.selector.addItem(label, key)
            index = self.selector.findData(previous)
            if index >= 0:
                self.selector.setCurrentIndex(index)
        except (ValueError, OSError) as exc:
            self._clear(str(exc))
            return
        finally:
            self.selector.blockSignals(False)
        self._load()

    def _clear(self, message: str) -> None:
        self.station = self.selector.currentData() or ""
        self.geometry_record = self.baseline = None
        self.initial = []
        self.grid.load(0, [])
        self.description.setText(message)
        self._update_controls()

    def _load(self) -> None:
        station = self.selector.currentData()
        if not station:
            self._clear(f"未配置工位。请配置 {self.racks.directory / 'stations.toml'} 后重新载入。")
            return
        try:
            geometry = self.racks.geometry(station)
            baseline = self.racks.snapshot(station)
            size = geometry.rows * geometry.columns
            initial: list[bool | None] = [None] * size
            if baseline is None:
                status = "尚未初始化，请按实物盘点"
            elif not baseline.matches_layout(geometry):
                status = "规格或示教已变更，请按新布局重新盘点全部孔位"
            else:
                status = "已载入库存记录"
                if len(baseline.slots) != size or set(baseline.slots) - {"0", "1"}:
                    raise ValueError("库存孔位记录异常，请核对后使用 CLI 重置")
                initial = [slot == "1" for slot in baseline.slots]
                if baseline.pending is not None:
                    if not 0 <= baseline.pending < size:
                        raise ValueError("预留孔号超出范围，请核对后使用 CLI 重置")
                    initial[baseline.pending] = None
                    status = f"第 {baseline.pending + 1} 孔有预留；停止任务并核对实物后再保存"
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            self._clear(f"无法载入 {station}：{exc}")
            return
        self.station, self.geometry_record, self.baseline = station, geometry, baseline
        self.initial = initial
        self.rack_view.set_pitch(geometry.row_pitch_mm, geometry.column_pitch_mm)
        self.grid.load(geometry.columns, initial.copy())
        layout_hint = "四角示教 · 估算行距 / 列距 "
        self.description.setText(
            f"{station}  ·  {geometry.rows} 行 × {geometry.columns} 列  ·  "
            f"{layout_hint}{geometry.row_pitch_mm:g} / {geometry.column_pitch_mm:g} mm\n{status}"
        )
        self.save.setText("初始化库存…" if baseline is None else "保存盘点…")
        self._update_controls()

    def _may_discard(self) -> bool:
        return self.grid.slots == self.initial or ask_confirmation(
            self,
            "放弃未保存的盘点？",
            "当前工位的草稿将被丢弃，已保存的库存不会改变。",
        )

    def reject(self) -> None:
        if self._may_discard():
            super().reject()

    def _reload(self) -> None:
        if self._may_discard():
            self._reload_catalog()

    def _switch(self) -> None:
        if self._may_discard():
            self._load()
        else:
            self.selector.blockSignals(True)
            self.selector.setCurrentIndex(self.selector.findData(self.station))
            self.selector.blockSignals(False)

    def _check_running(self) -> None:
        running = self.running()
        if running != self.was_running:
            self.was_running = running
            if not running and self.initial == self.grid.slots:
                self._load()
            else:
                self._update_controls()

    def _update_controls(self) -> None:
        running = self.running()
        editable = self.geometry_record is not None and not running
        self.empty.setEnabled(editable)
        self.full.setEnabled(editable)
        slots = self.grid.slots
        unknown = slots.count(None)
        occupied = slots.count(True)
        self.save.setEnabled(editable and not unknown and slots != self.initial)
        detail = "任务执行中，只读" if running else "点击孔位切换；保存前不更改库存"
        self.summary.setText(
            f"● 有管 {occupied}   ○ 空孔 {len(slots) - unknown - occupied}   ? 待核对 {unknown}   ·   {detail}"
        )

    def _toggle(self, row: int, column: int) -> None:
        index = self.grid.index(row, column)
        if index.isValid() and not self.running():
            self.grid.toggle(index)
            self._update_controls()

    def _fill(self, occupied: bool) -> None:
        if self.geometry_record and not self.running():
            self.grid.load(self.grid.columns, [occupied] * len(self.initial))
            self._update_controls()

    def _save(self) -> None:
        geometry = self.geometry_record
        if geometry is None or self.running() or None in self.grid.slots:
            return
        occupied = {i for i, slot in enumerate(self.grid.slots) if slot}
        if not ask_confirmation(
            self,
            f"写入{self.mode}？",
            f"{self.selector.currentText()}（{self.station}）\n"
            f"有管 {len(occupied)}，空孔 {len(self.grid.slots) - len(occupied)}。"
            "请确认与现场一致。保存将替换该工位库存并清除其预留，不会移动机械臂。",
        ):
            return
        try:
            if self.running():
                raise ValueError("任务执行中，不能修改库存")
            self.racks.save_reviewed(self.station, geometry, self.baseline, occupied)
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            show_warning(self, "库存未保存", str(exc))
            return
        self._load()
