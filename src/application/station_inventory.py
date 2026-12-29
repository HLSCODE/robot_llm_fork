"""Remote inventory views; never expose taught poses, reservation tokens or file paths."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ..domain.hole_inventory import InventoryLayout, ShakerLayout, first_available_index
from ..domain.holes import coordinate_at, occupied_indexes, taught_occupied_indexes
from ..persistence.hole_inventory import InventoryRequestError, InventorySnapshot
from ..persistence.tube_racks import TubeRacks

if TYPE_CHECKING:
    from ..execution.handlers.shaker import ShakerStation


def describe_stations(
    racks: TubeRacks | None, shakers: Mapping[str, ShakerStation]
) -> list[dict[str, Any]]:
    """Discovery does not require initialized stock or load rack motion data."""
    stations: list[dict[str, Any]] = []
    if racks is not None:
        for rack in racks.descriptions():
            stations.append(
                {
                    "type": "rack",
                    "id": rack.station_id,
                    "label": rack.label,
                    "arm": rack.arm,
                    "rows": rack.rows,
                    "columns": rack.columns,
                    "capacity": rack.rows * rack.columns,
                }
            )
    for name, shaker in shakers.items():
        stations.append(
            {
                "type": "shaker",
                "id": name,
                "label": shaker.label or name,
                "arm": shaker.arm.value,
                "capacity": len(shaker.holes),
                "coordinates": [
                    hole.coordinate_for(key) or None for key, hole in shaker.holes.items()
                ],
            }
        )
    return stations


def inventory_parameters(
    station: str, layout: InventoryLayout, *, initialize: bool, occupied: object
) -> tuple[dict[str, Any], set[int] | None]:
    """Bind coordinates to this exact layout. None means read; an empty set resets all holes."""
    if isinstance(layout, ShakerLayout):
        slots = {hole.coordinate: index for index, hole in enumerate(layout.holes)}
        if "" in slots or len(slots) != layout.slot_count:
            raise InventoryRequestError(
                "not_ready", f"振荡仪 {station} 的每个孔位都需要唯一的坐标，请检查示教配置"
            )
        metadata = {"shaker": station, "capacity": layout.slot_count, "coordinates": list(slots)}
        return metadata, taught_occupied_indexes(occupied, slots) if initialize else None

    metadata = {"rack": station, "rows": layout.rows, "columns": layout.columns}
    return metadata, occupied_indexes(occupied, layout.rows, layout.columns) if initialize else None


def stock_status(layout: InventoryLayout, stock: InventorySnapshot | None) -> dict[str, Any]:
    """Report both candidate holes from one checked snapshot, without reserving either."""
    if stock is None:
        return {"initialized": False, "next_pick": None, "next_place": None}

    def coordinate(index: int | None) -> str | None:
        if index is None:
            return None
        if isinstance(layout, ShakerLayout):
            return layout.holes[index].coordinate
        return coordinate_at(index, layout.columns)

    def candidate(placing: bool) -> str | None:
        if stock.pending is not None:
            return None
        return coordinate(first_available_index(layout, stock.slots, placing=placing))

    occupied = [coordinate(i) for i, slot in enumerate(stock.slots) if slot == "1"]
    return {
        "initialized": True,
        "occupied_count": len(occupied),
        "occupied": occupied,
        "pending": coordinate(stock.pending),
        "next_pick": candidate(False),
        "next_place": candidate(True),
    }
