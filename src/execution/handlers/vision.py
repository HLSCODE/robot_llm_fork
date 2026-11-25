from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from ...devices import (
    CameraSource,
    DepthCameraSource,
    DeviceRuntime,
    GrippingRobotSystem,
    RobotSystem,
)
from ...devices.runtime.ids import CAMERA, ROBOT_SYSTEM
from ...vision.models import VisionResult
from ...domain.outputs import OutputDataError
from ..handler_api import (
    ActionCancelledError,
    ActionExecutionContext,
    ActionHandlerResult,
    ActionParameters,
    ActionResultCode,
    ActionTimeoutError,
)


class VisionOperations(Protocol):
    def capture(
        self,
        robot_system: GrippingRobotSystem,
        camera: DepthCameraSource,
        parameters: dict[str, object],
        log: Callable[[str], None],
    ) -> VisionResult: ...

    def relocalize(
        self,
        robot_system: RobotSystem,
        camera: CameraSource,
        parameters: dict[str, object],
        log: Callable[[str], None],
    ) -> VisionResult: ...


class CameraRuntimeControl(Protocol):
    def activate_for_execution(
        self,
        camera_names: tuple[str, ...],
        *,
        require_depth: bool,
    ) -> CameraSource: ...

    def defer_idle_shutdown(self) -> None: ...


class MeniscusActionHandler:
    """Read just the selected camera; no depth, arm, or gripper required."""

    def __init__(
        self,
        devices: DeviceRuntime,
        measure: Callable[[CameraSource, str, float], VisionResult],
        runtime: CameraRuntimeControl | None,
    ) -> None:
        self._devices = devices
        self._measure = measure
        self._runtime = runtime

    def __call__(
        self, parameters: ActionParameters, context: ActionExecutionContext
    ) -> ActionHandlerResult:
        operation = "vision.meniscus"
        name = parameters.get("camera_name")
        threshold = parameters.get("min_fill_percent", 10)
        if (
            not isinstance(name, str)
            or not name.strip()
            or isinstance(threshold, bool)
            or not isinstance(threshold, (int, float))
            or not 0 <= threshold <= 100
        ):
            return context.failure(
                ActionResultCode.INVALID_PARAMETERS,
                "请指定检测相机及有效的液量阈值（0–100%）",
                operation=operation,
            )
        try:
            camera = (
                self._runtime.activate_for_execution((name.strip(),), require_depth=False)
                if self._runtime
                else self._devices.require(CAMERA, CameraSource)
            )
        except Exception as exc:
            if self._runtime:
                self._runtime.defer_idle_shutdown()
            return context.failure(
                ActionResultCode.DEVICE_UNAVAILABLE,
                f"检测相机不可用: {exc}",
                operation=operation,
                device_id=CAMERA,
                error=exc,
            )
        try:
            result = context.invoke(
                operation, lambda: self._measure(camera, name.strip(), threshold)
            )
            if not result.successful:
                return context.failure(
                    ActionResultCode.OPERATION_REJECTED,
                    str(result.outputs.get("error", result.message)),
                    operation=operation,
                    device_id=CAMERA,
                )
            out = result.outputs
            if out.get("detected"):
                prefix = "仿真液面检测" if out.get("simulated") else "液面检测"
                context.log(
                    f"{prefix}（{name}）：液柱 {out['liquid_height_px']} px，"
                    f"估算 {out['fill_percent']}% / {out['volume_ml']} mL",
                    "info",
                )
            else:
                reason = "未检出离心管" if out.get("reason") == "tube_not_found" else "没有可靠液面"
                context.log(f"液面检测（{name}）：{reason}，无有效测量值", "warning")
            return context.success(
                operation=operation, device_id=CAMERA, outputs=dict(result.outputs)
            )
        except (ActionCancelledError, ActionTimeoutError):
            raise
        except OutputDataError as exc:
            return context.failure(
                ActionResultCode.INVALID_OUTPUT, str(exc), operation=operation, device_id=CAMERA
            )
        except Exception as exc:
            return context.failure(
                ActionResultCode.DEVICE_OPERATION_FAILED,
                f"液面检测失败: {exc}",
                operation=operation,
                device_id=CAMERA,
                error=exc,
            )
        finally:
            if self._runtime:
                self._runtime.defer_idle_shutdown()


