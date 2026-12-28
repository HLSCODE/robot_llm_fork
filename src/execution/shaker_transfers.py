"""Validate shaker routes and preview their inventory effects without moving hardware."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
import sqlite3

from ..devices import ArmId
from ..domain.execution_plan import ExecutionPlan, iter_execution_steps
from ..domain.hole_inventory import select_hole_index, updated_slots
from ..domain.holes import AUTO_SHAKER_HOLE, require_bound_shaker_hole
from ..domain.models import ActionType
from ..persistence.hole_inventory import InventoryRequestError, ShakerInventory

_ROUTES = {
    "place": ("safe_in", "place", "release", "safe_out"),
    "pick": ("open", "safe_in", "pick", "grip", "lift", "safe_out"),
}


def shaker_arm(value: object) -> ArmId:
    if isinstance(value, ArmId):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"左臂", "左手"}:
        return ArmId.LEFT
    if normalized in {"右臂", "右手"}:
        return ArmId.RIGHT
    return ArmId.parse(value)


@dataclass(frozen=True, slots=True)
class ShakerStep:
    station_id: str
    operation: str
    hole_id: str
    arm: ArmId
    stage: str

    @classmethod
    def parse(cls, parameters: Mapping[str, object]) -> ShakerStep:
        require_bound_shaker_hole(parameters)

        def required(key: str) -> str:
            value = parameters.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"振荡仪取放缺少参数 {key}")
            return value.strip()

        return cls(
            required("station_id"),
            required("operation").lower(),
            required("hole_id"),
            shaker_arm(required("arm")),
            required("stage"),
        )

    @property
    def placing(self) -> bool:
        return self.operation == "place"

    def advance(self, expected: ShakerStep | None) -> ShakerStep | None:
        route = _ROUTES.get(self.operation)
        if route is None:
            raise ValueError(f"未知的振荡仪操作：{self.operation}")
        if expected is None:
            if self.stage != route[0]:
                raise ValueError(f"振荡仪 {self.operation} 必须从 {route[0]} 开始")
        elif self != expected:
            raise ValueError(
                f"振荡仪取放步骤不匹配：应执行 {expected.station_id} 的 {expected.stage}，"
                "同次取放各阶段的机械臂、操作和孔位选择必须一致"
            )
        next_index = route.index(self.stage) + 1
        return replace(self, stage=route[next_index]) if next_index < len(route) else None


def stock_for_transfer(inventory: ShakerInventory, name: str) -> str | None:
    layout = inventory.geometry(name)
    stock = inventory.checked_snapshot(name, layout)
    if stock is None:
        return None
    if stock.pending is not None:
        raise InventoryRequestError(
            "inventory_pending", f"振荡仪 {name} 有未完成的预留，请先核对实物并保存盘点"
        )
    return stock.slots


def require_shaker_stock(step: ShakerStep, slots: str | None) -> None:
    if slots is None and step.hole_id == AUTO_SHAKER_HOLE:
        raise InventoryRequestError(
            "not_ready", f"振荡仪 {step.station_id} 尚未初始化，请先在设备菜单中盘点库存"
        )


def check_shaker_plan(plan: ExecutionPlan, inventory: ShakerInventory) -> None:
    """Simulate all loops on per-station copies. Never bind @auto on a shared loop node."""
    pending: dict[str, ShakerStep | None] = {}
    snapshots: dict[str, str | None] = {}
    for identity, item in iter_execution_steps(plan):
        if item.definition.type is not ActionType.SHAKER_TRANSFER:
            continue
        step = ShakerStep.parse(item.definition.parameters)
        previous = pending.get(identity.branch_path)
        pending[identity.branch_path] = step.advance(previous)
        if previous is not None:
            continue
        name = step.station_id
        layout = inventory.geometry(name)
        if layout.arm != step.arm.value:
            raise ValueError(f"任务臂别与振荡仪 {name} 不符")
        number = layout.requested_number(step.hole_id)
        if name not in snapshots:
            try:
                snapshots[name] = stock_for_transfer(inventory, name)
            except (OSError, sqlite3.Error) as exc:
                raise InventoryRequestError("not_ready", f"无法读取振荡仪 {name} 库存") from exc
        slots = snapshots[name]
        require_shaker_stock(step, slots)
        if slots is None:
            # Existing explicit-hole workflows may not have opted into stock tracking yet.
            continue
        try:
            index = select_hole_index(layout, slots, step.placing, number)
        except ValueError as exc:
            raise InventoryRequestError("not_ready", f"振荡仪 {name}：{exc}") from exc
        snapshots[name] = updated_slots(slots, index, step.placing)
    for expected in pending.values():
        if expected is not None:
            raise ValueError(f"振荡仪 {expected.station_id} 取放不完整，缺少 {expected.stage} 阶段")
