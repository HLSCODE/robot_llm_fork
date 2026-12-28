from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from dataclasses import replace
from enum import Enum
import logging
from pathlib import Path
from threading import RLock
from typing import Protocol
from uuid import uuid4

from ..observability.crash_diagnostics import record_stage

from ..domain.models import (
    ActionDefinition,
    LoopBlock,
    ParallelBlock,
    SequenceEntry,
    SequenceItem,
    SequenceItemStatus,
    SubworkflowBlock,
    sequence_entry_from_dict,
)
from ..domain.workflow import WorkflowDocument
from ..domain.parallel_resources import ParallelConflict, ParallelResourceValidator
from .workflow_validation import empty_container_issues


logger = logging.getLogger(__name__)


class CompositionChangeType(str, Enum):
    ACTIONS = "actions"
    TASKS = "tasks"
    SEQUENCE = "sequence"


@dataclass(frozen=True, slots=True)
class CompositionEvent:
    change_type: CompositionChangeType
    revision: int
    change_revision: int
    origin: str


@dataclass(frozen=True, slots=True)
class TaskSummary:
    name: str
    step_count: int
    allow_remote: bool = False


class CompositionRevisionConflict(RuntimeError):
    """Raised when a stale editor attempts to replace shared state."""


class CompositionRepository(Protocol):
    @property
    def robot_profile_id(self) -> str: ...

    @property
    def workflows_directory(self) -> Path: ...

    def load_actions(self) -> list[ActionDefinition]: ...

    def save_actions(
        self,
        actions: Sequence[ActionDefinition],
    ) -> None: ...

    def list_workflow_names(self) -> tuple[str, ...]: ...

    def load_workflow(
        self,
        workflow_name: str,
    ) -> WorkflowDocument | None: ...

    def save_workflow(
        self,
        workflow_name: str,
        document: WorkflowDocument,
    ) -> str: ...

    def delete_workflow(self, workflow_name: str) -> bool: ...

    def update_workflow_properties(
        self, workflow_name: str, new_name: str, document: WorkflowDocument,
    ) -> str: ...

    def rename_workflow(
        self,
        workflow_name: str,
        new_workflow_name: str,
    ) -> tuple[str, str]: ...

    def load_workflow_draft(self) -> WorkflowDocument | None: ...

    def save_workflow_draft(self, document: WorkflowDocument) -> None: ...

    def delete_workflow_draft(self) -> bool: ...


CompositionListener = Callable[[CompositionEvent], None]
Unsubscribe = Callable[[], None]


