"""Resolve editor paths without confusing a branch ID with an extra level."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from ....domain.models import (
    LoopBlock,
    ParallelBlock,
    ParallelBranch,
    SequenceEntry,
    SubworkflowBlock,
)


type ScopePath = tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Scope:
    """One editable body, reached by its exact prefix in the root document."""

    path: ScopePath
    container: LoopBlock | ParallelBranch | SubworkflowBlock
    label: str


def scope_chain(root: Sequence[SequenceEntry], path: ScopePath) -> tuple[Scope, ...] | None:
    """The root is (), while a missing or incomplete path is invalid."""
    chain: list[Scope] = []
    current = root
    index = 0
    while index < len(path):
        uid = path[index]
        entry = next((item for item in current if item.uuid == uid), None)
        index += 1
        if isinstance(entry, ParallelBlock) and index < len(path):
            branch_id = path[index]
            index += 1
            for number, branch in enumerate(entry.branches, 1):
                if branch.branch_id == branch_id:
                    label = branch.name or f"并行分支 {number}"
                    chain.append(Scope(path[:index], branch, label))
                    break
            else:
                return None
        elif isinstance(entry, LoopBlock):
            chain.append(Scope(path[:index], entry, f"循环体 × {entry.repeat_count}"))
        elif isinstance(entry, SubworkflowBlock):
            chain.append(Scope(path[:index], entry, entry.name))
        else:
            return None
        current = chain[-1].container.items
    return tuple(chain)


def subworkflow_path(
    entries: Sequence[SequenceEntry],
    subworkflow_uuid: str,
) -> ScopePath | None:
    """Find an embedded snapshot, including the bodies displayed inline above it."""
    for entry in entries:
        if isinstance(entry, (LoopBlock, SubworkflowBlock)):
            if isinstance(entry, SubworkflowBlock) and entry.uuid == subworkflow_uuid:
                return (entry.uuid,)
            nested = subworkflow_path(entry.items, subworkflow_uuid)
            if nested is not None:
                return (entry.uuid, *nested)
        elif isinstance(entry, ParallelBlock):
            for branch in entry.branches:
                nested = subworkflow_path(branch.items, subworkflow_uuid)
                if nested is not None:
                    return (entry.uuid, branch.branch_id, *nested)
    return None
