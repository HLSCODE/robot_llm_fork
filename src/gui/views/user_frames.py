"""Manage calibrated frames without activating them or moving hardware."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QLabel, QPushButton, QWidget

from ...persistence.user_frames import UserFrames
from ..app_dialogs import AppDialog, ask_confirmation, ask_text, show_warning


class FrameDialog(AppDialog):
    def __init__(
        self,
        frames: UserFrames,
        arm: str,
        *,
        points: list[list[float]] | None,
        simulation: bool,
        parent: QWidget,
    ) -> None:
        super().__init__(parent)
        self.frames = frames
        self.points = points
        self.start_teaching = False
        self.teach_target = ""
        self.setWindowTitle("用户坐标系 · " + ("仿真" if simulation else "真机"))
        self.arm = QComboBox()
        self.arm.addItem("左臂", "left")
        self.arm.addItem("右臂", "right")
        self.arm.setCurrentIndex(self.arm.findData(arm))
        self.arm.setEnabled(points is None)
        self.items = QComboBox()
        self.detail = QLabel()
        self.detail.setWordWrap(True)
        self.detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        for widget in (self.arm, self.items, self.detail):
            self.content_layout.addWidget(widget)
        commands = (
            [("保存标定", self.save)]
            if points is not None
            else [("新建：前往示教", self.teach), ("重新标定所选坐标系", self.recalibrate),
                  ("重命名", self.rename), ("归档", self.archive)]
        )
        for text, handler in commands:
            button = QPushButton(text)
            button.clicked.connect(handler)
            self.content_layout.addWidget(button)
        self.arm.currentIndexChanged.connect(self.refresh)
        self.items.currentIndexChanged.connect(self.describe)
        self.refresh()

    def refresh(self) -> None:
        self.items.clear()
        if self.points is not None:
            self.items.addItem("新建坐标系", "")
        try:
            for key, label in self.frames.choices(self.arm.currentData()):
                self.items.addItem(label, key)
        except (ValueError, OSError) as exc:
            self.detail.setText(str(exc))
            return
        self.describe()

    def describe(self) -> None:
        key = self.items.currentData()
        if not key:
            self.detail.setText(
                "保存三个采点为新坐标系。" if self.points is not None else "该臂尚无可选坐标系。"
            )
            return
        try:
            matrix = self.frames.matrix(key, self.arm.currentData())
        except (ValueError, OSError) as exc:
            self.detail.setText(str(exc))
            return
        origin = ", ".join(f"{row[3] * 1000:.2f}" for row in matrix[:3])
        self.detail.setText(
            f'原点（mm）：{origin}\n工位配置：user_frame = "{key}"\n'
            "重新采点后保存为新版本，不改变已有引用。"
        )

    def teach(self) -> None:
        self.start_teaching = True
        self.accept()

    def recalibrate(self) -> None:
        if key := self.items.currentData():
            self.teach_target = key
            self.teach()

    def save(self) -> None:
        if self.points is None:
            return
        key = self.items.currentData() or ""
        label = self.items.currentText()
        if key:
            if not ask_confirmation(self, "新增标定版本", f"为 {label} 保存新版本？已有引用不变。"):
                return
        else:
            label, ok = ask_text(self, "新建用户坐标系", "名称：")
            if not ok:
                return
        try:
            self.frames.save(self.arm.currentData(), label, self.points, previous=key)
        except (ValueError, OSError) as exc:
            show_warning(self, "保存失败", str(exc))
            return
        self.accept()

    def rename(self) -> None:
        if key := self.items.currentData():
            name, ok = ask_text(self, "重命名坐标系", "新名称：")
            if ok:
                self._manage(key, name)

    def archive(self) -> None:
        if (key := self.items.currentData()) and ask_confirmation(
            self, "归档坐标系", "从新建动作的选项中移除？已保存动作和工位仍可引用原标定。"
        ):
            self._manage(key, None)

    def _manage(self, key: str, name: str | None) -> None:
        try:
            self.frames.manage(key, new_name=name)
        except (ValueError, OSError) as exc:
            show_warning(self, "修改失败", str(exc))
        self.refresh()
