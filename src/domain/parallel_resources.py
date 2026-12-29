"""Whole-plan resource exclusions shared by branch and saved-task admission."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations

from .action_schema import simulates_meniscus
from .arm_names import normalize_arm_name
from .execution_plan import (
    ExecutionAction,
    ExecutionLoop,
    ExecutionParallel,
    ExecutionSequence,
    ExecutionSubworkflow,
)
from .models import ActionDefinition, ActionType, SequenceEntry


_BOTH_ARMS = ("arm:left", "arm:right")
_LABELS = {
    "arm:left": "左机械臂",
    "arm:right": "右机械臂",
    "camera": "相机",
    "robot-system": "机械臂系统（当前配置不允许双臂并行）",
    "station:centrifuge": "离心机",
    "relay-bank": "继电器",
}


def _arm_keys(value: object) -> tuple[str, ...]:
    if not str(value or "").strip():
        return _BOTH_ARMS
    arm = normalize_arm_name(str(value))
    return (f"arm:{arm}",) if arm in {"left", "right"} else _BOTH_ARMS


def _claims(action: ActionDefinition, racks: Mapping[str, str]) -> tuple[str, ...]:
    """Use the same arm selectors as the handlers, never action names or tool IDs."""
    kind, params = action.type, action.parameters
    if kind is ActionType.MOVE:
        target = str(params.get("目标", "机械臂")).strip()
        if target == "阵列孔位":
            rack = str(params.get("rack", "")).strip()
            # An editor may not have a local catalog. Resolve again at submission.
            arms = _arm_keys(racks[rack]) if rack in racks else ()
            return (*arms, f"rack:{rack}")
        if target in ("机械臂", "机械臂相对"):
            return _arm_keys(params.get("臂", "左"))
        return _BOTH_ARMS
    if kind is ActionType.BASE_MOVE:
        return _BOTH_ARMS
    if kind is ActionType.TRAJECTORY:
        return _arm_keys(params.get("robot", "robot1"))
    if kind is ActionType.VISION_MENISCUS:
        return () if simulates_meniscus(params) else ("camera",)
    if kind is ActionType.VISION_RELOCALIZE:
        return (*_arm_keys(params.get("arm", "left")), "camera")
    tool = str(params.get("tool_id") or "").strip()
    tools = (f"tool:{tool}",) if tool else ()
    if kind is ActionType.VISION_CAPTURE:
        return (*_arm_keys(params.get("目标机械臂", "robot1")), "camera", *tools)
    if kind is ActionType.CHANGE_GUN:
        # The controller's tool-rack arm is deployment-specific. The action
        # "arm" field only identifies the pipette used during tool release.
        return (*_BOTH_ARMS, *tools)
    if kind is ActionType.CENTRIFUGE_TRANSFER:
        return (*_arm_keys(params.get("arm")), "station:centrifuge", *tools)
    if kind is ActionType.SHAKER_TRANSFER:
        station = str(params.get("station_id", "")).strip()
        return (*_arm_keys(params.get("arm")), f"shaker:{station}", *tools)
    if kind is ActionType.MANIPULATE:
        executor = str(params.get("执行器", "快换手")).strip()
        if executor == "右臂转圈注液":
            return ("arm:right", *tools)
        if executor in ("夹爪", "吸液枪", "快换手"):
            return (*_arm_keys(params.get("arm")), *tools)
        if executor == "继电器":
            return ("relay-bank",)
    return ()


@dataclass(frozen=True, slots=True)
class ResourceUse:
    path: str
    node_ids: tuple[str, ...]

    @classmethod
    def summarize(cls, uses: list[ResourceUse]) -> ResourceUse:
        """One concise diagnostic, with every affected card available for highlighting."""
        if len(uses) == 1:
            return uses[0]
        nodes = tuple(dict.fromkeys(uid for use in uses for uid in use.node_ids))
        return cls(f"{uses[0].path} 等 {len(uses)} 个动作", nodes)


@dataclass(frozen=True, slots=True)
class ParallelConflict:
    parallel_id: str
    branch_ids: tuple[str, str]
    resource_id: str
    first: ResourceUse
    second: ResourceUse

    @property
    def message(self) -> str:
        label = _LABELS.get(self.resource_id, self.resource_id)
        return f"并行资源冲突：{label}。{self.first.path} 与 {self.second.path} 不能并行"


class ParallelResourceValidator:
    """Compare whole sibling branches, not the order in which workers might finish."""

    def __init__(
        self,
        *,
        rack_arms_reader: Callable[[], Mapping[str, str]] | None = None,
        require_rack_arm: bool = False,
        extra_claims: Callable[[ActionDefinition], tuple[str, ...]] | None = None,
    ) -> None:
        self._rack_arms_reader = rack_arms_reader
        self._require_rack_arm = require_rack_arm
        self._extra_claims = extra_claims

    def check_entries(self, entries: Sequence[SequenceEntry]) -> tuple[ParallelConflict, ...]:
        return self.check(ExecutionSequence.from_entries(entries))

    def check(self, root: ExecutionSequence) -> tuple[ParallelConflict, ...]:
        return self.analyze(root, include_root=False)[0]

    def analyze(
        self, root: ExecutionSequence, *, include_root: bool = True,
    ) -> tuple[tuple[ParallelConflict, ...], frozenset[str]]:
        """Collect the union of claims without expanding loop iterations.

        Editors only need branches. A remote task must also reserve the serial
        prefix/suffix and every nested child, even before its first movement.
        """
        conflicts: list[ParallelConflict] = []
        racks: Mapping[str, str] | None = None

        def visit(
            body: ExecutionSequence, path: str, parents: tuple[str, ...]
        ) -> dict[str, list[ResourceUse]]:
            nonlocal racks
            uses: dict[str, list[ResourceUse]] = {}

            def include(child: dict[str, list[ResourceUse]]) -> None:
                if path:
                    for key, locations in child.items():
                        uses.setdefault(key, []).extend(locations)

            for node in body.children:
                if isinstance(node, ExecutionAction):
                    action = node.item.definition
                    extra = self._extra_claims(action) if self._extra_claims else ()
                    if path:
                        if (
                            action.type is ActionType.MOVE
                            and str(action.parameters.get("目标")).strip() == "阵列孔位"
                        ):
                            if racks is None:
                                racks = self._rack_arms_reader() if self._rack_arms_reader else {}
                            rack = str(action.parameters.get("rack", "")).strip()
                            if self._require_rack_arm and rack not in racks:
                                raise ValueError(f"并行执行无法确定试管架 {rack} 所用的机械臂")
                        use = ResourceUse(path + action.name, (*parents, node.item.uuid))
                        for key in dict.fromkeys((*extra, *_claims(action, racks or {}))):
                            uses.setdefault(key, []).append(use)
                    continue
                if isinstance(node, (ExecutionLoop, ExecutionSubworkflow)):
                    name = "循环" if isinstance(node, ExecutionLoop) else node.name
                    uid = node.loop_id if isinstance(node, ExecutionLoop) else node.subworkflow_id
                    nested = visit(node.body, path + name + " → " if path else "", (*parents, uid))
                    include(nested)
                    continue
                assert isinstance(node, ExecutionParallel)
                branches = [
                    (branch.branch_id, visit(
                        branch.body,
                        f"{path}分支 {index}" + (f"「{branch.name}」" if branch.name else "") + " → ",
                        (*parents, node.parallel_id),
                    ))
                    for index, branch in enumerate(node.branches, 1)
                ]
                for (left_id, left), (right_id, right) in combinations(branches, 2):
                    for key in left:
                        if key in right:
                            conflicts.append(ParallelConflict(
                                node.parallel_id, (left_id, right_id), key,
                                ResourceUse.summarize(left[key]),
                                ResourceUse.summarize(right[key]),
                            ))
                for _, branch_uses in branches:
                    include(branch_uses)
            return uses

        uses = visit(root, "任务 → " if include_root else "", ())
        return tuple(conflicts), frozenset(uses)
