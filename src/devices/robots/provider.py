"""Robot provider registry independent of any vendor implementation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from ...configuration.settings import RobotConfiguration
from ..runtime.contracts import RobotSystem
from ..runtime.models import DeviceCapability


@dataclass(frozen=True, slots=True)
class RobotProviderDefinition:
    """One production robot provider and its truthful capabilities."""

    name: str
    capabilities: frozenset[DeviceCapability]
    create: Callable[[RobotConfiguration], RobotSystem]
    parallel_arms_enabled: Callable[[RobotConfiguration], bool] | None = None

    def capabilities_for(self, config: RobotConfiguration) -> set[DeviceCapability]:
        """Register only capabilities available in the selected operating mode."""
        result = set(self.capabilities)
        if self.parallel_arms_enabled is not None and self.parallel_arms_enabled(config):
            result.add(DeviceCapability.PARALLEL_ARM_MOTION)
        return result

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("robot provider name must not be empty")
        required = {
            DeviceCapability.MOTION,
            DeviceCapability.ARM_MOTION,
            DeviceCapability.ARM_STATE,
        }
        missing = required - self.capabilities
        if missing:
            values = ", ".join(
                sorted(capability.value for capability in missing)
            )
            raise ValueError(
                f"robot provider '{self.name}' lacks core capabilities: "
                f"{values}"
            )

__all__ = ["RobotProviderDefinition"]