class CompositionService:
    """Own actions, tasks, and the shared in-memory composition sequence."""

    def __init__(
        self, repository: CompositionRepository, *,
        rack_arms_reader: Callable[[], Mapping[str, str]] | None = None,
    ) -> None:
        self._repository = repository
        self._rack_arms_reader = rack_arms_reader
        self._robot_profile_id = repository.robot_profile_id
        self._lock = RLock()
        self._actions = [
            _clone_action(action)
            for action in repository.load_actions()
        ]
        self._sequence: list[SequenceEntry] = []
        self._revision = 0
        self._change_revisions = {
            change_type: 0
            for change_type in CompositionChangeType
        }
        self._listeners: dict[str, CompositionListener] = {}

    @property
    def workflows_directory(self) -> Path:
        return self._repository.workflows_directory

    @property
    def robot_profile_id(self) -> str:
        return self._robot_profile_id

    def scope_workflow(self, document: WorkflowDocument) -> WorkflowDocument:
        """Bind unscoped editor nodes to this repository's Robot Profile."""
        return _profiled_workflow(document, self._robot_profile_id)

    def parallel_conflicts(self, entries: Sequence[SequenceEntry]) -> tuple[ParallelConflict, ...]:
        return ParallelResourceValidator(rack_arms_reader=self._rack_arms_reader).check_entries(entries)

    def _check_saved_containers(self, document: WorkflowDocument) -> None:
        empty = next(empty_container_issues(document.root), None)
        if empty is not None:
            raise ValueError(empty.message)
        conflicts = self.parallel_conflicts(document.to_entries())
        if conflicts:
            raise ValueError(conflicts[0].message)

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    @property
    def sequence_revision(self) -> int:
        with self._lock:
            return self._change_revisions[
                CompositionChangeType.SEQUENCE
            ]

    def subscribe(
        self,
        listener: CompositionListener,
    ) -> Unsubscribe:
        token = uuid4().hex
        with self._lock:
            self._listeners[token] = listener

        def unsubscribe() -> None:
            with self._lock:
                self._listeners.pop(token, None)

        return unsubscribe

    def list_actions(self) -> tuple[ActionDefinition, ...]:
        with self._lock:
            return tuple(
                _clone_action(action)
                for action in self._actions
            )

    def get_action(self, action_id: str) -> ActionDefinition:
        with self._lock:
            action = self._find_action_unlocked(action_id)
            return _clone_action(action)

    def create_action(
        self,
        action: ActionDefinition,
        *,
        origin: str,
    ) -> ActionDefinition:
        record_stage("action.validate.begin", action_id=action.id)
        stored = _validated_action(action, self._robot_profile_id)
        record_stage("action.validate.end", action_id=action.id)
        with self._lock:
            if any(
                existing.id == stored.id
                for existing in self._actions
            ):
                raise ValueError(
                    f"action id already exists: {stored.id}"
                )
            updated_actions = [
                *self._actions,
                stored,
            ]
            record_stage("action.persist.begin", action_id=stored.id, count=len(updated_actions))
            self._repository.save_actions(updated_actions)
            record_stage("action.persist.end", action_id=stored.id)
            self._actions = updated_actions
            event = self._next_event_unlocked(
                CompositionChangeType.ACTIONS,
                origin,
            )
        record_stage("action.notify.begin", action_id=stored.id)
        self._notify(event)
        record_stage("action.notify.end", action_id=stored.id)
        return _clone_action(stored)

    def update_action(
        self,
        action_id: str,
        action: ActionDefinition,
        *,
        origin: str,
    ) -> ActionDefinition:
        replacement = _clone_action(action)
        replacement.id = _required_text(action_id, "action id")
        replacement = _validated_action(replacement, self._robot_profile_id)
        with self._lock:
            target_index = self._find_action_index_unlocked(action_id)
            updated_actions = list(self._actions)
            updated_actions[target_index] = replacement
            self._repository.save_actions(updated_actions)
            self._actions = updated_actions
            event = self._next_event_unlocked(
                CompositionChangeType.ACTIONS,
                origin,
            )
        self._notify(event)
        return _clone_action(replacement)

    def delete_action(
        self,
        action_id: str,
        *,
        origin: str,
    ) -> ActionDefinition:
        with self._lock:
            target_index = self._find_action_index_unlocked(action_id)
            removed = self._actions[target_index]
            updated_actions = [
                action
                for index, action in enumerate(self._actions)
                if index != target_index
            ]
            self._repository.save_actions(updated_actions)
            self._actions = updated_actions
            event = self._next_event_unlocked(
                CompositionChangeType.ACTIONS,
                origin,
            )
        self._notify(event)
        return _clone_action(removed)

    def sequence_entries(self) -> tuple[SequenceEntry, ...]:
        with self._lock:
            return tuple(_clone_entry(entry) for entry in self._sequence)

    def flattened_sequence(self) -> tuple[SequenceItem, ...]:
        with self._lock:
            return tuple(_flatten_entries(self._sequence))

    def replace_sequence(
        self,
        entries: Sequence[SequenceEntry],
        *,
        origin: str,
        expected_revision: int | None = None,
    ) -> tuple[SequenceEntry, ...]:
        replacement = [
            _profiled_pending_entry(entry, self._robot_profile_id)
            for entry in entries
        ]
        with self._lock:
            current_revision = self._change_revisions[
                CompositionChangeType.SEQUENCE
            ]
            if (
                expected_revision is not None
                and expected_revision != current_revision
            ):
                raise CompositionRevisionConflict(
                    "sequence changed since it was displayed: "
                    f"expected revision {expected_revision}, "
                    f"current revision {current_revision}"
                )
            self._sequence = replacement
            event = self._next_event_unlocked(
                CompositionChangeType.SEQUENCE,
                origin,
            )
        self._notify(event)
        return self.sequence_entries()

    def append_sequence(
        self,
        entries: Sequence[SequenceEntry],
        *,
        origin: str,
    ) -> tuple[SequenceEntry, ...]:
        additions = [
            _profiled_pending_entry(entry, self._robot_profile_id)
            for entry in entries
        ]
        if not additions:
            raise ValueError("at least one sequence entry is required")
        with self._lock:
            self._sequence.extend(additions)
            event = self._next_event_unlocked(
                CompositionChangeType.SEQUENCE,
                origin,
            )
        self._notify(event)
        return self.sequence_entries()

    def append_action_ids(
        self,
        action_ids: Sequence[str],
        *,
        origin: str,
    ) -> tuple[SequenceEntry, ...]:
        if not action_ids:
            raise ValueError("at least one action id is required")
        with self._lock:
            definitions = [
                _clone_action(self._find_action_unlocked(action_id))
                for action_id in action_ids
            ]
            additions = [
                SequenceItem.from_definition(definition)
                for definition in definitions
            ]
            self._sequence.extend(additions)
            event = self._next_event_unlocked(
                CompositionChangeType.SEQUENCE,
                origin,
            )
        self._notify(event)
        return self.sequence_entries()

    def remove_sequence_entry(
        self,
        index: int,
        *,
        origin: str,
    ) -> SequenceEntry:
        with self._lock:
            _require_existing_index(index, len(self._sequence))
            removed = self._sequence.pop(index)
            event = self._next_event_unlocked(
                CompositionChangeType.SEQUENCE,
                origin,
            )
        self._notify(event)
        return _clone_entry(removed)

    def move_sequence_entry(
        self,
        from_index: int,
        to_index: int,
        *,
        origin: str,
    ) -> tuple[SequenceEntry, ...]:
        with self._lock:
            _require_existing_index(from_index, len(self._sequence))
            _require_existing_index(to_index, len(self._sequence))
            entry = self._sequence.pop(from_index)
            self._sequence.insert(to_index, entry)
            event = self._next_event_unlocked(
                CompositionChangeType.SEQUENCE,
                origin,
            )
        self._notify(event)
        return self.sequence_entries()

    def clear_sequence(self, *, origin: str) -> None:
        with self._lock:
            if not self._sequence:
                return
            self._sequence.clear()
            event = self._next_event_unlocked(
                CompositionChangeType.SEQUENCE,
                origin,
            )
        self._notify(event)

    def list_tasks(self) -> tuple[TaskSummary, ...]:
        with self._lock:
            summaries = []
            for task_name in self._repository.list_workflow_names():
                document = self._repository.load_workflow(task_name)
                if document is None:
                    continue
                entries = document.to_entries()
                summaries.append(
                    TaskSummary(
                        name=task_name,
                        step_count=len(_flatten_entries(entries)),
                        allow_remote=document.allow_remote,
                    )
                )
            return tuple(summaries)

    def load_task(
        self,
        task_name: str,
    ) -> tuple[SequenceEntry, ...]:
        with self._lock:
            entries = self._required_task_unlocked(task_name)
            return tuple(_pending_entry(entry) for entry in entries)

    def load_task_into_sequence(
        self,
        task_name: str,
        *,
        origin: str,
    ) -> tuple[SequenceEntry, ...]:
        with self._lock:
            entries = self._required_task_unlocked(task_name)
            if not entries:
                raise ValueError("task is empty")
            self._sequence = [
                _pending_entry(entry)
                for entry in entries
            ]
            event = self._next_event_unlocked(
                CompositionChangeType.SEQUENCE,
                origin,
            )
        self._notify(event)
        return self.sequence_entries()

    def flattened_task(
        self,
        task_name: str,
    ) -> tuple[SequenceItem, ...]:
        with self._lock:
            return tuple(
                _flatten_entries(
                    self._required_task_unlocked(task_name)
                )
            )

    def save_task(
        self,
        task_name: str,
        entries: Sequence[SequenceEntry],
        *,
        origin: str,
    ) -> str:
        stored_entries = [
            _profiled_pending_entry(entry, self._robot_profile_id)
            for entry in entries
        ]
        if not stored_entries:
            raise ValueError("cannot save an empty task")
        with self._lock:
            stored_name = self._save_task_entries_unlocked(task_name, stored_entries)
            event = self._next_event_unlocked(
                CompositionChangeType.TASKS,
                origin,
            )
        self._notify(event)
        return stored_name

    def save_current_task(
        self,
        task_name: str,
        *,
        origin: str,
    ) -> str:
        with self._lock:
            if not self._sequence:
                raise ValueError("cannot save an empty sequence")
            stored_name = self._save_task_entries_unlocked(task_name, self._sequence)
            event = self._next_event_unlocked(
                CompositionChangeType.TASKS,
                origin,
            )
        self._notify(event)
        return stored_name

    def delete_task(
        self,
        task_name: str,
        *,
        origin: str,
    ) -> str:
        with self._lock:
            if not self._repository.delete_workflow(task_name):
                raise FileNotFoundError(task_name)
            normalized_name = _workflow_file_name(task_name)
            event = self._next_event_unlocked(
                CompositionChangeType.TASKS,
                origin,
            )
        self._notify(event)
        return normalized_name

    def rename_task(
        self,
        task_name: str,
        new_task_name: str,
        *,
        origin: str,
    ) -> tuple[str, str]:
        with self._lock:
            names = self._repository.rename_workflow(
                task_name,
                new_task_name,
            )
            event = self._next_event_unlocked(
                CompositionChangeType.TASKS,
                origin,
            )
        self._notify(event)
        return names

    def update_task_properties(
        self, task_name: str, new_name: str, *, allow_remote: bool,
        expected_revision: int, expected_workflow_id: str, origin: str,
    ) -> tuple[str, WorkflowDocument]:
        normalized = new_name.strip().removesuffix(".workflow.json")
        if not normalized:
            raise ValueError("流程名称不能为空")
        with self._lock:
            current = self._repository.load_workflow(task_name)
            if current is None:
                raise FileNotFoundError(task_name)
            if current.revision != expected_revision or current.workflow_id != expected_workflow_id:
                raise CompositionRevisionConflict("任务已被其他入口修改，请重新打开属性")
            updated = replace(current, name=normalized, allow_remote=allow_remote,
                              revision=current.revision + 1)
            self._check_saved_containers(updated)
            stored_name = self._repository.update_workflow_properties(task_name, normalized, updated)
            event = self._next_event_unlocked(CompositionChangeType.TASKS, origin)
        self._notify(event)
        return stored_name, _clone_workflow(updated)

    def list_workflows(self) -> tuple[str, ...]:
        with self._lock:
            return self._repository.list_workflow_names()

    def load_workflow(self, workflow_name: str) -> WorkflowDocument:
        with self._lock:
            document = self._repository.load_workflow(workflow_name)
            if document is None:
                raise FileNotFoundError(workflow_name)
            return _clone_workflow(document)

    def save_workflow(
        self,
        workflow_name: str,
        document: WorkflowDocument,
        *,
        origin: str,
        expected_revision: int | None = None,
    ) -> tuple[str, WorkflowDocument]:
        with self._lock:
            current = self._repository.load_workflow(workflow_name)
            current_revision = current.revision if current is not None else 0
            if (
                expected_revision is not None
                and expected_revision != current_revision
            ):
                raise CompositionRevisionConflict(
                    "workflow changed since it was displayed: "
                    f"expected revision {expected_revision}, "
                    f"current revision {current_revision}"
                )
            profiled = _profiled_workflow(document, self._robot_profile_id)
            stored = replace(
                profiled,
                revision=current_revision + 1,
            )
            self._check_saved_containers(stored)
            stored_name = self._repository.save_workflow(
                workflow_name,
                stored,
            )
            event = self._next_event_unlocked(
                CompositionChangeType.TASKS,
                origin,
            )
        self._notify(event)
        return stored_name, _clone_workflow(stored)

    def delete_workflow(
        self,
        workflow_name: str,
        *,
        origin: str,
    ) -> str:
        with self._lock:
            if not self._repository.delete_workflow(workflow_name):
                raise FileNotFoundError(workflow_name)
            normalized_name = _workflow_file_name(workflow_name)
            event = self._next_event_unlocked(
                CompositionChangeType.TASKS,
                origin,
            )
        self._notify(event)
        return normalized_name

    def load_workflow_draft(self) -> WorkflowDocument | None:
        with self._lock:
            document = self._repository.load_workflow_draft()
            return None if document is None else _clone_workflow(document)

    def save_workflow_draft(self, document: WorkflowDocument) -> None:
        with self._lock:
            self._repository.save_workflow_draft(
                _profiled_workflow(document, self._robot_profile_id)
            )

    def discard_workflow_draft(self) -> bool:
        with self._lock:
            return self._repository.delete_workflow_draft()

    def insert_task_entries(
        self,
        task_name: str,
        entries: Sequence[SequenceEntry],
        *,
        index: int | None,
        origin: str,
    ) -> tuple[SequenceEntry, ...]:
        additions = [
            _profiled_pending_entry(entry, self._robot_profile_id)
            for entry in entries
        ]
        if not additions:
            raise ValueError("at least one task entry is required")
        with self._lock:
            task_entries = list(
                self._required_task_unlocked(task_name)
            )
            insert_index = (
                len(task_entries)
                if index is None
                else _require_insert_index(index, len(task_entries))
            )
            task_entries[insert_index:insert_index] = additions
            self._save_task_entries_unlocked(task_name, task_entries)
            event = self._next_event_unlocked(
                CompositionChangeType.TASKS,
                origin,
            )
        self._notify(event)
        return tuple(_clone_entry(entry) for entry in task_entries)

    def remove_task_entry(
        self,
        task_name: str,
        index: int,
        *,
        origin: str,
    ) -> tuple[SequenceEntry, tuple[SequenceEntry, ...]]:
        with self._lock:
            task_entries = list(
                self._required_task_unlocked(task_name)
            )
            _require_existing_index(index, len(task_entries))
            removed = task_entries.pop(index)
            self._save_task_entries_unlocked(task_name, task_entries)
            event = self._next_event_unlocked(
                CompositionChangeType.TASKS,
                origin,
            )
        self._notify(event)
        return (
            _clone_entry(removed),
            tuple(_clone_entry(entry) for entry in task_entries),
        )

    def move_task_entry(
        self,
        task_name: str,
        from_index: int,
        to_index: int,
        *,
        origin: str,
    ) -> tuple[SequenceEntry, ...]:
        with self._lock:
            task_entries = list(
                self._required_task_unlocked(task_name)
            )
            _require_existing_index(from_index, len(task_entries))
            _require_existing_index(to_index, len(task_entries))
            entry = task_entries.pop(from_index)
            task_entries.insert(to_index, entry)
            self._save_task_entries_unlocked(task_name, task_entries)
            event = self._next_event_unlocked(
                CompositionChangeType.TASKS,
                origin,
            )
        self._notify(event)
        return tuple(_clone_entry(entry) for entry in task_entries)

    def _find_action_unlocked(
        self,
        action_id: str,
    ) -> ActionDefinition:
        return self._actions[
            self._find_action_index_unlocked(action_id)
        ]

    def _find_action_index_unlocked(self, action_id: str) -> int:
        required_id = _required_text(action_id, "action id")
        for index, action in enumerate(self._actions):
            if action.id == required_id:
                return index
        raise KeyError(required_id)

    def _required_task_unlocked(
        self,
        task_name: str,
    ) -> list[SequenceEntry]:
        document = self._repository.load_workflow(task_name)
        if document is None:
            raise FileNotFoundError(task_name)
        return list(document.to_entries())

    def _save_task_entries_unlocked(
        self,
        task_name: str,
        entries: Sequence[SequenceEntry],
    ) -> str:
        current = self._repository.load_workflow(task_name)
        revision = 1 if current is None else current.revision + 1
        workflow_id = (
            current.workflow_id
            if current is not None
            else Path(_workflow_file_name(task_name)).name.removesuffix(
                ".workflow.json"
            )
        )
        document = WorkflowDocument.from_entries(
            workflow_id=workflow_id,
            name=workflow_id,
            revision=revision,
            entries=entries,
            robot_profile_id=self._robot_profile_id,
            allow_remote=current.allow_remote if current is not None else False,
        )
        self._check_saved_containers(document)
        return self._repository.save_workflow(task_name, document)

    def _next_event_unlocked(
        self,
        change_type: CompositionChangeType,
        origin: str,
    ) -> CompositionEvent:
        self._revision += 1
        self._change_revisions[change_type] += 1
        return CompositionEvent(
            change_type=change_type,
            revision=self._revision,
            change_revision=self._change_revisions[change_type],
            origin=origin.strip() or "unknown",
        )

    def _notify(self, event: CompositionEvent) -> None:
        with self._lock:
            listeners = tuple(self._listeners.values())
        for listener in listeners:
            try:
                listener(event)
            except Exception:
                logger.exception(
                    "Composition listener failed: change=%s revision=%s",
                    event.change_type.value,
                    event.revision,
                )


