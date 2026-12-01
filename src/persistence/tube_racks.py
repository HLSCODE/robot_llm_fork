"""Load named rack stations and keep a transactional, profile-local inventory."""

from __future__ import annotations

from collections.abc import Callable, Sequence, Iterator
from collections import Counter
from contextlib import contextmanager, closing
from dataclasses import asdict, dataclass
from math import atan2, degrees, hypot, isfinite
from pathlib import Path
import json
import sqlite3
import tomllib
from uuid import uuid4

from ..domain.models import ActionType, ActionDefinition
from ..domain.pose import matmul, matrix_to_pose, pose_to_matrix
from ..domain.tube_rack import RackGeometry, FramedRackGeometry
from ..domain.user_frame import point_in_user_frame
from .user_frames import UserFrames


@dataclass(frozen=True)
class InventorySnapshot:
    geometry_json: str
    slots: str
    pending: int | None
    token: str | None

    def matches_layout(self, geometry: RackGeometry) -> bool:
        return json.loads(self.geometry_json) == json.loads(json.dumps(asdict(geometry)))


class TubeRacks:
    def __init__(
        self,
        directory: Path,
        actions: Callable[[], Sequence[ActionDefinition]],
        *,
        simulation: bool,
        frames: UserFrames | None = None,
    ) -> None:
        self.directory = directory
        self.actions = actions
        self.frames = frames or UserFrames.for_profile(directory.parent, simulation)
        self.database = directory / ("simulation.sqlite3" if simulation else "inventory.sqlite3")

    def _catalog(self) -> dict:
        with (self.directory / "stations.toml").open("rb") as stream:
            return tomllib.load(stream)

    def station_choices(self) -> list[tuple[str, str]]:
        """Read display metadata only; no teaching points or inventory are required."""
        try:
            stations = self._catalog().get("stations", {})
        except FileNotFoundError:
            return []
        if not isinstance(stations, dict):
            raise ValueError("stations 必须是 TOML 表")
        choices = []
        for key, station in stations.items():
            if not isinstance(station, dict):
                raise ValueError(f"stations.{key} 必须是 TOML 表")
            arm = station.get("arm")
            if arm not in ("left", "right"):
                raise ValueError(f"stations.{key}.arm 必须是 left 或 right")
            label = station.get("label", key)
            if not isinstance(label, str):
                raise ValueError(f"stations.{key}.label 必须是文本")
            side = "左臂" if arm == "left" else "右臂"
            choices.append((key, f"{label.strip() or key}（{side}）"))
        counts = Counter(display for _, display in choices)
        return [(key, display if counts[display] == 1 else f"{display} · {key}")
                for key, display in choices]

    def geometry(self, rack: str) -> RackGeometry:
        catalog = self._catalog()
        try:
            station = catalog["stations"][rack]
            spec = catalog["specs"][station["spec"]]
            arm = station["arm"]
            actions = self.actions()
            transform = None
            frame_id = station.get("user_frame")
            if "user_frame" in station:
                if not isinstance(frame_id, str) or not frame_id:
                    raise ValueError("user_frame 必须指定标定版本")
                if "row_direction_deg" in station or "column_direction_deg" in station:
                    raise ValueError("user_frame 不能与基座方向角同时使用")
                if ("row_action" in station) != ("column_action" in station):
                    raise ValueError("使用 user_frame 示教行列方向时必须同时配置 row_action 和 column_action")
                transform = self.frames.matrix(frame_id, arm)

            def taught(key: str) -> tuple[tuple[float, ...], str]:
                matches = [a for a in actions if a.name == station[key]]
                if len(matches) != 1:
                    raise ValueError(f"缺少唯一示教动作: {station[key]}")
                a = matches[0]
                p = a.parameters
                if (
                    a.type is not ActionType.MOVE
                    or p.get("目标", "机械臂") != "机械臂"
                    or p.get("模式") not in {"move_j", "move_l"}
                    or p.get("臂") != {"left": "左", "right": "右"}.get(arm)
                    or (p.get("补偿") or {}).get("mode", "none") != "none"
                ):
                    raise ValueError(f"{a.name} 必须是同一机械臂的未补偿绝对笛卡尔点位")
                pose = p["点位"]
                if isinstance(pose, str):
                    pose = json.loads(pose)
                if (
                    not isinstance(pose, (list, tuple))
                    or len(pose) != 6
                    or not all(type(v) in (int, float) and isfinite(v) for v in pose)
                ):
                    raise ValueError(f"{a.name} 必须包含六个有限的笛卡尔位姿分量")
                point_frame = p.get("user_frame") or ""
                if point_frame and point_frame != frame_id:
                    raise ValueError(f"{a.name} 必须使用设备默认参考系或工位指定的标定版本")
                return tuple(pose), point_frame

            origin, origin_frame = taught("origin_action")
            plane_origin = origin[:3]
            if transform is not None:
                if origin_frame:
                    origin = tuple(matrix_to_pose(matmul(transform, pose_to_matrix(origin))))
                else:
                    plane_origin = point_in_user_frame(origin, transform)

            def direction(axis: str) -> float:
                if f"{axis}_action" not in station:
                    return station[f"{axis}_direction_deg"]
                if f"{axis}_direction_deg" in station:
                    raise ValueError(f"{axis} 方向不能同时由角度和示教点指定")
                point, point_frame = taught(f"{axis}_action")
                if not point_frame and transform is not None:
                    point = point_in_user_frame(point, transform)
                dx, dy, dz = (point[i] - plane_origin[i] for i in range(3))
                if hypot(dx, dy) < 0.001 or abs(dz) > 0.002:
                    raise ValueError("方向示教点须与首孔在同一架面内（高度差 ≤ 2 mm），且相距至少 1 mm")
                return degrees(atan2(dy, dx))

            if transform is not None:
                if "column_action" in station:
                    row_angle, column_angle = direction("row"), direction("column")
                else:
                    # Frame-only stations historically use the calibration origin as A1.
                    origin = tuple(axis[3] for axis in transform[:3]) + origin[3:]
                    row_angle, column_angle = 90.0, 0.0
                return FramedRackGeometry(
                    arm, spec["rows"], spec["columns"], spec["row_pitch_mm"], spec["column_pitch_mm"],
                    origin, row_angle, column_angle, station["clearance_mm"],
                    frame_id, tuple(tuple(r) for r in transform),
                )

            return RackGeometry(
                arm,
                spec["rows"],
                spec["columns"],
                spec["row_pitch_mm"],
                spec["column_pitch_mm"],
                origin,
                direction("row"),
                direction("column"),
                station["clearance_mm"],
            )
        except KeyError as exc:
            raise ValueError(f"试管架 {rack} 配置缺少 {exc}") from exc

    @contextmanager
    def inventory_lease(self) -> Iterator[None]:
        """Exclude manual reconciliation and other processes during physical transfers."""
        self.directory.mkdir(parents=True, exist_ok=True)
        with closing(
            sqlite3.connect(self.database.with_suffix(".lease"), timeout=0, check_same_thread=False)
        ) as lock:
            try:
                lock.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                raise ValueError("试管架库存正在被另一项操作使用") from exc
            yield

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self.directory.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS racks (name TEXT PRIMARY KEY, geometry TEXT NOT NULL, "
                "slots TEXT NOT NULL, pending INTEGER, token TEXT)"
            )
            yield db

    def initialize(
        self, name: str, geometry: RackGeometry, occupied: set[int], *, replace: bool = False
    ) -> None:
        with self.inventory_lease(), self.transaction() as db:
            if not replace and self._snapshot(db, name) is not None:
                raise ValueError("已有库存；请先核对现场，再显式重置")
            self._write_inventory(db, name, geometry, occupied)

    @staticmethod
    def _write_inventory(
        db: sqlite3.Connection, name: str, geometry: RackGeometry, occupied: set[int],
    ) -> None:
        size = geometry.rows * geometry.columns
        if any(not 0 <= i < size for i in occupied):
            raise ValueError("占用孔位超出范围")
        slots = "".join("1" if i in occupied else "0" for i in range(size))
        db.execute(
            "INSERT OR REPLACE INTO racks (name,geometry,slots,pending,token) VALUES(?,?,?,NULL,NULL)",
            (name, json.dumps(asdict(geometry)), slots),
        )

    @staticmethod
    def _snapshot(db: sqlite3.Connection, name: str) -> InventorySnapshot | None:
        row = db.execute(
            "SELECT geometry,slots,pending,token FROM racks WHERE name=?", (name,)
        ).fetchone()
        return InventorySnapshot(*row) if row is not None else None

    def snapshot(self, name: str) -> InventorySnapshot | None:
        if not self.database.is_file():
            return None
        # Looking at an uninitialized rack must not create a database or
        # acquire a writer lock while a workflow is updating another rack.
        uri = self.database.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='racks'").fetchone():
                return None
            return self._snapshot(db, name)

    def save_reviewed(
        self, name: str, geometry: RackGeometry, expected: InventorySnapshot | None, occupied: set[int],
    ) -> None:
        """Never overwrite a transfer, another editor's changes, or a new calibration."""
        with self.inventory_lease(), self.transaction() as db:
            if self._snapshot(db, name) != expected or self.geometry(name) != geometry:
                raise ValueError("库存或工位配置已变化，请重新载入并核对")
            self._write_inventory(db, name, geometry, occupied)

    def status(self, name: str) -> tuple[str, int | None]:
        snapshot = self.snapshot(name)
        if snapshot is None:
            raise ValueError("试管架库存尚未初始化")
        return snapshot.slots, snapshot.pending

    def reserve(self, name: str, geometry: RackGeometry, placing: bool) -> tuple[int, str]:
        with self.transaction() as db:
            record = db.execute(
                "SELECT geometry,slots,pending FROM racks WHERE name=?", (name,)
            ).fetchone()
            if record is None:
                raise ValueError("请先初始化试管架库存")
            layout, slots, pending = record
            if pending is not None:
                raise ValueError(f"第 {pending + 1} 孔仍被占用或待人工确认")
            if json.loads(layout) != json.loads(json.dumps(asdict(geometry))):
                raise ValueError("试管架规格或示教已变更，请重新核对库存")
            index = slots.find("0" if placing else "1")
            if index < 0:
                raise ValueError("架上没有空孔" if placing else "架上没有试管")
            token = uuid4().hex
            db.execute("UPDATE racks SET pending=?,token=? WHERE name=?", (index, token, name))
            return index, token

    def finish(self, name: str, index: int, token: str, placing: bool) -> None:
        with self.transaction() as db:
            row = db.execute(
                "SELECT slots FROM racks WHERE name=? AND pending=? AND token=?",
                (name, index, token),
            ).fetchone()
            if row is None:
                raise ValueError("孔位预留已失效")
            slots = row[0]
            db.execute(
                "UPDATE racks SET slots=?,pending=NULL,token=NULL WHERE name=?",
                (slots[:index] + ("1" if placing else "0") + slots[index + 1 :], name),
            )
