"""Manual reconciliation of profile-local rack and shaker records. No device calls."""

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
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ...application.shaker_choices import ShakerChoices
from ...domain.tube_rack import FourCornerRackGeometry
from ...domain.hole_inventory import ShakerLayout, first_available_index
from ...domain.holes import row_name as _row_name
from ...persistence.hole_inventory import InventorySnapshot, ShakerInventory
from ...persistence.tube_racks import TubeRacks
from ..app_dialogs import AppDialog, ask_confirmation, show_warning
from ..theme import set_theme_role
from .rack_top_view import RackTopView
from .shaker_holes import ShakerHoleView

ModelIndex = QModelIndex | QPersistentModelIndex
_SHAKER_ROLE = Qt.ItemDataRole.UserRole + 1


class RackGrid(QAbstractTableModel):
    """Shared draft: a rectangular grid or a list of individually named holes."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.columns = 0
        self.slots: list[bool | None] = []
        self.labels: list[tuple[str, str]] = []

    def load(
        self, columns: int, slots: list[bool | None], labels: list[tuple[str, str]] | None = None
    ) -> None:
        self.beginResetModel()
        self.columns, self.slots = columns, slots
        self.labels = labels or []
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
        if self.labels:
            key, label = self.labels[pos]
            if role == Qt.ItemDataRole.DisplayRole:
                return label
            if role in (Qt.ItemDataRole.ToolTipRole, Qt.ItemDataRole.AccessibleTextRole):
                state = "待核对" if value is None else ("有管" if value else "空孔")
                return f"第 {pos + 1} 孔 · {label}（{key}）· {state}"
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
        last_run_id: Callable[[], str | None] | None = None,
        shaker_inventory: ShakerInventory | None = None,
        shaker_choices: ShakerChoices | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.racks = racks
        self.shaker_inventory = shaker_inventory
        self.shaker_choices = shaker_choices or ShakerChoices({})
        self._is_shaker = False
        self.running = running
        self._last_run_id = last_run_id
        self._seen_run = last_run_id() if last_run_id else ""
        self.mode = "仿真库存" if simulation else "真机库存"
        self.station = ""
        self.geometry_record: FourCornerRackGeometry | ShakerLayout | None = None
        self.baseline: InventorySnapshot | None = None
        self.initial: list[bool | None] = []
        self.setWindowTitle(f"试管架与振荡仪管理 · {self.mode}")
        self.resize(690, 510)
        selector = QHBoxLayout()
        selector.addWidget(QLabel("工位"))
        self.selector = QComboBox()
        self.selector.setAccessibleName("选择试管架或振荡仪工位")
        self.selector.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.selector.setMinimumContentsLength(10)
        selector.addWidget(self.selector, 1)
        self.reload_button = QPushButton("重新载入")
        selector.addWidget(self.reload_button)
        self.content_layout.addLayout(selector)
        self.description = QLabel()
        self.description.setTextFormat(Qt.TextFormat.PlainText)
        self.description.setWordWrap(True)
        self.content_layout.addWidget(self.description)
        self.grid = RackGrid(self)
        self.views = QStackedWidget()
        rack_page = QWidget()
        rack_layout = QVBoxLayout(rack_page)
        rack_layout.setContentsMargins(0, 0, 0, 0)
        rack_layout.setSpacing(8)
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
        rack_layout.addLayout(zoom_controls)
        self.rack_view.hole_requested.connect(self._toggle)
        rack_layout.addWidget(scroll, 1)
        self.views.addWidget(rack_page)
        self.shaker_view = ShakerHoleView()
        self.shaker_view.setModel(self.grid)
        self.shaker_view.clicked.connect(lambda index: self._toggle(index.row(), index.column()))
        self.views.addWidget(self.shaker_view)
        self.content_layout.addWidget(self.views, 1)
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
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
        self.selector.blockSignals(True)
        try:
            self.selector.clear()
            self._rack_error = ""
            try:
                for key, label in self.racks.station_choices():
                    self.selector.addItem(
                        label if label.startswith("试管架") else f"试管架 · {label}", key
                    )
            except (ValueError, OSError) as exc:
                self._rack_error = str(exc)
                self.selector.addItem("试管架 · 配置加载失败", "")
            if self.shaker_inventory is not None:
                choices = self.shaker_choices.stations()
                if self.shaker_choices.load_error:
                    choices.append(("", "配置加载失败"))
                for key, label in choices:
                    self.selector.addItem(
                        label if label.startswith("振荡仪") else f"振荡仪 · {label}", key
                    )
                    self.selector.setItemData(self.selector.count() - 1, True, _SHAKER_ROLE)
            self._restore_selection()
        finally:
            self.selector.blockSignals(False)
        self._load()

    def _restore_selection(self) -> None:
        for row in range(self.selector.count()):
            if (
                self.selector.itemData(row) == self.station
                and bool(self.selector.itemData(row, _SHAKER_ROLE)) == self._is_shaker
            ):
                self.selector.setCurrentIndex(row)
                break

    def _clear(self, message: str) -> None:
        self.station = self.selector.currentData() or ""
        self.geometry_record = self.baseline = None
        self.initial = []
        self.grid.load(0, [])
        self.description.setText(message)
        self._update_controls()

    def _load(self) -> None:
        station = self.selector.currentData()
        self._is_shaker = bool(self.selector.currentData(_SHAKER_ROLE))
        self.views.setCurrentIndex(1 if self._is_shaker else 0)
        if not station:
            error = self.shaker_choices.load_error if self._is_shaker else self._rack_error
            self._clear(
                error
                or "未配置工位。请检查当前 Profile 的 racks/stations.toml 或 shakers/stations.toml。"
            )
            return
        labels: list[tuple[str, str]] = []
        try:
            geometry: FourCornerRackGeometry | ShakerLayout
            if self._is_shaker:
                assert self.shaker_inventory is not None
                geometry = self.shaker_inventory.geometry(station)
                baseline = self.shaker_inventory.snapshot(station)
                labels = self.shaker_choices.taught_holes(station)
                if [key for key, _ in labels] != [hole.hole_id for hole in geometry.holes]:
                    raise ValueError("孔位配置已变更，请重启后核对")
            else:
                geometry = self.racks.geometry(station)
                baseline = self.racks.snapshot(station)
            size = geometry.slot_count
            initial: list[bool | None] = [None] * size
            if baseline is None:
                status = "尚未初始化，请按实物盘点"
            elif not baseline.matches_layout(geometry):
                status = "规格或示教已变更，请按新布局重新盘点全部孔位"
            elif not baseline.valid_for_size(size):
                status = "库存记录异常，请按实物重新盘点全部孔位"
            else:
                status = "已载入库存记录"
                initial = [slot == "1" for slot in baseline.slots]
                if baseline.pending is not None:
                    initial[baseline.pending] = None
                    status = f"第 {baseline.pending + 1} 孔有预留；停止任务并核对实物后再保存"
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            self._clear(f"无法载入 {station}：{exc}")
            return
        self.station, self.geometry_record, self.baseline = station, geometry, baseline
        self.initial = initial
        if isinstance(geometry, ShakerLayout):
            self.grid.load(1, initial.copy(), labels)
            layout_hint = f"{size} 个示教孔位  ·  按自动选孔顺序排列"
        else:
            self.rack_view.set_pitch(geometry.row_pitch_mm, geometry.column_pitch_mm)
            self.grid.load(geometry.columns, initial.copy())
            layout_hint = (
                f"{geometry.rows} 行 × {geometry.columns} 列  ·  四角示教 · 估算行距 / 列距 "
                f"{geometry.row_pitch_mm:g} / {geometry.column_pitch_mm:g} mm"
            )
        self.description.setText(f"{station}  ·  {layout_hint}\n{status}")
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
            self._restore_selection()
            self.selector.blockSignals(False)

    def _check_running(self) -> None:
        # Fast remote tasks may start and finish between two timer ticks.
        run_id = self._last_run_id() if self._last_run_id else ""
        running = self.running()
        if running != self.was_running or run_id != self._seen_run:
            self.was_running = running
            self._seen_run = run_id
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
        if isinstance(self.geometry_record, ShakerLayout) and not running and not unknown:
            inventory = "".join("1" if value else "0" for value in slots)
            layout = self.geometry_record

            def next_target(placing: bool) -> str:
                index = first_available_index(layout, inventory, placing=placing)
                if index is None:
                    return "已满" if placing else "已空"
                hole = layout.holes[index]
                return hole.coordinate or f"第 {index + 1} 孔"

            prefix = "草稿" if slots != self.initial else "下次"
            detail = f"{prefix}：放管 {next_target(True)}  /  取管 {next_target(False)}"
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
            self.grid.load(self.grid.columns, [occupied] * len(self.initial), self.grid.labels)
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
            if isinstance(geometry, ShakerLayout):
                assert self.shaker_inventory is not None
                self.shaker_inventory.save_reviewed(self.station, geometry, self.baseline, occupied)
            else:
                self.racks.save_reviewed(self.station, geometry, self.baseline, occupied)
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            show_warning(self, "库存未保存", str(exc))
            return
        self._load()