def _validated_action(
    action: ActionDefinition,
    robot_profile_id: str,
) -> ActionDefinition:
    cloned = _clone_action(action)
    cloned.id = _required_text(cloned.id, "action id")
    cloned.name = _required_text(cloned.name, "action name")
    if not isinstance(cloned.parameters, dict):
        raise TypeError("action parameters must be a dictionary")
    if cloned.robot_profile_id == "unscoped":
        cloned.robot_profile_id = robot_profile_id
    if cloned.robot_profile_id != robot_profile_id:
        raise ValueError(
            "action Robot Profile does not match the active profile: "
            f"{cloned.robot_profile_id} != {robot_profile_id}"
        )
    return cloned


def _required_text(value: str, label: str) -> str:
    normalized = str(value).strip()
    if not normalized:
        raise ValueError(f"{label} must not be empty")
    return normalized


def _clone_action(action: ActionDefinition) -> ActionDefinition:
    return ActionDefinition.from_dict(deepcopy(action.to_dict()))


def _clone_entry(entry: SequenceEntry) -> SequenceEntry:
    return sequence_entry_from_dict(deepcopy(entry.to_dict()))


def _pending_entry(entry: SequenceEntry) -> SequenceEntry:
    cloned = _clone_entry(entry)
    if isinstance(cloned, SequenceItem):
        cloned.status = SequenceItemStatus.PENDING
    elif isinstance(cloned, LoopBlock):
        cloned.current_iteration = 0
        cloned.items = [_pending_entry(child) for child in cloned.items]
    elif isinstance(cloned, ParallelBlock):
        for branch in cloned.branches:
            branch.items = [_pending_entry(child) for child in branch.items]
    elif isinstance(cloned, SubworkflowBlock):
        cloned.items = [_pending_entry(child) for child in cloned.items]
    return cloned


