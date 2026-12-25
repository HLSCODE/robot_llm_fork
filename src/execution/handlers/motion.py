from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, TypedDict

from ...domain.execution_context import ExecutionContext
from ...domain.models import ActionType
from ...domain.action_schema import arm_speed_override, validate_action_parameters
from ..target_pose import resolve_robot_target_pose
from ...persistence.user_frames import UserFrames
from ...geometry.pose_compensation import matmul, matrix_to_pose, pose_to_matrix, parse_pose
from ...configuration.settings import VisionSettings
from ...devices import (
    ArmJointMotion,
    JointVector,
    ArmId,
    ArmMotion,
    ArmStateReader,
    BodyAxis,
    CartesianPose,
    DeviceRuntime,
    MobileBase,
    MotionMode,
    RobotOperationError,
)
from ...devices.runtime.errors import arm_motion_timeout
from ...devices.runtime.ids import BODY_AXIS, MOBILE_BASE, ROBOT_SYSTEM
from ..handler_api import (
    ActionCancelledError,
    ActionExecutionContext,
    ActionHandler,
    ActionHandlerResult,
    ActionParameters,
    ActionResultCode,
    ActionTimeoutError,
)


@dataclass(frozen=True, slots=True)
class MotionHandlerOptions:
    arm_move_max_attempts: int = 3
    arm_move_retry_delay_seconds: float = 0.5
    body_poll_interval_seconds: float = 0.1

    def __post_init__(self) -> None:
        if self.arm_move_max_attempts <= 0:
            raise ValueError("arm_move_max_attempts must be positive")
        if self.arm_move_retry_delay_seconds < 0:
            raise ValueError(
                "arm_move_retry_delay_seconds must not be negative"
            )
        if self.body_poll_interval_seconds <= 0:
            raise ValueError(
                "body_poll_interval_seconds must be positive"
            )


class MoveActionHandler:
    """Route MOVE actions to one explicitly supported motion target."""

    _OPERATION = "move.route"

    def __init__(
        self,
        robot_handler: RobotMoveActionHandler,
        body_handler: BodyMoveActionHandler,
        rack_handler: ActionHandler | None = None,
    ) -> None:
        self._target_handlers: dict[str, ActionHandler] = {
            "机械臂": robot_handler,
            "机械臂相对": robot_handler,
            "身体": body_handler,
        }
        if rack_handler is not None:
            self._target_handlers["阵列孔位"] = rack_handler

    @property
    def registered_targets(self) -> frozenset[str]:
        return frozenset(self._target_handlers)

    def __call__(
        self,
        parameters: ActionParameters,
        context: ActionExecutionContext,
    ) -> ActionHandlerResult:
        target = str(parameters.get("目标", "机械臂")).strip()
        handler = self._target_handlers.get(target)
        if handler is None:
            message = f"未知的移动目标: {target}"
            return context.failure(
                ActionResultCode.UNSUPPORTED_OPERATION,
                message,
                operation=self._OPERATION,
            )
        return handler(parameters, context)


class _ArmVelocityOverride(TypedDict, total=False):
    velocity_percent: int


