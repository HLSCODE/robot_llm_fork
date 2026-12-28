from __future__ import annotations

from dataclasses import dataclass
from threading import RLock
from uuid import uuid4

from .models import ResourceBusyError


@dataclass(slots=True)
class ResourceLease:
    lease_id: str
    owner_id: str
    resources: tuple[str, ...]
    _arbiter: "ResourceArbiter"
    _released: bool = False

    def release(self) -> None:
        if self._released:
            return
        self._arbiter.release(self)
        self._released = True

    def __enter__(self) -> "ResourceLease":
        return self

    def __exit__(self, *_args: object) -> None:
        self.release()


class ResourceArbiter:
    """Grant non-blocking leases. All holders must opt in to sharing a device."""

    def __init__(self) -> None:
        self._owners: dict[str, dict[str, str]] = {}
        self._shared: set[str] = set()
        self._lock = RLock()

    def acquire(
        self,
        owner_id: str,
        resources: tuple[str, ...] | list[str] | set[str],
        *,
        shared: frozenset[str] = frozenset(),
    ) -> ResourceLease:
        normalized = tuple(sorted(set(resources)))
        if not owner_id.strip():
            raise ValueError("owner_id must not be empty")
        if not normalized:
            raise ValueError("at least one resource is required")
        if not shared.issubset(normalized):
            raise ValueError("shared resources must belong to this lease")

        with self._lock:
            for resource_id in normalized:
                current = self._owners.get(resource_id)
                if current and not (resource_id in shared and resource_id in self._shared):
                    raise ResourceBusyError(resource_id, next(iter(current.values())))

            lease_id = uuid4().hex
            for resource_id in normalized:
                self._owners.setdefault(resource_id, {})[lease_id] = owner_id
            self._shared.update(shared)

        return ResourceLease(
            lease_id=lease_id,
            owner_id=owner_id,
            resources=normalized,
            _arbiter=self,
        )

    def release(self, lease: ResourceLease) -> None:
        with self._lock:
            for resource_id in lease.resources:
                current = self._owners.get(resource_id)
                if current and current.get(lease.lease_id) == lease.owner_id:
                    del current[lease.lease_id]
                    if not current:
                        del self._owners[resource_id]
                        self._shared.discard(resource_id)

    def owner_of(self, resource_id: str) -> str | None:
        with self._lock:
            current = self._owners.get(resource_id)
            return next(iter(current.values())) if current else None

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            return {
                resource_id: next(iter(owners.values()))
                for resource_id, owners in self._owners.items()
            }