class VisionCaptureActionHandler:
    """Run the shared vision-capture flow with runtime-owned devices."""

    _OPERATION = "vision.capture"

    def __init__(
        self,
        device_runtime: DeviceRuntime,
        vision: VisionOperations,
        camera_runtime: CameraRuntimeControl | None = None,
        camera_name_resolver: Callable[[ActionParameters], str] | None = None,
    ) -> None:
        self._device_runtime = device_runtime
        self._vision = vision
        self._camera_runtime = camera_runtime
        self._camera_name_resolver = camera_name_resolver

    def __call__(
        self,
        parameters: ActionParameters,
        context: ActionExecutionContext,
    ) -> ActionHandlerResult:
        managed_camera = False
        camera: CameraSource
        robot_system: GrippingRobotSystem
        try:
            if self._camera_runtime is None:
                camera = self._device_runtime.require(CAMERA, DepthCameraSource)
            else:
                camera_name = (
                    self._camera_name_resolver(parameters)
                    if self._camera_name_resolver is not None
                    else ""
                )
                camera = self._camera_runtime.activate_for_execution(
                    (camera_name,) if camera_name else (),
                    require_depth=True,
                )
                if not isinstance(camera, DepthCameraSource):
                    raise TypeError("camera does not provide depth frames")
                managed_camera = True
            from ...devices.end_effectors import end_effectors
            from ...devices.end_effectors.vision_facade import VisionRobotFacade
            routing = end_effectors(self._device_runtime)
            target = routing.resolve("gripper", arm=str(parameters.get("目标机械臂", "robot1")), tool_id=str(parameters.get("tool_id") or ""))
            robot_system = VisionRobotFacade(routing, target)
        except Exception as exc:
            message = f"视觉抓取设备不可用: {exc}"
            return context.failure(
                ActionResultCode.DEVICE_UNAVAILABLE,
                message,
                operation=self._OPERATION,
                device_id=CAMERA,
                error=exc,
            )

        try:
            try:
                result: VisionResult = context.invoke(
                    self._OPERATION,
                    lambda: self._vision.capture(
                        robot_system,
                        camera,
                        dict(parameters),
                        lambda message: context.log(message, "info"),
                    ),
                )
            except (ActionCancelledError, ActionTimeoutError):
                raise
            except OutputDataError as exc:
                return context.failure(ActionResultCode.INVALID_OUTPUT, str(exc), operation=self._OPERATION, device_id=CAMERA)
            except Exception as exc:
                message = f"视觉抓取失败: {exc}"
                return context.failure(
                    ActionResultCode.DEVICE_OPERATION_FAILED,
                    message,
                    operation=self._OPERATION,
                    device_id=CAMERA,
                    error=exc,
                )

            if not result.successful:
                return context.failure(
                    ActionResultCode.OPERATION_REJECTED,
                    result.message,
                    operation=self._OPERATION,
                    device_id=CAMERA,
                )
            return context.success(
                operation=self._OPERATION,
                device_id=CAMERA,
                outputs=dict(result.outputs),
            )
        finally:
            if managed_camera and self._camera_runtime is not None:
                self._camera_runtime.defer_idle_shutdown()


class VisionRelocalizationActionHandler:
    """Run vision relocalization with shared domain execution state."""

    _OPERATION = "vision.relocalize"

    def __init__(
        self,
        device_runtime: DeviceRuntime,
        vision: VisionOperations,
        camera_runtime: CameraRuntimeControl | None = None,
        camera_name_resolver: Callable[[ActionParameters], str] | None = None,
    ) -> None:
        self._device_runtime = device_runtime
        self._vision = vision
        self._camera_runtime = camera_runtime
        self._camera_name_resolver = camera_name_resolver

    def __call__(
        self,
        parameters: ActionParameters,
        context: ActionExecutionContext,
    ) -> ActionHandlerResult:
        managed_camera = False
        try:
            robot_system = self._device_runtime.require(
                ROBOT_SYSTEM,
                RobotSystem,
            )
            if self._camera_runtime is None:
                camera = self._device_runtime.require(CAMERA, CameraSource)
            else:
                camera_name = (
                    self._camera_name_resolver(parameters)
                    if self._camera_name_resolver is not None
                    else ""
                )
                camera = self._camera_runtime.activate_for_execution(
                    (camera_name,) if camera_name else (),
                    require_depth=False,
                )
                managed_camera = True
        except Exception as exc:
            message = f"视觉重定位设备不可用: {exc}"
            return context.failure(
                ActionResultCode.DEVICE_UNAVAILABLE,
                message,
                operation=self._OPERATION,
                device_id=CAMERA,
                error=exc,
            )

        try:
            try:
                result: VisionResult = context.invoke(
                    self._OPERATION,
                    lambda: self._vision.relocalize(
                        robot_system,
                        camera,
                        dict(parameters),
                        lambda message: context.log(message, "info"),
                    ),
                )
            except (ActionCancelledError, ActionTimeoutError):
                raise
            except OutputDataError as exc:
                return context.failure(ActionResultCode.INVALID_OUTPUT, str(exc), operation=self._OPERATION, device_id=CAMERA)
            except ValueError as exc:
                message = f"视觉重定位配置无效: {exc}"
                return context.failure(
                    ActionResultCode.OPERATION_REJECTED,
                    message,
                    operation=self._OPERATION,
                    device_id=CAMERA,
                )
            except Exception as exc:
                message = f"视觉重定位失败: {exc}"
                return context.failure(
                    ActionResultCode.DEVICE_OPERATION_FAILED,
                    message,
                    operation=self._OPERATION,
                    device_id=CAMERA,
                    error=exc,
                )

            if not result.successful:
                return context.failure(
                    ActionResultCode.OPERATION_REJECTED,
                    result.message,
                    operation=self._OPERATION,
                    device_id=CAMERA,
                )
            return context.success(
                operation=self._OPERATION,
                device_id=CAMERA,
                outputs=dict(result.outputs),
            )
        finally:
            if managed_camera and self._camera_runtime is not None:
                self._camera_runtime.defer_idle_shutdown()
