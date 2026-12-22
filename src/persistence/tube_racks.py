"""Load four-corner rack stations and keep a transactional inventory."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import sqlite3
import tomllib
from uuid import uuid4

from ..domain.models import ActionDefinition, ActionType
from ..domain.pose import matmul, matrix_to_pose, pose_to_matrix
from ..domain.tube_rack import FourCornerRackGeometry
from .user_frames import UserFrames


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
        self.frames = frames or UserFrames.for_profile(directory.parent, simulation)
        self.database = directory / ("simulation.sqlite3" if simulation else "inventory.sqlite3")

    def _catalog(self) -> dict:
        with (self.directory / "stations.toml").open("rb") as stream:
            return tomllib.load(stream)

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
        for action in actions:
            if action.name in by_name:
                raise ValueError(f"duplicate taught action name: {action.name}")
            by_name[action.name] = action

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
        return FourCornerRackGeometry(
            arm,
            rows,
            columns,
            tuple(corners),
            clearance,
        )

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
                raise ValueError("rack inventory is being used by another operation") from exc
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
