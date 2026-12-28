"""Check branch-local transfer lifetimes before any worker can move."""

from ..domain.execution_plan import ExecutionPlan, iter_execution_steps
from ..domain.models import ActionType
from .handlers.centrifuge import CENTRIFUGE_ROUTES
from .shaker_transfers import ShakerStep


def check_parallel_transfers(plan: ExecutionPlan) -> None:
    """No branch may inherit or export a partially executed transfer."""
    pending: dict[tuple[str, str], tuple[tuple[object, ...], str]] = {}
    shaker: dict[str, ShakerStep | None] = {}
    for identity, item in iter_execution_steps(plan):
        if not (scope := identity.branch_path):
            continue
        action = item.definition
        params = action.parameters
        if action.type is ActionType.SHAKER_TRANSFER:
            step = ShakerStep.parse(params)
            shaker[scope] = step.advance(shaker.get(scope))
            continue
        if action.type is ActionType.CENTRIFUGE_TRANSFER:
            label = "离心机"
            route = CENTRIFUGE_ROUTES.get(str(params.get("route")), ())
            binding = (params.get("arm"), params.get("route"))
        elif action.type is ActionType.MOVE and params.get("目标") == "阵列孔位":
            label = "试管架"
            route = ("预留", "到孔上方", "下探", "抬升", "完成")
            binding = (params.get("rack"), params.get("direction"))
        else:
            continue
        key = scope, label
        stage = str(params.get("stage"))
        if not route or pending.get(key, (binding, route[0])) != (binding, stage):
            raise ValueError(f"并行分支中的{label}步骤不匹配：{action.name}，请在同一分支完成取放")
        index = route.index(stage) + 1
        if index < len(route):
            pending[key] = binding, route[index]
        else:
            del pending[key]
    for (_, label), (_, stage) in pending.items():
        raise ValueError(f"并行分支中的{label}取放未完成，缺少 {stage} 阶段")
    for expected in shaker.values():
        if expected is not None:
            raise ValueError(f"并行分支中的振荡仪取放未完成，缺少 {expected.stage} 阶段")
