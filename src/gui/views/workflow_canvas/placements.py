"""Insertion slots in the current canvas scope, shared by clicks, moves and drags."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from ....domain.models import LoopBlock, ParallelBlock, SequenceEntry


@dataclass(frozen=True, slots=True)
class InsertionTarget:
    """An index before removal, relative to the root, loop body or one branch."""

    index: int
    container_id: str | None = None
    branch_id: str | None = None

    def same_sequence(self, other: InsertionTarget) -> bool:
        return self.container_id == other.container_id and self.branch_id == other.branch_id

    def resolve(self, entries: list[SequenceEntry]) -> list[SequenceEntry] | None:
        if self.container_id is None:
            return entries if self.branch_id is None else None
        return next(
            (items for items, owner, branch in _inline_sequences(entries)
             if owner == self.container_id and branch == self.branch_id),
            None,
        )


def _inline_sequences(
    entries: Sequence[SequenceEntry],
) -> Iterator[tuple[list[SequenceEntry], str, str | None]]:
    """Only descend into containers drawn inline, never into a saved task snapshot."""
    for entry in entries:
        if isinstance(entry, LoopBlock):
            yield entry.items, entry.uuid, None
            yield from _inline_sequences(entry.items)
        elif isinstance(entry, ParallelBlock):
            for branch in entry.branches:
                yield branch.items, entry.uuid, branch.branch_id
                yield from _inline_sequences(branch.items)


def _visible_sequences(
    entries: Sequence[SequenceEntry],
) -> Iterator[tuple[Sequence[SequenceEntry], str | None, str | None]]:
    yield entries, None, None
    yield from _inline_sequences(entries)


@dataclass(frozen=True, slots=True)
class SiblingSelection:
    """A non-empty selection in exactly one sequence, in document order."""

    ids: tuple[str, ...]
    rows: tuple[int, ...]
    first: InsertionTarget
    sibling_count: int

    @classmethod
    def find(
        cls, entries: Sequence[SequenceEntry], ids: Sequence[str],
    ) -> SiblingSelection | None:
        wanted = frozenset(ids)
        if not wanted:
            return None
        for siblings, owner, branch in _visible_sequences(entries):
            rows = tuple(i for i, entry in enumerate(siblings) if entry.uuid in wanted)
            if not rows:
                continue
            if len(rows) != len(wanted):
                return None  # Never mix levels or two branches, even under the same graphic.
            return cls(
                tuple(siblings[i].uuid for i in rows), rows,
                InsertionTarget(rows[0], owner, branch), len(siblings),
            )
        return None

    @property
    def contiguous(self) -> bool:
        return self.rows[-1] - self.rows[0] + 1 == len(self.rows)

    def can_shift(self, offset: int) -> bool:
        return (
            offset != 0 and self.rows[0] + offset >= 0
            and self.rows[-1] + offset < self.sibling_count
        )

    def shift(self, entries: list[SequenceEntry], offset: int) -> bool:
        """Move every row by the same distance, retaining gaps and relative order."""
        siblings = self.first.resolve(entries)
        if siblings is None or not self.can_shift(offset):
            return False
        for index in reversed(self.rows) if offset > 0 else self.rows:
            siblings.insert(index + offset, siblings.pop(index))
        return True

    def drop_index(self, target: InsertionTarget) -> int | None:
        """Translate a pre-removal slot; adjacent slots can mean no change."""
        if not target.same_sequence(self.first):
            return target.index
        index = target.index - sum(row < target.index for row in self.rows)
        return None if self.contiguous and index == self.rows[0] else index

    def move_to(self, entries: list[SequenceEntry], target: InsertionTarget) -> bool:
        """Drop selected cards together, interpreting the slot before their removal."""
        source = self.first.resolve(entries)
        destination = target.resolve(entries)
        if source is None or destination is None or not 0 <= target.index <= len(destination):
            return False
        moved = [source[i] for i in self.rows]
        if any(destination is items for items, _, _ in _inline_sequences(moved)):
            return False  # The destination is inside a moved loop or branch.
        index = self.drop_index(target)
        if index is None:
            return False
        for row in reversed(self.rows):
            source.pop(row)
        destination[index:index] = moved
        return True