def _profiled_pending_entry(
    entry: SequenceEntry,
    robot_profile_id: str,
) -> SequenceEntry:
    cloned = _pending_entry(entry)
    for item in _flatten_entry_items(cloned):
        declared = item.definition.robot_profile_id
        if declared == "unscoped":
            item.definition.robot_profile_id = robot_profile_id
        elif declared != robot_profile_id:
            raise ValueError(
                "sequence contains an action from another Robot Profile: "
                f"{declared} != {robot_profile_id}"
            )
    return cloned


def _profiled_workflow(
    document: WorkflowDocument,
    robot_profile_id: str,
) -> WorkflowDocument:
    if document.robot_profile_id not in {"unscoped", robot_profile_id}:
        raise ValueError(
            "workflow Robot Profile does not match the active profile: "
            f"{document.robot_profile_id} != {robot_profile_id}"
        )
    entries = tuple(
        _profiled_pending_entry(entry, robot_profile_id)
        for entry in document.to_entries()
    )
    return WorkflowDocument.from_entries(
        workflow_id=document.workflow_id,
        name=document.name,
        revision=document.revision,
        entries=entries,
        robot_profile_id=robot_profile_id,
        positions=document.position_map(),
        allow_remote=document.allow_remote,
    )


def _flatten_entry_items(entry: SequenceEntry) -> list[SequenceItem]:
    if isinstance(entry, SequenceItem):
        return [entry]
    if isinstance(entry, LoopBlock):
        children = entry.items
    elif isinstance(entry, SubworkflowBlock):
        children = entry.items
    else:
        children = [child for branch in entry.branches for child in branch.items]
    return [item for child in children for item in _flatten_entry_items(child)]


