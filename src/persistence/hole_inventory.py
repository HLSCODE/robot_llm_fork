"""Profile- and mode-local storage shared by rectangular racks and taught shakers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import sqlite3
from threading import Lock
import time
from uuid import uuid4

from ..domain.hole_inventory import InventoryLayout, ShakerLayout, select_hole_index, updated_slots
from ..domain.tube_rack import FourCornerRackGeometry


def _layout_json(geometry: InventoryLayout) -> str:
    data = asdict(geometry)
    if isinstance(geometry, FourCornerRackGeometry):
        # Keep the existing inventory format. Pick travel does not relocate any hole.
        del data["pick_extra_lift_mm"]
    return json.dumps(data)


class InventoryRequestError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class InventorySnapshot:
    geometry_json: str
    slots: str
    pending: int | None
    token: str | None

    def matches_layout(self, geometry: InventoryLayout) -> bool:
        try:
            stored = json.loads(self.geometry_json)
        except (TypeError, ValueError):
            return False
        return stored == json.loads(_layout_json(geometry))

    def valid_for_size(self, size: int) -> bool:
        if (
            not isinstance(self.slots, str)
            or len(self.slots) != size
            or set(self.slots) - {"0", "1"}
        ):
            return False
        if self.pending is None:
            return self.token is None
        return (
            type(self.pending) is int
            and 0 <= self.pending < size
            and isinstance(self.token, str)
            and bool(self.token)
        )


class StationInventory[Layout: InventoryLayout](ABC):
    """One layout per station. A lease spans physical work, not a SQL transaction."""

    def __init__(self, directory: Path, *, simulation: bool) -> None:
        self.directory = directory
        self.simulation = simulation
        self.database = directory / ("simulation.sqlite3" if simulation else "inventory.sqlite3")
        self._transfer_lock = Lock()
        self._transfer_stations: set[str] = set()
        self._transfer_guard = ExitStack()

    @abstractmethod
    def geometry(self, name: str) -> Layout: ...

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
                    "busy", "station inventory is being used by another operation"
                ) from exc
            yield

    @contextmanager
    def transfer_lease(self, stations: frozenset[str]) -> Iterator[None]:
        """Disjoint stations share one process-local guard against manual/external writes."""
        if not stations or not all(stations):
            raise ValueError("取放库存必须指定工位")
        with self._transfer_lock:
            if self._transfer_stations.intersection(stations):
                raise InventoryRequestError("busy", "该工位正在执行取放任务")
            if not self._transfer_stations:
                self._transfer_guard.enter_context(self.inventory_lease())
            self._transfer_stations.update(stations)
        try:
            yield
        finally:
            with self._transfer_lock:
                self._transfer_stations.difference_update(stations)
                if not self._transfer_stations:
                    self._transfer_guard.close()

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
        geometry: Layout,
        occupied: set[int],
        *,
        replace: bool = False,
    ) -> None:
        with self.inventory_lease(), self.transaction() as db:
            if not replace and self._snapshot(db, name) is not None:
                raise ValueError(
                    "inventory already exists; verify the physical station before reset"
                )
            self._write_inventory(db, name, geometry, occupied)

    def initialize_requested(
        self,
        name: str,
        geometry: Layout,
        occupied: set[int],
        *,
        principal: str,
        request_id: str,
        confirmed: bool,
        retention_seconds: float,
        max_records: int,
    ) -> bool:
        """Commit an inventory and its retry receipt together. Return True for a replay."""
        if isinstance(geometry, ShakerLayout):
            # A reordered or remapped shaker must not replay an old list of slot indexes.
            holes = [(slot.hole_id, slot.coordinate) for slot in geometry.holes]
            payload = json.dumps([name, holes, sorted(occupied), confirmed])
        else:
            # Preserve existing rack receipts across upgrades.
            payload = json.dumps(
                [name, geometry.rows, geometry.columns, sorted(occupied), confirmed]
            )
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
                raise InventoryRequestError("not_ready", "工位标定已变更，请重新核对")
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
        geometry: Layout,
        occupied: set[int],
    ) -> None:
        size = geometry.slot_count
        if any(type(index) is not int or not 0 <= index < size for index in occupied):
            raise ValueError("occupied hole is outside the station")
        slots = "".join("1" if index in occupied else "0" for index in range(size))
        db.execute(
            "INSERT OR REPLACE INTO racks (name,geometry,slots,pending,token) VALUES(?,?,?,NULL,NULL)",
            (name, _layout_json(geometry), slots),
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
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='racks'"
            ).fetchone():
                return None
            return self._snapshot(db, name)

    def checked_snapshot(self, name: str, geometry: Layout) -> InventorySnapshot | None:
        stock = self.snapshot(name)
        if stock is None:
            return None
        if not stock.matches_layout(geometry):
            raise InventoryRequestError("not_ready", f"{name} 标定已变更，请重新盘点库存")
        if not stock.valid_for_size(geometry.slot_count):
            raise InventoryRequestError("not_ready", f"{name} 库存数据无效，请重新盘点")
        return stock

    def save_reviewed(
        self,
        name: str,
        geometry: Layout,
        expected: InventorySnapshot | None,
        occupied: set[int],
    ) -> None:
        with self.inventory_lease(), self.transaction() as db:
            if self._snapshot(db, name) != expected or self.geometry(name) != geometry:
                raise ValueError("inventory or station calibration changed; reload and verify")
            self._write_inventory(db, name, geometry, occupied)

    def status(self, name: str) -> tuple[str, int | None]:
        snapshot = self.snapshot(name)
        if snapshot is None:
            raise ValueError("station inventory has not been initialized")
        return snapshot.slots, snapshot.pending

    def reserve(
        self,
        name: str,
        geometry: Layout,
        placing: bool,
        *,
        requested_index: int | None = None,
    ) -> tuple[int, str]:
        with self.transaction() as db:
            record = self._snapshot(db, name)
            if record is None:
                raise ValueError("initialize the station inventory first")
            if not record.matches_layout(geometry):
                raise ValueError("station calibration changed; reload and reinitialize inventory")
            if not record.valid_for_size(geometry.slot_count):
                raise ValueError("库存数据无效，请重新盘点")
            if record.pending is not None:
                raise ValueError(f"hole {record.pending + 1} is pending physical confirmation")
            index = select_hole_index(geometry, record.slots, placing, requested_index)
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
            if not 0 <= index < len(slots) or slots[index] != ("0" if placing else "1"):
                raise ValueError("预留孔位状态与取放操作不符，请重新核对实物")
            db.execute(
                "UPDATE racks SET slots=?,pending=NULL,token=NULL WHERE name=?",
                (updated_slots(slots, index, placing), name),
            )


class ShakerInventory(StationInventory[ShakerLayout]):
    """Use the same startup snapshot as the shaker motion handler."""

    def __init__(
        self, directory: Path, layouts: Mapping[str, ShakerLayout], *, simulation: bool
    ) -> None:
        super().__init__(directory, simulation=simulation)
        self._layouts = dict(layouts)

    def geometry(self, name: str) -> ShakerLayout:
        try:
            return self._layouts[name]
        except KeyError as exc:
            raise ValueError(f"未配置振荡仪工位 {name}") from exc
