"""Narrow, per-run overrides for saved workflows. Never edit a stored action."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ..domain.action_schema import MENISCUS_MISSING_POLICIES
from ..domain.execution_plan import ExecutionPlan, iter_execution_steps
from ..domain.holes import (
    AUTO_SHAKER_HOLE,
    hole_number,
    normalize_coordinate,
    require_bound_shaker_hole,
)
from ..domain.models import ActionDefinition, ActionType
from ..persistence.hole_inventory import InventoryRequestError, ShakerInventory
from ..persistence.tube_racks import TubeRacks

if TYPE_CHECKING:
    from ..execution.handlers.shaker import ShakerStation


def normalize_arguments(arguments: Mapping[str, Any] | None) -> dict[str, Any]:
    if arguments is None:
        return {}
    if set(arguments) - {"hole", "holes", "on_not_detected"}:
        raise ValueError("不支持的任务参数")
    result: dict[str, Any] = {}
    if "hole" in arguments:
        if "holes" in arguments:
            raise ValueError("hole 和 holes 不能同时使用")
        result["hole"] = normalize_coordinate(arguments["hole"])
    if "holes" in arguments:
        values = arguments["holes"]
        if (
            not isinstance(values, dict)
            or not values
            or any(not isinstance(key, str) or not key.strip() for key in values)
        ):
            raise ValueError("holes 需要提供工位 ID 到孔位坐标的映射")
        result["holes"] = {key: normalize_coordinate(value) for key, value in values.items()}
    if "on_not_detected" in arguments:
        policy = arguments["on_not_detected"]
        if not isinstance(policy, str) or policy not in MENISCUS_MISSING_POLICIES:
            raise ValueError("on_not_detected 仅支持 refill、sufficient 或 unknown")
        result["on_not_detected"] = policy
    return result


def _bind_rack(
    racks: TubeRacks, station: str, coordinate: str, actions: list[ActionDefinition]
) -> None:
    geometry = racks.geometry(station)
    number = hole_number(coordinate, geometry.rows, geometry.columns)
    # Check even the destination before starting a transfer. The handler still
    # reserves against live stock under the inventory lease at execution time.
    stock = racks.checked_snapshot(station, geometry)
    if stock is None:
        raise InventoryRequestError("not_ready", f"请先核对并初始化 {station} 库存")
    if stock.pending is not None:
        raise InventoryRequestError("inventory_pending", f"{station} 存在未完成的孔位预留")
    occupied = stock.slots[number - 1] == "1"
    for action in actions:
        params = action.parameters
        params["hole"] = number
        placing = params["direction"] == "放管"
        if params["stage"] == "预留" and placing == occupied:
            reason = "已有管，不能放管" if placing else "为空，不能取管"
            raise InventoryRequestError("not_ready", f"{station} 的 {coordinate} {reason}")
        if params["stage"] == "完成":
            occupied = placing


def bind_task_arguments(
    plan: ExecutionPlan,
    arguments: dict[str, Any],
    racks: TubeRacks | None,
    shakers: Mapping[str, ShakerStation],
    shaker_inventory: ShakerInventory | None = None,
) -> None:
    """Modify only the compiler's isolated snapshots before readiness and submission."""
    stations: dict[str, list[ActionDefinition]] = {}
    measurements: list[ActionDefinition] = []
    for _, item in iter_execution_steps(plan):
        action = item.definition
        params = action.parameters
        if action.type is ActionType.MOVE and params.get("目标") == "阵列孔位":
            stations.setdefault(params["rack"], []).append(action)
        elif action.type is ActionType.SHAKER_TRANSFER:
            if "hole" not in arguments and params["station_id"] not in arguments.get("holes", {}):
                require_bound_shaker_hole(params)
            stations.setdefault(params["station_id"], []).append(action)
        elif action.type is ActionType.VISION_MENISCUS:
            measurements.append(action)

    selected = arguments.get("holes", {})
    if "hole" in arguments:
        if len(stations) != 1:
            raise ValueError("hole 仅适用于恰好含一个孔位工位的任务，多工位请用 holes")
        selected = {next(iter(stations)): arguments["hole"]}
    for station, coordinate in selected.items():
        actions = stations.get(station)
        if not actions or len({a.type for a in actions}) != 1:
            raise ValueError(f"任务未引用工位 {station} 或该工位 ID 有歧义")
        if actions[0].type is ActionType.MOVE:
            if racks is None:
                raise ValueError("未配置试管架服务")
            _bind_rack(racks, station, coordinate, actions)
        else:
            shaker = shakers.get(station)
            if shaker is None:
                raise ValueError(f"未配置振荡仪工位 {station}")
            hole_id = shaker.hole_at(coordinate)
            # An override must not turn an automatic route into an untracked legacy route.
            if any(a.parameters.get("hole_id") == AUTO_SHAKER_HOLE for a in actions):
                if shaker_inventory is None or shaker_inventory.snapshot(station) is None:
                    raise InventoryRequestError(
                        "not_ready", f"振荡仪 {station} 尚未初始化，请先在设备菜单中盘点库存"
                    )
            for action in actions:
                if action.parameters["arm"] != shaker.arm.value:
                    raise ValueError(f"任务臂别与振荡仪 {station} 不符")
                action.parameters["hole_id"] = hole_id
    if "on_not_detected" in arguments:
        if not measurements:
            raise ValueError("该任务没有离心管液面检测节点")
        for action in measurements:
            action.parameters["on_not_detected"] = arguments["on_not_detected"]
