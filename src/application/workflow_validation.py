"""Structural workflow validation independent of Qt and device state."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum

from ..domain.action_schema import validate_action_parameters
from ..domain.execution_plan import ExecutionPlan
from ..domain.parallel_resources import ParallelResourceValidator
from .workflow_start_dependencies import validate_start_dependencies
from ..domain.workflow import (
    WorkflowActionNode,
    WorkflowDocument,
    WorkflowLoopNode,
    WorkflowNode,
    WorkflowParallelNode,
    WorkflowSequence,
    WorkflowSubworkflowNode,
)


DEFAULT_MAX_EXPANDED_STEPS = 10_000
DEFAULT_MAX_NESTING_DEPTH = 32
DEFAULT_MAX_PARALLEL_BRANCHES = 8


class WorkflowIssueCode(str, Enum):
    EMPTY = "empty"
    DUPLICATE_NODE_ID = "duplicate_node_id"
    DUPLICATE_ENTRY_UUID = "duplicate_entry_uuid"
    DUPLICATE_ITEM_UUID = "duplicate_item_uuid"
    DUPLICATE_BRANCH_ID = "duplicate_branch_id"
    INVALID_ACTION = "invalid_action"
    INVALID_LOOP = "invalid_loop"
    INVALID_PARALLEL = "invalid_parallel"
    RESOURCE_CONFLICT = "resource_conflict"
    MISSING_DEPENDENCY = "missing_dependency"
    INVALID_SUBWORKFLOW = "invalid_subworkflow"
    EXPANSION_LIMIT = "expansion_limit"
    NESTING_LIMIT = "nesting_limit"
    ROBOT_PROFILE_MISMATCH = "robot_profile_mismatch"
    INVALID_OUTPUT = "invalid_output"


@dataclass(frozen=True, slots=True)
class WorkflowValidationIssue:
    code: WorkflowIssueCode
    message: str
    node_id: str = ""
    field: str = ""


def empty_container_issues(root: WorkflowSequence) -> Iterator[WorkflowValidationIssue]:
    """Empty slots are valid in editor drafts, not in saved or executable tasks."""
    pending = [root]
    while pending:
        for node in pending.pop().children:
            if isinstance(node, WorkflowParallelNode):
                for number, branch in enumerate(node.branches, 1):
                    if not branch.body.children:
                        label = branch.name or f"分支 {number}"
                        yield WorkflowValidationIssue(
                            WorkflowIssueCode.INVALID_PARALLEL,
                            f"并行分支不能为空：{label}，请添加节点",
                            node_id=node.node_id,
                            field="branches",
                        )
                    pending.append(branch.body)
            elif isinstance(node, (WorkflowLoopNode, WorkflowSubworkflowNode)):
                if isinstance(node, WorkflowLoopNode) and not node.body.children:
                    yield WorkflowValidationIssue(
                        WorkflowIssueCode.INVALID_LOOP,
                        "循环块至少需要一个子节点",
                        node_id=node.node_id,
                        field="body.children",
                    )
                pending.append(node.body)


@dataclass(frozen=True, slots=True)
class WorkflowValidationResult:
    issues: tuple[WorkflowValidationIssue, ...]
    expanded_step_count: int

    @property
    def valid(self) -> bool:
        return not self.issues


@dataclass(slots=True)
class _ValidationState:
    issues: list[WorkflowValidationIssue]
    node_ids: set[str]
    entry_uuids: set[str]
    item_uuids: set[str]
    branch_ids: set[str]
    expected_robot_profile_id: str


class WorkflowValidator:
    """Validate the canonical recursive control-flow tree and action snapshots."""

    def __init__(
        self,
        *,
        max_expanded_steps: int = DEFAULT_MAX_EXPANDED_STEPS,
        max_nesting_depth: int = DEFAULT_MAX_NESTING_DEPTH,
        max_parallel_branches: int = DEFAULT_MAX_PARALLEL_BRANCHES,
        expected_robot_profile_id: str = "",
    ) -> None:
        self._max_expanded_steps = _positive_int(
            max_expanded_steps,
            "max_expanded_steps",
        )
        self._max_nesting_depth = _positive_int(
            max_nesting_depth,
            "max_nesting_depth",
        )
        self._max_parallel_branches = _positive_int(
            max_parallel_branches,
            "max_parallel_branches",
        )
        self._expected_robot_profile_id = expected_robot_profile_id.strip().lower()

    def validate(self, document: WorkflowDocument) -> WorkflowValidationResult:
        state = _ValidationState(
            [], set(), set(), set(), set(), self._expected_robot_profile_id
        )
        if (
            self._expected_robot_profile_id
            and document.robot_profile_id != self._expected_robot_profile_id
        ):
            state.issues.append(WorkflowValidationIssue(
                WorkflowIssueCode.ROBOT_PROFILE_MISMATCH,
                "工作流 Robot Profile 不匹配: "
                f"{document.robot_profile_id} != {self._expected_robot_profile_id}",
                field="robot_profile_id",
            ))
        if not document.root.children:
            state.issues.append(WorkflowValidationIssue(
                WorkflowIssueCode.EMPTY,
                "工作流至少需要一个动作、循环块、并行块或子流程",
            ))
        state.issues.extend(empty_container_issues(document.root))
        expanded = self._validate_sequence(document.root, state, depth=0)
        if expanded > self._max_expanded_steps:
            state.issues.append(WorkflowValidationIssue(
                WorkflowIssueCode.EXPANSION_LIMIT,
                f"工作流展开后包含 {expanded} 个步骤，超过限制 "
                f"{self._max_expanded_steps}",
            ))
        if not state.issues:
            try:
                plan = ExecutionPlan.from_entries(document.to_entries())
            except ValueError as error:
                state.issues.append(WorkflowValidationIssue(WorkflowIssueCode.INVALID_OUTPUT, str(error), field="output"))
            else:
                if state.branch_ids:
                    try:
                        validate_start_dependencies(plan)
                    except ValueError as error:
                        state.issues.append(WorkflowValidationIssue(
                            WorkflowIssueCode.MISSING_DEPENDENCY, str(error),
                        ))
                    for conflict in ParallelResourceValidator().check(plan.root):
                        state.issues.append(WorkflowValidationIssue(
                            WorkflowIssueCode.RESOURCE_CONFLICT, conflict.message,
                            node_id=conflict.parallel_id, field="branches",
                        ))
        return WorkflowValidationResult(tuple(state.issues), expanded)

    def _validate_sequence(
        self,
        sequence: WorkflowSequence,
        state: _ValidationState,
        *,
        depth: int,
    ) -> int:
        if depth > self._max_nesting_depth:
            state.issues.append(WorkflowValidationIssue(
                WorkflowIssueCode.NESTING_LIMIT,
                f"工作流嵌套深度超过限制 {self._max_nesting_depth}",
            ))
            return 0
        return sum(
            self._validate_node(node, state, depth=depth)
            for node in sequence.children
        )

    def _validate_node(
        self,
        node: WorkflowNode,
        state: _ValidationState,
        *,
        depth: int,
    ) -> int:
        self._register_unique(
            node.node_id,
            state.node_ids,
            WorkflowIssueCode.DUPLICATE_NODE_ID,
            "节点 ID 重复",
            node.node_id,
            state.issues,
        )
        if isinstance(node, WorkflowActionNode):
            self._validate_action(node, state)
            self._register_unique(
                node.item_uuid,
                state.entry_uuids,
                WorkflowIssueCode.DUPLICATE_ENTRY_UUID,
                "序列条目 UUID 重复",
                node.node_id,
                state.issues,
            )
            return 1
        if isinstance(node, WorkflowLoopNode):
            return self._validate_loop(node, state, depth=depth + 1)
        if isinstance(node, WorkflowParallelNode):
            return self._validate_parallel(node, state, depth=depth + 1)
        return self._validate_subworkflow(node, state, depth=depth + 1)

    def _validate_subworkflow(
        self,
        node: WorkflowSubworkflowNode,
        state: _ValidationState,
        *,
        depth: int,
    ) -> int:
        self._register_unique(
            node.subworkflow_uuid,
            state.entry_uuids,
            WorkflowIssueCode.DUPLICATE_ENTRY_UUID,
            "序列条目 UUID 重复",
            node.node_id,
            state.issues,
        )
        if not node.body.children:
            state.issues.append(WorkflowValidationIssue(
                WorkflowIssueCode.INVALID_SUBWORKFLOW,
                "子流程至少需要一个子节点",
                node_id=node.node_id,
                field="body.children",
            ))
        return self._validate_sequence(node.body, state, depth=depth)

    def _validate_loop(
        self,
        node: WorkflowLoopNode,
        state: _ValidationState,
        *,
        depth: int,
    ) -> int:
        self._register_unique(
            node.loop_uuid,
            state.entry_uuids,
            WorkflowIssueCode.DUPLICATE_ENTRY_UUID,
            "序列条目 UUID 重复",
            node.node_id,
            state.issues,
        )
        if node.repeat_count < 2:
            state.issues.append(WorkflowValidationIssue(
                WorkflowIssueCode.INVALID_LOOP,
                "循环次数必须是至少为 2 的整数",
                node_id=node.node_id,
                field="repeat_count",
            ))
        body_steps = self._validate_sequence(node.body, state, depth=depth)
        return body_steps * max(node.repeat_count, 0)

    def _validate_parallel(
        self,
        node: WorkflowParallelNode,
        state: _ValidationState,
        *,
        depth: int,
    ) -> int:
        self._register_unique(
            node.parallel_uuid,
            state.entry_uuids,
            WorkflowIssueCode.DUPLICATE_ENTRY_UUID,
            "序列条目 UUID 重复",
            node.node_id,
            state.issues,
        )
        branch_count = len(node.branches)
        if not 2 <= branch_count <= self._max_parallel_branches:
            state.issues.append(WorkflowValidationIssue(
                WorkflowIssueCode.INVALID_PARALLEL,
                "并行块分支数必须在 2 到 "
                f"{self._max_parallel_branches} 之间",
                node_id=node.node_id,
                field="branches",
            ))
        expanded = 0
        for branch in node.branches:
            self._register_unique(
                branch.branch_id,
                state.branch_ids,
                WorkflowIssueCode.DUPLICATE_BRANCH_ID,
                "并行分支 ID 重复",
                node.node_id,
                state.issues,
            )
            expanded += self._validate_sequence(
                branch.body,
                state,
                depth=depth,
            )
        return expanded

    @staticmethod
    def _validate_action(
        node: WorkflowActionNode,
        state: _ValidationState,
    ) -> None:
        WorkflowValidator._register_unique(
            node.item_uuid,
            state.item_uuids,
            WorkflowIssueCode.DUPLICATE_ITEM_UUID,
            "动作 UUID 重复",
            node.node_id,
            state.issues,
        )
        definition = node.definition
        if (
            state.expected_robot_profile_id
            and definition.robot_profile_id != state.expected_robot_profile_id
        ):
            state.issues.append(WorkflowValidationIssue(
                WorkflowIssueCode.ROBOT_PROFILE_MISMATCH,
                "动作 Robot Profile 不匹配: "
                f"{definition.robot_profile_id} != {state.expected_robot_profile_id}",
                node_id=node.node_id,
                field="definition.robot_profile_id",
            ))
        if not definition.id.strip() or not definition.name.strip():
            state.issues.append(WorkflowValidationIssue(
                WorkflowIssueCode.INVALID_ACTION,
                "动作 ID 和名称不能为空",
                node_id=node.node_id,
            ))
        validation = validate_action_parameters(
            definition.type,
            definition.parameters,
            apply_defaults=True,
            reject_unknown=True,
        )
        state.issues.extend(
            WorkflowValidationIssue(
                WorkflowIssueCode.INVALID_ACTION,
                issue.message,
                node_id=node.node_id,
                field=issue.field,
            )
            for issue in validation.issues
        )

    @staticmethod
    def _register_unique(
        value: str,
        seen: set[str],
        code: WorkflowIssueCode,
        label: str,
        node_id: str,
        issues: list[WorkflowValidationIssue],
    ) -> None:
        if value in seen:
            issues.append(WorkflowValidationIssue(
                code,
                f"{label}: {value}",
                node_id=node_id,
            ))
        seen.add(value)


def _positive_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{label} must be a positive integer")
    return value
