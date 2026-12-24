"""Physical inventory layout and deterministic, side-effect-free hole selection."""

from __future__ import annotations

from dataclasses import dataclass

from .holes import AUTO_SHAKER_HOLE
from .tube_rack import FourCornerRackGeometry


@dataclass(frozen=True, slots=True)
class ShakerSlot:
    """Stable inventory identity, independent of editable display labels."""

    hole_id: str
    coordinate: str
    place_pose: tuple[float, ...]
    pick_pose: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class ShakerLayout:
    arm: str
    holes: tuple[ShakerSlot, ...]

    @property
    def slot_count(self) -> int:
        return len(self.holes)

    def index_at_visit(self, visit: int) -> int:
        """Only visit taught holes, in the order declared in stations.toml."""
        return visit

    def requested_number(self, hole_id: str) -> int | None:
        if hole_id == AUTO_SHAKER_HOLE:
            return None
        for number, hole in enumerate(self.holes, start=1):
            if hole.hole_id == hole_id:
                return number
        raise ValueError(f"未示教振荡仪孔位 {hole_id}")


type InventoryLayout = FourCornerRackGeometry | ShakerLayout


def first_available_index(geometry: InventoryLayout, slots: str, *, placing: bool) -> int | None:
    expected = "0" if placing else "1"
    for visit in range(geometry.slot_count):
        index = geometry.index_at_visit(visit)
        if slots[index] == expected:
            return index
    return None


def select_hole_index(
    geometry: InventoryLayout, slots: str, placing: bool, requested_index: int | None
) -> int:
    """Pure choice for both the whole-plan preview and the transactional reservation."""
    if len(slots) != geometry.slot_count or set(slots) - {"0", "1"}:
        raise ValueError("库存数据无效，请重新盘点")
    expected = "0" if placing else "1"
    if requested_index is not None:
        if type(requested_index) is not int:
            raise ValueError("requested hole must be an integer")
        if not 1 <= requested_index <= len(slots):
            raise ValueError(f"requested hole is outside 1..{len(slots)}")
        index = requested_index - 1
        if slots[index] != expected:
            if isinstance(geometry, ShakerLayout):
                hole = geometry.holes[index]
                reason = "已有管，不能放管" if placing else "为空，不能取管"
                raise ValueError(f"孔位 {hole.coordinate or hole.hole_id} {reason}")
            state = "empty" if placing else "occupied"
            raise ValueError(f"hole {requested_index} is not available; expected {state}")
        return index
    automatic = first_available_index(geometry, slots, placing=placing)
    if automatic is not None:
        return automatic
    if isinstance(geometry, ShakerLayout):
        raise ValueError("已满，没有可放管的空孔" if placing else "已空，没有可取的试管")
    raise ValueError("no empty hole" if placing else "no occupied tube")


def updated_slots(slots: str, index: int, placing: bool) -> str:
    return slots[:index] + ("1" if placing else "0") + slots[index + 1 :]
