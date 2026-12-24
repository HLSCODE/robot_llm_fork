"""Load four-corner rack stations and keep a transactional inventory."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
import tomllib
from uuid import uuid4

from ..domain.models import ActionDefinition, ActionType
from ..domain.pose import matmul, matrix_to_pose, pose_to_matrix
from ..domain.tube_rack import FourCornerRackGeometry, RackJointCalibration
from .user_frames import UserFrames


class InventoryRequestError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RackTeachingUpdate:
    station: str
    geometry: FourCornerRackGeometry
    calibration: RackJointCalibration
    catalog: bytes


@dataclass(frozen=True)
class InventorySnapshot:
    geometry_json: str
    slots: str
    pending: int | None
    token: str | None

    def matches_layout(self, geometry: FourCornerRackGeometry) -> bool:
        return json.loads(self.geometry_json) == json.loads(json.dumps(asdict(geometry)))


class TubeRacks:
    """Profile-local rack catalog and inventory for four-corner stations."""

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
        self.simulation = simulation
        self.frames = frames or UserFrames.for_profile(directory.parent, simulation)
        self.database = directory / ("simulation.sqlite3" if simulation else "inventory.sqlite3")
        # Only the current GUI session can contribute to a new group of four.
        self._teaching: dict[str, dict[str, tuple[ActionDefinition, tuple[float, ...]]]] = {}
        self._teaching_catalog = b""

    def _catalog(self) -> dict:
        with (self.directory / "stations.toml").open("rb") as stream:
            return tomllib.load(stream)

    def teaching_station(self, action_name: str) -> str | None:
        """Only an existing, unambiguous hardware KeepJA corner can be re-taught."""
        if self.simulation or not (self.directory / "stations.toml").is_file():
            return None
        matches = [
            name for name, station in self._catalog().get("stations", {}).items()
            if "keep_ja" in station and action_name in station.get("corner_actions", ())
        ]
        if len(matches) > 1:
            raise ValueError("多个七轴工位共用该角点，无法单独更新标定")
        return matches[0] if matches else None

    def stage_corner(
        self, rack: str, saved: ActionDefinition, joints: tuple[float, ...] | None,
    ) -> RackTeachingUpdate | None:
        """Collect accepted reads only. A manual edit invalidates that corner's sample."""
        if self.teaching_station(saved.name) != rack:
            raise ValueError("当前动作不属于该真机工位的七轴标定")
        source = (self.directory / "stations.toml").read_bytes()
        if source != self._teaching_catalog:
            self._teaching.clear()
            self._teaching_catalog = source
        samples = self._teaching.setdefault(rack, {})
        if joints is None:
            samples.pop(saved.name, None)
            return None
        samples[saved.name] = (deepcopy(saved), joints)
        return self._teaching_update(rack)

    def teaching_count(self, rack: str) -> int:
        return len(self._teaching.get(rack, {}))

    def _teaching_update(self, rack: str) -> RackTeachingUpdate | None:
        samples = self._teaching.get(rack, {})
        if self.simulation or len(samples) != 4:
            return None
        names = self._catalog()["stations"][rack]["corner_actions"]
        actions = {a.name: a for a in self.actions()}
        for name, (saved, _) in list(samples.items()):
            if actions.get(name) != saved:
                del samples[name]
        if len(samples) != 4 or set(samples) != set(names):
            return None
        geometry, old = self.station(rack)
        if old is None:
            raise ValueError("缺少七轴标定配置")
        updated = replace(
            old, world_y_offset_mm=0.0,
            corner_joints_deg=tuple(samples[name][1] for name in names),
        )
        return RackTeachingUpdate(rack, geometry, updated, self._teaching_catalog)

    def confirm_teaching(self, update: RackTeachingUpdate) -> Path:
        """Install a reviewed, FK-checked set, retaining the previous file for recovery."""
        import tomlkit

        path = self.directory / "stations.toml"
        with self.inventory_lease():
            if path.read_bytes() != update.catalog or self._teaching_update(update.station) != update:
                raise ValueError("工位配置或角点已变更，请重新读取四角")
            document = tomlkit.parse(update.catalog.decode("utf-8"))
            table = document["stations"][update.station]["keep_ja"]
            angles = [list(q) for q in update.calibration.corner_joints_deg]
            rows = tomlkit.array().multiline(True)
            rows.extend(angles)
            table["corner_joints_deg"] = rows
            table["world_y_offset_mm"] = 0.0
            content = tomlkit.dumps(document).encode("utf-8")
            expected = tomllib.loads(update.catalog.decode("utf-8"))
            expected["stations"][update.station]["keep_ja"].update(
                corner_joints_deg=angles, world_y_offset_mm=0.0,
            )
            if tomllib.loads(content.decode("utf-8")) != expected:
                raise ValueError("更新后工位配置与预期不符，已取消写入")
            backup = path.with_name(f"stations-{time.time_ns()}.toml.bak")
            backup.write_bytes(update.catalog)
            stream = tempfile.NamedTemporaryFile(dir=self.directory, delete=False)
            temporary = Path(stream.name)
            try:
                with stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                if path.read_bytes() != update.catalog:
                    raise ValueError("写入前工位配置已变更，请重新核对")
                shutil.copymode(path, temporary)
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
            del self._teaching[update.station]
            self._teaching_catalog = content
            return backup

    def station_choices(self) -> list[tuple[str, str]]:
        """Read station display metadata without teaching points or inventory."""
        try:
            stations = self._catalog().get("stations", {})
        except FileNotFoundError:
            return []
        if not isinstance(stations, dict):
            raise ValueError("stations must be a TOML table")
        choices: list[tuple[str, str]] = []
        for key, station in stations.items():
            if not isinstance(station, dict):
                raise ValueError(f"stations.{key} must be a TOML table")
            arm = station.get("arm")
            if arm not in ("left", "right"):
                raise ValueError(f"stations.{key}.arm must be left or right")
            label = station.get("label", key)
            if not isinstance(label, str):
                raise ValueError(f"stations.{key}.label must be text")
            side = "左臂" if arm == "left" else "右臂"
            choices.append((str(key), f"{label.strip() or key}（{side}）"))
        counts = Counter(display for _, display in choices)
        return [
            (key, display if counts[display] == 1 else f"{display} · {key}")
            for key, display in choices
        ]

    def geometry(self, rack: str) -> FourCornerRackGeometry:
        return self.station(rack)[0]

    def station(self, rack: str) -> tuple[FourCornerRackGeometry, RackJointCalibration | None]:
        """Load both parts of a calibration from the same catalog snapshot."""
        catalog = self._catalog()
        try:
            station = catalog["stations"][rack]
            spec = catalog["specs"][station["spec"]]
            arm = station["arm"]
        except KeyError as exc:
            raise ValueError(f"rack {rack} configuration is missing {exc}") from exc
        if arm not in {"left", "right"}:
            raise ValueError(f"rack {rack}.arm must be left or right")

        legacy_station_fields = {
            "origin_action",
            "row_action",
            "column_action",
            "row_direction_deg",
            "column_direction_deg",
            "user_frame",
        }
        legacy_spec_fields = {"row_pitch_mm", "column_pitch_mm"}
        if legacy_station_fields.intersection(station) or legacy_spec_fields.intersection(spec):
            raise ValueError(
                f"rack {rack} uses the removed pitch-based array configuration; "
                "configure four corner_actions instead"
            )

        corner_names = station.get("corner_actions")
        if (
            not isinstance(corner_names, list)
            or len(corner_names) != 4
            or any(not isinstance(name, str) or not name.strip() for name in corner_names)
        ):
            raise ValueError(
                f"rack {rack} must define corner_actions in order: "
                "A1, first-row-last, last-row-first, last-row-last"
            )

        expected_arm = {"left": "左", "right": "右"}[arm]
        actions = self.actions()
        by_name: dict[str, ActionDefinition] = {}
        for taught in actions:
            if taught.name in by_name:
                raise ValueError(f"duplicate taught action name: {taught.name}")
            by_name[taught.name] = taught

        corners: list[tuple[float, ...]] = []
        for action_name in corner_names:
            action = by_name.get(action_name)
            if action is None:
                raise ValueError(f"missing taught rack action: {action_name}")
            parameters = action.parameters
            if (
                action.type is not ActionType.MOVE
                or parameters.get("目标", "机械臂") != "机械臂"
                or parameters.get("模式") != "move_l"
                or parameters.get("臂") != expected_arm
                or (parameters.get("补偿") or {}).get("mode", "none") != "none"
            ):
                raise ValueError(
                    f"rack taught action {action_name} must be an un-compensated "
                    f"linear point for the {arm} arm"
                )
            pose = parameters.get("点位")
            if isinstance(pose, str):
                try:
                    pose = json.loads(pose)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"rack taught action {action_name} has invalid pose") from exc
            if (
                not isinstance(pose, (list, tuple))
                or len(pose) != 6
                or any(type(value) not in (int, float) for value in pose)
            ):
                raise ValueError(f"rack taught action {action_name} must contain six pose values")
            point_frame = parameters.get("user_frame") or ""
            if point_frame:
                pose = matrix_to_pose(
                    matmul(
                        self.frames.matrix(str(point_frame), arm),
                        pose_to_matrix(tuple(float(value) for value in pose)),
                    )
                )
            corners.append(tuple(float(value) for value in pose))

        try:
            rows = int(spec["rows"])
            columns = int(spec["columns"])
            clearance = float(station["clearance_mm"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                f"rack {rack} must define spec.rows, spec.columns and clearance_mm"
            ) from exc
        geometry = FourCornerRackGeometry(
            arm,
            rows,
            columns,
            tuple(corners),
            clearance,
        )
        if "keep_ja" not in station:
            return geometry, None
        data = station["keep_ja"]
        try:
            calibration = RackJointCalibration(
                tuple(tuple(q) for q in data["corner_joints_deg"]),
                data["world_y_offset_mm"],
                max_velocity_percent=data["max_velocity_percent"],
                controller_acceleration_percent=data["controller_acceleration_percent"],
                entry_joints_deg=tuple(data.get("entry_joints_deg", ())),
            )
        except (KeyError, TypeError) as exc:
            raise ValueError(f"试管架 {rack} 的 keep_ja 示教配置不完整") from exc
        if arm == "left" and not calibration.entry_joints_deg:
            raise ValueError(f"左臂试管架 {rack} 缺少夹取前置位 entry_joints_deg")
        return geometry, calibration

    @contextmanager
    def inventory_lease(self) -> Iterator[None]:
        """Exclude manual reconciliation and transfers during inventory writes."""
        self.directory.mkdir(parents=True, exist_ok=True)
        with closing(
            sqlite3.connect(self.database.with_suffix(".lease"), timeout=0, check_same_thread=False)
        ) as lock:
            try:
                lock.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                raise InventoryRequestError(
                    "busy", "rack inventory is being used by another operation"
                ) from exc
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
        self,
        name: str,
        geometry: FourCornerRackGeometry,
        occupied: set[int],
        *,
        replace: bool = False,
    ) -> None:
        with self.inventory_lease(), self.transaction() as db:
            if not replace and self._snapshot(db, name) is not None:
                raise ValueError("inventory already exists; verify the physical rack before reset")
            self._write_inventory(db, name, geometry, occupied)

    def initialize_requested(
        self,
        name: str,
        geometry: FourCornerRackGeometry,
        occupied: set[int],
        *,
        principal: str,
        request_id: str,
        confirmed: bool,
        retention_seconds: float,
        max_records: int,
    ) -> bool:
        """Commit an inventory and its retry receipt together. Return True for a replay."""
        payload = json.dumps([name, geometry.rows, geometry.columns, sorted(occupied), confirmed])
        with self.inventory_lease(), self.transaction() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS inventory_requests ("
                "principal TEXT, request_id TEXT, payload TEXT, created REAL, "
                "PRIMARY KEY(principal, request_id))"
            )
            previous = db.execute(
                "SELECT payload FROM inventory_requests WHERE principal=? AND request_id=?",
                (principal, request_id),
            ).fetchone()
            if previous is not None:
                if previous[0] != payload:
                    raise InventoryRequestError(
                        "request_conflict", "同一 request_id 不能设置不同库存"
                    )
                return True
            current = self._snapshot(db, name)
            if current is not None:
                if current.pending is not None:
                    raise InventoryRequestError(
                        "inventory_pending", "存在未完成的预留，请先在设备端核对实物"
                    )
                if not confirmed:
                    raise InventoryRequestError(
                        "confirmation_required", "覆盖已有库存需要 confirmed=true"
                    )
            if self.geometry(name) != geometry:
                raise InventoryRequestError("not_ready", "试管架标定已变更，请重新核对")
            now = time.time()
            db.execute("DELETE FROM inventory_requests WHERE created<?", (now - retention_seconds,))
            if db.execute("SELECT COUNT(*) FROM inventory_requests").fetchone()[0] >= max_records:
                raise InventoryRequestError("history_full", "库存写入回执已满")
            self._write_inventory(db, name, geometry, occupied)
            db.execute(
                "INSERT INTO inventory_requests VALUES (?,?,?,?)",
                (principal, request_id, payload, now),
            )
            return False

    @staticmethod
    def _write_inventory(
        db: sqlite3.Connection,
        name: str,
        geometry: FourCornerRackGeometry,
        occupied: set[int],
    ) -> None:
        size = geometry.rows * geometry.columns
        if any(not 0 <= index < size for index in occupied):
            raise ValueError("occupied hole is outside the rack")
        slots = "".join("1" if index in occupied else "0" for index in range(size))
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
        uri = self.database.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='racks'"
            ).fetchone():
                return None
            return self._snapshot(db, name)

    def checked_snapshot(
        self, name: str, geometry: FourCornerRackGeometry
    ) -> InventorySnapshot | None:
        stock = self.snapshot(name)
        if stock is None:
            return None
        if not stock.matches_layout(geometry):
            raise InventoryRequestError("not_ready", f"{name} 标定已变更，请重新盘点库存")
        size = geometry.rows * geometry.columns
        if len(stock.slots) != size or set(stock.slots) - {"0", "1"}:
            raise InventoryRequestError("not_ready", f"{name} 库存数据无效，请重新盘点")
        return stock

    def save_reviewed(
        self,
        name: str,
        geometry: FourCornerRackGeometry,
        expected: InventorySnapshot | None,
        occupied: set[int],
    ) -> None:
        with self.inventory_lease(), self.transaction() as db:
            if self._snapshot(db, name) != expected or self.geometry(name) != geometry:
                raise ValueError("inventory or rack calibration changed; reload and verify")
            self._write_inventory(db, name, geometry, occupied)

    def status(self, name: str) -> tuple[str, int | None]:
        snapshot = self.snapshot(name)
        if snapshot is None:
            raise ValueError("rack inventory has not been initialized")
        return snapshot.slots, snapshot.pending

    def reserve(
        self,
        name: str,
        geometry: FourCornerRackGeometry,
        placing: bool,
        *,
        requested_index: int | None = None,
    ) -> tuple[int, str]:
        if self.teaching_count(name):
            raise ValueError(f"试管架 {name} 的四角七轴标定尚未确认，暂不能预留")
        with self.transaction() as db:
            record = db.execute(
                "SELECT geometry,slots,pending FROM racks WHERE name=?", (name,)
            ).fetchone()
            if record is None:
                raise ValueError("initialize the rack inventory first")
            layout, slots, pending = record
            if pending is not None:
                raise ValueError(f"hole {pending + 1} is pending physical confirmation")
            if json.loads(layout) != json.loads(json.dumps(asdict(geometry))):
                raise ValueError("rack calibration changed; reload and reinitialize inventory")
            expected = "0" if placing else "1"
            if requested_index is not None:
                if type(requested_index) is not int:
                    raise ValueError("requested hole must be an integer")
                if not 1 <= requested_index <= len(slots):
                    raise ValueError(f"requested hole is outside 1..{len(slots)}")
                index = requested_index - 1
                if slots[index] != expected:
                    state = "empty" if placing else "occupied"
                    raise ValueError(f"hole {requested_index} is not available; expected {state}")
            else:
                visit_order = [
                    geometry.index_at_visit(visit)
                    for visit in range(len(slots))
                ]
                index = next(
                    (candidate for candidate in visit_order if slots[candidate] == expected),
                    -1,
                )
                if index < 0:
                    raise ValueError("no empty hole" if placing else "no occupied tube")
            token = uuid4().hex
            db.execute(
                "UPDATE racks SET pending=?,token=? WHERE name=?",
                (index, token, name),
            )
            return index, token

    def finish(self, name: str, index: int, token: str, placing: bool) -> None:
        with self.transaction() as db:
            row = db.execute(
                "SELECT slots FROM racks WHERE name=? AND pending=? AND token=?",
                (name, index, token),
            ).fetchone()
            if row is None:
                raise ValueError("pending hole reservation is invalid or expired")
            slots = row[0]
            db.execute(
                "UPDATE racks SET slots=?,pending=NULL,token=NULL WHERE name=?",
                (slots[:index] + ("1" if placing else "0") + slots[index + 1 :], name),
            )
