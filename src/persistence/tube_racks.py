"""Load four-corner rack stations and keep a transactional inventory."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import tomllib

from ..domain.models import ActionDefinition, ActionType
from ..domain.pose import matmul, matrix_to_pose, pose_to_matrix
from ..domain.tube_rack import FourCornerRackGeometry, RackJointCalibration
from .hole_inventory import (
    InventoryRequestError as InventoryRequestError,
    InventorySnapshot as InventorySnapshot,
    StationInventory,
)
from .user_frames import UserFrames


@dataclass(frozen=True)
class RackTeachingUpdate:
    station: str
    geometry: FourCornerRackGeometry
    calibration: RackJointCalibration
    catalog: bytes


def _read_catalog(directory: Path) -> dict:
    with (directory / "stations.toml").open("rb") as stream:
        return tomllib.load(stream)


def _read_station_metadata(directory: Path) -> dict[str, dict]:
    """Read configured bindings without loading taught actions or inventory."""
    try:
        stations = _read_catalog(directory).get("stations", {})
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ValueError(f"无法读取试管架工位配置：{exc}") from exc
    if not isinstance(stations, dict):
        raise ValueError("stations must be a TOML table")
    for key, station in stations.items():
        if not isinstance(station, dict) or station.get("arm") not in ("left", "right"):
            raise ValueError(f"stations.{key}.arm must be left or right")
    return stations


def read_station_arms(directory: Path) -> dict[str, str]:
    return {key: station["arm"] for key, station in _read_station_metadata(directory).items()}


class TubeRacks(StationInventory[FourCornerRackGeometry]):
    """Profile-local rack catalog and inventory for four-corner stations."""

    def __init__(
        self,
        directory: Path,
        actions: Callable[[], Sequence[ActionDefinition]],
        *,
        simulation: bool,
        frames: UserFrames | None = None,
    ) -> None:
        super().__init__(directory, simulation=simulation)
        self.actions = actions
        self.frames = frames or UserFrames.for_profile(directory.parent, simulation)
        # Only the current GUI session can contribute to a new group of four.
        self._teaching: dict[str, dict[str, tuple[ActionDefinition, tuple[float, ...]]]] = {}
        self._teaching_catalog = b""

    def _catalog(self) -> dict:
        return _read_catalog(self.directory)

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

    def station_arms(self) -> dict[str, str]:
        return read_station_arms(self.directory)

    def station_choices(self) -> list[tuple[str, str]]:
        """Read station display metadata without teaching points or inventory."""
        choices: list[tuple[str, str]] = []
        for key, station in _read_station_metadata(self.directory).items():
            arm = station["arm"]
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
        return super().reserve(name, geometry, placing, requested_index=requested_index)