class RobotMoveActionHandler:
    """Execute vendor-neutral arm pose movement with bounded retries."""

    _OPERATION = "robot_system.move_to_pose"

    def __init__(
        self,
        device_runtime: DeviceRuntime,
        execution_context: ExecutionContext,
        options: MotionHandlerOptions,
        vision_settings: VisionSettings,
        external_localization_reader: Callable[..., dict[str, Any] | None],
        frames: UserFrames | None = None,
    ) -> None:
        self._device_runtime = device_runtime
        self._execution_context = execution_context
        self._options = options
        self._vision_settings = vision_settings
        self._external_localization_reader = external_localization_reader
        self._frames = frames

    def __call__(
        self,
        parameters: ActionParameters,
        context: ActionExecutionContext,
    ) -> ActionHandlerResult:
        arm_name = str(parameters.get("臂", "左"))
        target = str(parameters.get("目标", "机械臂"))
        target_pose_text = parameters.get("点位", "")
        mode_name = str(parameters.get("模式", ""))
        try:
            speed = arm_speed_override(parameters)
        except ValueError as exc:
            return context.failure(
                ActionResultCode.INVALID_PARAMETERS,
                str(exc),
                operation=self._OPERATION,
                device_id=ROBOT_SYSTEM,
            )
        velocity: _ArmVelocityOverride = {} if speed is None else {"velocity_percent": speed}
        if parameters.get("user_frame") and (target != "机械臂" or mode_name not in {"move_l", "move_j"}):
            return context.failure(ActionResultCode.INVALID_PARAMETERS, "仅绝对笛卡尔目标支持用户坐标系", operation=self._OPERATION)
        if mode_name == "move_joints":
            return self._move_joints(parameters, context, velocity)
        context.log(
            f"机械臂移动动作: 臂={arm_name}, 模式={mode_name}, "
            f"点位={target_pose_text}",
            "info",
        )

        try:
            arm = ArmId.parse(arm_name)
            mode = MotionMode.parse(mode_name)
        except Exception as exc:
            message = f"机械臂移动参数错误: {exc}"
            return context.failure(
                ActionResultCode.INVALID_PARAMETERS,
                message,
                operation=self._OPERATION,
                device_id=ROBOT_SYSTEM,
            )

        try:
            motion = self._device_runtime.require(
                ROBOT_SYSTEM,
                ArmMotion,
            )
        except Exception as exc:
            message = f"机械臂设备不可用: {exc}"
            return context.failure(
                ActionResultCode.DEVICE_UNAVAILABLE,
                message,
                operation=self._OPERATION,
                device_id=ROBOT_SYSTEM,
                error=exc,
            )

        if target == "机械臂相对":
            pose_result = self._relative_pose(parameters, arm, context)
            if isinstance(pose_result, ActionHandlerResult):
                return pose_result
            pose = pose_result
        else:
            try:
                resolved = dict(parameters)
                if key := resolved.get("user_frame"):
                    if not self._frames or not isinstance(key, str):
                        raise ValueError("无法解析用户坐标系")
                    matrix = self._frames.matrix(key, arm.value)
                    resolved["点位"] = matrix_to_pose(matmul(matrix, pose_to_matrix(parse_pose(target_pose_text))))
                target_pose = resolve_robot_target_pose(
                    resolved,
                    arm_name,
                    self._execution_context,
                    self._vision_settings,
                    self._external_localization_reader,
                    lambda message: context.log(message, "info"),
                )
                pose = CartesianPose.from_iterable(target_pose)
            except Exception as exc:
                return context.failure(
                    ActionResultCode.INVALID_PARAMETERS,
                    f"机械臂移动参数错误: {exc}",
                    operation=self._OPERATION,
                    device_id=ROBOT_SYSTEM,
                )

        last_error: Exception | None = None
        for attempt in range(1, self._options.arm_move_max_attempts + 1):
            try:
                context.invoke(
                    self._OPERATION,
                    lambda: motion.move_to_pose(arm, pose, mode, **velocity),
                )
            except (ActionCancelledError, ActionTimeoutError):
                raise
            except Exception as exc:
                last_error = exc
                if arm_motion_timeout(exc) is not None:
                    # Motion may still be in progress. Never resend it.
                    break
                if isinstance(exc, RobotOperationError):
                    context.log("机械臂拒绝执行移动命令，已停止重试", "warn")
                    break
                context.log(
                    "机械臂移动失败 "
                    f"(第{attempt}/{self._options.arm_move_max_attempts}次)",
                    "warn",
                )
            else:
                context.log("机械臂移动执行完成", "info")
                return context.success(
                    operation=self._OPERATION,
                    device_id=ROBOT_SYSTEM,
                )

            if attempt < self._options.arm_move_max_attempts:
                context.sleep(
                    self._options.arm_move_retry_delay_seconds
                )

        message = "机械臂移动重试次数耗尽"
        return context.failure(
            ActionResultCode.DEVICE_OPERATION_FAILED,
            message,
            operation=self._OPERATION,
            device_id=ROBOT_SYSTEM,
            error=last_error,
        )

    def _move_joints(
        self, parameters: ActionParameters, context: ActionExecutionContext,
        velocity: _ArmVelocityOverride,
    ) -> ActionHandlerResult:
        operation = "robot_system.move_to_joints"
        validation = validate_action_parameters(ActionType.MOVE, dict(parameters))
        if not validation.is_valid:
            return context.failure(
                ActionResultCode.INVALID_PARAMETERS, validation.message,
                operation=operation, device_id=ROBOT_SYSTEM,
            )
        try:
            arm = ArmId.parse(parameters.get("臂", "左"))
            joints = JointVector.from_iterable(validation.parameters["关节角"])
            motion = self._device_runtime.require(ROBOT_SYSTEM, ArmJointMotion)
            context.invoke(operation, lambda: motion.move_to_joints(arm, joints, **velocity))
        except (ActionCancelledError, ActionTimeoutError):
            raise
        except Exception as exc:
            return context.failure(
                ActionResultCode.DEVICE_OPERATION_FAILED, f"关节运动失败: {exc}",
                operation=operation, device_id=ROBOT_SYSTEM, error=exc,
            )
        return context.success(operation=operation, device_id=ROBOT_SYSTEM)

    def _relative_pose(
        self,
        parameters: ActionParameters,
        arm: ArmId,
        context: ActionExecutionContext,
    ) -> CartesianPose | ActionHandlerResult:
        if parameters.get("坐标系") != "base":
            return context.failure(
                ActionResultCode.INVALID_PARAMETERS,
                "机械臂相对移动目前只支持 base 坐标系",
                operation=self._OPERATION,
                device_id=ROBOT_SYSTEM,
            )
        try:
            offsets_m = tuple(
                float(parameters.get(field, 0.0)) / 1000.0
                for field in ("x_mm", "y_mm", "z_mm")
            )
        except (TypeError, ValueError) as exc:
            return context.failure(
                ActionResultCode.INVALID_PARAMETERS,
                f"机械臂相对移动偏移无效: {exc}",
                operation=self._OPERATION,
                device_id=ROBOT_SYSTEM,
            )
        try:
            reader = self._device_runtime.require(ROBOT_SYSTEM, ArmStateReader)
            state = context.invoke(
                "robot_system.read_arm_state",
                lambda: reader.read_arm_state(arm),
            )
        except (ActionCancelledError, ActionTimeoutError):
            raise
        except Exception as exc:
            return context.failure(
                ActionResultCode.DEVICE_OPERATION_FAILED,
                f"读取机械臂当前位姿失败: {exc}",
                operation="robot_system.read_arm_state",
                device_id=ROBOT_SYSTEM,
                error=exc,
            )
        current = state.pose
        return CartesianPose(
            current.x_m + offsets_m[0],
            current.y_m + offsets_m[1],
            current.z_m + offsets_m[2],
            current.rx_rad,
            current.ry_rad,
            current.rz_rad,
        )