def _clone_workflow(document: WorkflowDocument) -> WorkflowDocument:
    return WorkflowDocument.from_dict(deepcopy(document.to_dict()))


def _workflow_file_name(value: str) -> str:
    name = Path(str(value).strip()).name
    return name if name.endswith(".workflow.json") else f"{name}.workflow.json"


def _flatten_entries(
    entries: Sequence[SequenceEntry],
) -> list[SequenceItem]:
    flattened: list[SequenceItem] = []
    for entry in entries:
        if isinstance(entry, SequenceItem):
            pending = _pending_entry(entry)
            if not isinstance(pending, SequenceItem):
                raise AssertionError("sequence item clone changed its entry type")
            flattened.append(pending)
            continue
        if isinstance(entry, LoopBlock):
            for _ in range(entry.repeat_count):
                flattened.extend(_flatten_entries(entry.items))
            continue
        if isinstance(entry, SubworkflowBlock):
            flattened.extend(_flatten_entries(entry.items))
            continue
        for branch in entry.branches:
            flattened.extend(_flatten_entries(branch.items))
    return flattened


def _require_existing_index(index: int, length: int) -> int:
    if isinstance(index, bool) or not isinstance(index, int):
        raise TypeError("index must be an integer")
    if not 0 <= index < length:
        raise IndexError(
            f"index {index} is outside sequence length {length}"
        )
    return index


def _require_insert_index(index: int, length: int) -> int:
    if isinstance(index, bool) or not isinstance(index, int):
        raise TypeError("index must be an integer")
    if not 0 <= index <= length:
        raise IndexError(
            f"index {index} is outside insertion range 0..{length}"
        )
    return index