class BodyMoveActionHandler:
    """Move the body axis and poll completion cooperatively."""

    _MOVE_OPERATION = "body_axis.move_to"
    _READ_OPERATION = "body_axis.is_reached"

    def __init__(
        self,
        device_runtime: DeviceRuntime,
        options: MotionHandlerOptions,
    ) -> None:
        self._device_runtime = device_runtime
        self._options = options

    def __call__(
        self,
        parameters: ActionParameters,
        context: ActionExecutionContext,
    ) -> ActionHandlerResult:
        try:
            if isinstance(parameters.get("位置", 0), bool):
                raise ValueError("位置不能为布尔值")
            if isinstance(parameters.get("位置", 0), float) and not parameters["位置"].is_integer():
                raise ValueError("目标位置必须是整数脉冲")
            position = int(parameters.get("位置", 0))
            validation = validate_action_parameters(ActionType.MOVE, {"目标": "身体", "位置": position})
            if not validation.is_valid:
                raise ValueError(validation.message)
        except (TypeError, ValueError, OverflowError) as exc:
            message = f"身体目标位置无效: {exc}"
            return context.failure(
                ActionResultCode.INVALID_PARAMETERS,
                message,
                operation=self._MOVE_OPERATION,
                device_id=BODY_AXIS,
            )

        context.log(f"身体移动动作: 目标位置={position}", "info")
        controller = self._device_runtime.get_if_ready(BODY_AXIS)
        if controller is None or not isinstance(controller, BodyAxis):
            message = "身体控制器未初始化"
            return context.failure(
                ActionResultCode.DEVICE_UNAVAILABLE,
                message,
                operation=self._MOVE_OPERATION,
                device_id=BODY_AXIS,
            )

        try:
            context.log(f"正在移动身体到位置 {position}...", "info")
            context.invoke(
                self._MOVE_OPERATION,
                lambda: controller.move_to(position),
            )
            while True:
                reached = context.invoke(
                    self._READ_OPERATION,
                    controller.is_reached,
                )
                if reached is None:
                    self._stop_body(controller, context)
                    message = "身体通信异常"
                    return context.failure(
                        ActionResultCode.DEVICE_OPERATION_FAILED,
                        message,
                        operation=self._READ_OPERATION,
                        device_id=BODY_AXIS,
                    )
                if reached:
                    context.log(
                        f"身体移动完成，位置={position}",
                        "info",
                    )
                    return context.success(
                        operation=self._MOVE_OPERATION,
                        device_id=BODY_AXIS,
                    )
                context.sleep(self._options.body_poll_interval_seconds)
        except (ActionCancelledError, ActionTimeoutError):
            self._stop_body(controller, context)
            raise
        except Exception as exc:
            self._stop_body(controller, context)
            message = f"执行身体移动出错: {exc}"
            return context.failure(
                ActionResultCode.DEVICE_OPERATION_FAILED,
                message,
                operation=self._MOVE_OPERATION,
                device_id=BODY_AXIS,
                error=exc,
            )


    @staticmethod
    def _stop_body(controller: BodyAxis, context: ActionExecutionContext) -> None:
        # Cleanup runs inside the worker/resource lease, bypassing a cancelled
        # context checkpoint so the stop command itself is not skipped.
        try:
            controller.emergency_stop()
        except Exception as error:
            context.log(f"身体停止指令失败，请使用实体急停：{error}", "error")


class BaseMoveActionHandler:
    """Execute the two supported mobile-base movement modes."""

    _ROUTE_OPERATION = "mobile_base.route"
    _POSITION_OPERATION = "mobile_base.move_to_position"
    _DISTANCE_OPERATION = "mobile_base.move_slowly"

    def __init__(self, device_runtime: DeviceRuntime) -> None:
        self._device_runtime = device_runtime
        self._mode_handlers = {
            "position": self._move_to_position,
            "distance": self._move_by_distance,
        }

    @property
    def registered_modes(self) -> frozenset[str]:
        return frozenset(self._mode_handlers)

    def __call__(
        self,
        parameters: ActionParameters,
        context: ActionExecutionContext,
    ) -> ActionHandlerResult:
        move_mode = str(parameters.get("move_mode", "position")).strip()
        handler = self._mode_handlers.get(move_mode)
        if handler is None:
            message = f"未知的移动方式: {move_mode}"
            return context.failure(
                ActionResultCode.UNSUPPORTED_OPERATION,
                message,
                operation=self._ROUTE_OPERATION,
                device_id=MOBILE_BASE,
            )

        controller = self._device_runtime.get_if_ready(MOBILE_BASE)
        if controller is None or not isinstance(controller, MobileBase):
            message = "底盘移动控制器未初始化"
            operation = {
                "position": self._POSITION_OPERATION,
                "distance": self._DISTANCE_OPERATION,
            }[move_mode]
            return context.failure(
                ActionResultCode.DEVICE_UNAVAILABLE,
                message,
                operation=operation,
                device_id=MOBILE_BASE,
            )
        return handler(controller, parameters, context)

    @staticmethod
    def _move_to_position(
        controller: MobileBase,
        parameters: ActionParameters,
        context: ActionExecutionContext,
    ) -> ActionHandlerResult:
        try:
            location_id = int(parameters.get("id", 0))
            coordinate_id = int(parameters.get("cid", 0))
        except (TypeError, ValueError) as exc:
            message = f"底盘位置参数无效: {exc}"
            return context.failure(
                ActionResultCode.INVALID_PARAMETERS,
                message,
                operation=BaseMoveActionHandler._POSITION_OPERATION,
                device_id=MOBILE_BASE,
            )

        context.log(
            f"底盘位置移动: ID={location_id}, CID={coordinate_id}",
            "info",
        )
        try:
            success = context.invoke(
                BaseMoveActionHandler._POSITION_OPERATION,
                lambda: controller.move_to_position(
                    location_id,
                    coordinate_id,
                ),
            )
        except (ActionCancelledError, ActionTimeoutError):
            raise
        except Exception as exc:
            message = f"执行底盘位置移动出错: {exc}"
            return context.failure(
                ActionResultCode.DEVICE_OPERATION_FAILED,
                message,
                operation=BaseMoveActionHandler._POSITION_OPERATION,
                device_id=MOBILE_BASE,
                error=exc,
            )

        level = "info" if success else "error"
        context.log(
            f"底盘位置移动{'完成' if success else '失败'}: "
            f"ID={location_id}, CID={coordinate_id}",
            level,
        )
        if success:
            return context.success(
                operation=BaseMoveActionHandler._POSITION_OPERATION,
                device_id=MOBILE_BASE,
            )
        return context.failure(
            ActionResultCode.OPERATION_REJECTED,
            f"底盘位置移动失败: ID={location_id}, CID={coordinate_id}",
            operation=BaseMoveActionHandler._POSITION_OPERATION,
            device_id=MOBILE_BASE,
            log=False,
        )

    @staticmethod
    def _move_by_distance(
        controller: MobileBase,
        parameters: ActionParameters,
        context: ActionExecutionContext,
    ) -> ActionHandlerResult:
        try:
            x_cm = float(parameters.get("x", 0.0))
            y_cm = float(parameters.get("y", 0.0))
            angle_degrees = float(parameters.get("angle", 0.0))
        except (TypeError, ValueError) as exc:
            message = f"底盘距离参数无效: {exc}"
            return context.failure(
                ActionResultCode.INVALID_PARAMETERS,
                message,
                operation=BaseMoveActionHandler._DISTANCE_OPERATION,
                device_id=MOBILE_BASE,
            )

        context.log(
            f"底盘距离移动: x={x_cm}cm, y={y_cm}cm, "
            f"angle={angle_degrees}°",
            "info",
        )
        try:
            success = context.invoke(
                BaseMoveActionHandler._DISTANCE_OPERATION,
                lambda: controller.move_slowly(
                    x_cm,
                    y_cm,
                    angle_degrees,
                ),
            )
        except (ActionCancelledError, ActionTimeoutError):
            raise
        except Exception as exc:
            message = f"执行底盘距离移动出错: {exc}"
            return context.failure(
                ActionResultCode.DEVICE_OPERATION_FAILED,
                message,
                operation=BaseMoveActionHandler._DISTANCE_OPERATION,
                device_id=MOBILE_BASE,
                error=exc,
            )

        level = "info" if success else "error"
        context.log(
            f"底盘距离移动{'完成' if success else '失败'}: "
            f"x={x_cm}cm, y={y_cm}cm, angle={angle_degrees}°",
            level,
        )
        if success:
            return context.success(
                operation=BaseMoveActionHandler._DISTANCE_OPERATION,
                device_id=MOBILE_BASE,
            )
        return context.failure(
            ActionResultCode.OPERATION_REJECTED,
            "底盘距离移动失败: "
            f"x={x_cm}cm, y={y_cm}cm, angle={angle_degrees}°",
            operation=BaseMoveActionHandler._DISTANCE_OPERATION,
            device_id=MOBILE_BASE,
            log=False,
        )
