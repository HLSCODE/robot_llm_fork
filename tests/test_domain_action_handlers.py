from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from tool_support import tool_settings
from src.devices.end_effectors.runtime import EndEffectorRuntime
from dataclasses import replace

from src.application import create_application_services
from src.domain.execution_context import ExecutionContext
from src.domain.models import ActionDefinition, ActionType, SequenceItem
from src.configuration.settings import (
    ApplicationSettings,
    ExecutionSettings,
)
from src.devices import (
    ArmId,
    DeviceCapability,
    DeviceRegistration,
    DeviceRuntime,
    DeviceState,
    RobotSystem,
)
from src.devices.runtime.factory import create_device_runtime
from src.devices.runtime.ids import CAMERA, ROBOT_SYSTEM
from src.execution import (
    ActionCancelledError,
    ActionExecutionContext,
    ActionResultCode,
    ExecutionControl,
    ExecutionState,
)
from src.execution.handlers import (
    ChangeToolActionHandler,
    TrajectoryActionHandler,
    TrajectoryHandlerOptions,
    VisionCaptureActionHandler,
    VisionRelocalizationActionHandler,
)
from src.vision.service import VisionService
from src.execution.handlers.vision import MeniscusActionHandler
from src.vision.models import VisionPipelineResult


class _TrajectoryRobot:
    def __init__(
        self,
        completion_values: list[bool],
        control_to_cancel: ExecutionControl | None = None,
    ) -> None:
        self._completion_values = completion_values
        self._control_to_cancel = control_to_cancel
        self.sent: list[tuple[ArmId, Path]] = []

    def start_drag_teaching(self, _arm: ArmId) -> None:
        return None

    def stop_drag_teaching(self, _arm: ArmId) -> None:
        return None

    def save_trajectory(self, _arm: ArmId, _path: str | Path):
        raise NotImplementedError

    def send_trajectory(self, arm: ArmId, path: str | Path) -> None:
        self.sent.append((arm, Path(path)))

    def is_trajectory_complete(self, _arm: ArmId) -> bool:
        if self._control_to_cancel is not None:
            self._control_to_cancel.cancel()
        if self._completion_values:
            return self._completion_values.pop(0)
        return False


class _ToolRack:
    def __init__(self) -> None:
        self.calls: list[tuple[int, bool]] = []

    def change_tool(
        self,
        slot: int,
        *,
        attach: bool,
        eject_tool=None,
    ) -> None:
        if not attach and eject_tool is not None:
            eject_tool()
        self.calls.append((slot, attach))


class _Pipette:
    def __init__(self) -> None:
        self.ejected = False

    def initialize(self) -> bool:
        return True

    def set_absorb_speed(self, _speed_ul_s: int) -> bool:
        return True

    def set_dispense_speed(self, _speed_ul_s: int) -> bool:
        return True

    def absorb(self, _volume_ul: int, _speed_ul_s: int | None = None) -> bool:
        return True

    def dispense(
        self,
        _volume_ul: int,
        _speed_ul_s: int | None = None,
    ) -> bool:
        return True

    def dispense_all(self, _speed_ul_s: int | None = None) -> bool:
        return True

    def eject_tip(self) -> bool:
        self.ejected = True
        return True

    def close(self) -> None:
        return None


def _runtime_with_robot(
    robot,
    capability: DeviceCapability,
) -> DeviceRuntime:
    runtime = DeviceRuntime()
    runtime.register(
        DeviceRegistration(
            device_id=ROBOT_SYSTEM,
            capabilities=frozenset({capability}),
            factory=lambda: robot,
            close=lambda _device: None,
        )
    )
    return runtime


def _action_context(
    control: ExecutionControl | None = None,
) -> tuple[ActionExecutionContext, list[tuple[str, str]]]:
    logs: list[tuple[str, str]] = []
    context = ActionExecutionContext(
        action_name="domain handler test",
        control=control or ExecutionControl(),
        timeout_seconds=1.0,
        log=lambda message, level: logs.append((message, level)),
    )
    return context, logs


class TrajectoryActionHandlerTests(unittest.TestCase):
    def test_blocking_playback_completes_or_propagates_interruption(self):
        from types import SimpleNamespace
        from src.devices.runtime.arm_models import TrajectoryInterruptedError

        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted), TemporaryDirectory() as directory:
                calls = []
                path = Path(directory) / "right.fmv"
                path.write_text("trajectory", encoding="utf-8")

                def execute(arm, file_path):
                    calls.append((arm, file_path))
                    if interrupted:
                        raise TrajectoryInterruptedError("button interrupted")

                runtime = _runtime_with_robot(
                    SimpleNamespace(execute_trajectory=execute), DeviceCapability.TRAJECTORY,
                )
                handler = TrajectoryActionHandler(runtime, TrajectoryHandlerOptions())
                context, logs = _action_context()
                if interrupted:
                    with self.assertRaises(ActionCancelledError):
                        handler({"robot": "robot2", "file_path": str(path)}, context)
                    self.assertNotIn(("轨迹执行完成", "info"), logs)
                else:
                    result = handler({"robot": "robot2", "file_path": str(path)}, context)
                    self.assertTrue(result.successful)
                self.assertEqual([(ArmId.RIGHT, path)], calls)

    def test_trajectory_is_sent_and_polled_through_capability(self):
        robot = _TrajectoryRobot([False, True])
        runtime = _runtime_with_robot(
            robot,
            DeviceCapability.TRAJECTORY,
        )
        handler = TrajectoryActionHandler(
            runtime,
            TrajectoryHandlerOptions(poll_interval_seconds=0.001),
        )
        context, logs = _action_context()

        with TemporaryDirectory() as directory:
            path = Path(directory) / "trajectory.txt"
            path.write_text("trajectory", encoding="utf-8")

            result = handler(
                {"robot": "robot2", "file_path": str(path)},
                context,
            )

            self.assertTrue(result.successful)
            self.assertEqual([(ArmId.RIGHT, path)], robot.sent)
            self.assertIn(("轨迹执行完成", "info"), logs)

    def test_invalid_file_does_not_initialize_robot(self):
        created = 0

        def factory() -> _TrajectoryRobot:
            nonlocal created
            created += 1
            return _TrajectoryRobot([True])

        runtime = DeviceRuntime()
        runtime.register(
            DeviceRegistration(
                device_id=ROBOT_SYSTEM,
                capabilities=frozenset({DeviceCapability.TRAJECTORY}),
                factory=factory,
                close=lambda _device: None,
            )
        )
        context, _logs = _action_context()
        handler = TrajectoryActionHandler(
            runtime,
            TrajectoryHandlerOptions(),
        )

        result = handler(
            {"file_path": "missing-trajectory.txt"},
            context,
        )
        self.assertFalse(result.successful)
        self.assertEqual(ActionResultCode.RESOURCE_NOT_FOUND, result.code)
        self.assertEqual("trajectory.load_file", result.operation)
        self.assertEqual(ROBOT_SYSTEM, result.device_id)
        self.assertEqual(0, created)
        self.assertEqual(
            DeviceState.REGISTERED,
            runtime.snapshot(ROBOT_SYSTEM).state,
        )

    def test_trajectory_polling_does_not_swallow_cancellation(self):
        control = ExecutionControl()
        robot = _TrajectoryRobot([False], control_to_cancel=control)
        runtime = _runtime_with_robot(
            robot,
            DeviceCapability.TRAJECTORY,
        )
        handler = TrajectoryActionHandler(
            runtime,
            TrajectoryHandlerOptions(poll_interval_seconds=0.001),
        )
        context, _logs = _action_context(control)

        with TemporaryDirectory() as directory:
            path = Path(directory) / "trajectory.txt"
            path.write_text("trajectory", encoding="utf-8")

            with self.assertRaises(ActionCancelledError):
                handler({"file_path": path}, context)


class ChangeToolActionHandlerTests(unittest.TestCase):
    def test_change_tool_normalizes_slot_before_device_call(self):
        tool_rack = _ToolRack()
        runtime = _runtime_with_robot(
            tool_rack,
            DeviceCapability.TOOL_RACK,
        )
        pipette = _Pipette()
        runtime.register(
            DeviceRegistration(
                device_id="tool:pipette",
                capabilities=frozenset({DeviceCapability.PIPETTE}),
                factory=lambda: pipette,
                close=lambda _device: None,
            )
        )
        runtime.end_effectors = EndEffectorRuntime(runtime, tool_settings().end_effectors)
        handler = ChangeToolActionHandler(runtime)
        context, _logs = _action_context()

        self.assertTrue(
            handler(
                {"Gun_Position": "2", "Operation": " 放 ", "arm": "right", "tool_id": "pipette"},
                context,
            ).successful
        )
        self.assertEqual([(2, False)], tool_rack.calls)
        self.assertTrue(pipette.ejected)

    def test_invalid_change_tool_parameters_do_not_initialize_robot(self):
        created = 0

        def factory() -> _ToolRack:
            nonlocal created
            created += 1
            return _ToolRack()

        runtime = DeviceRuntime()
        runtime.register(
            DeviceRegistration(
                device_id=ROBOT_SYSTEM,
                capabilities=frozenset({DeviceCapability.TOOL_RACK}),
                factory=factory,
                close=lambda _device: None,
            )
        )
        handler = ChangeToolActionHandler(runtime)
        context, _logs = _action_context()

        self.assertFalse(
            handler(
                {"Gun_Position": "3", "Operation": "取"},
                context,
            ).successful
        )
        self.assertEqual(0, created)


class VisionActionHandlerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = tool_settings()
        self._vision_directory = TemporaryDirectory()
        self.addCleanup(self._vision_directory.cleanup)
        self.vision_settings = replace(
            self.settings.vision,
            vision_debug_save_dir=self._vision_directory.name,
            vision_relocalization_stations_file=str(
                Path(self._vision_directory.name) / "stations.json"
            ),
        )
        self.runtime = create_device_runtime(
            self.settings,
            simulation=True,
        )
        self.context, self.logs = _action_context()

    def tearDown(self) -> None:
        self.runtime.shutdown_all()

    def test_random_meniscus_never_accesses_camera_or_fabricates_measurements(self):
        runtime, devices, measure = Mock(), Mock(), Mock()
        handler = MeniscusActionHandler(devices, measure, runtime)
        with patch("src.execution.handlers.vision.choice", side_effect=[True, False]) as choose:
            for refill, text in ((True, "需要补液"), (False, "不需要补液")):
                params = {
                    "simulate_detection": True,
                    "on_not_detected": "sufficient" if refill else "refill",
                }
                result = handler(params, self.context)
                self.assertTrue(result.successful)
                self.assertFalse(result.device_id)
                choose.assert_called_with((True, False))
                out = result.outputs
                self.assertTrue(out["simulated"])
                self.assertEqual(out["method"], "random_decision")
                self.assertEqual(out["result"], text)
                self.assertIs(out["refill"], refill)
                self.assertIs(out["sufficient"], not refill)
                self.assertFalse(out["detected"])
                self.assertFalse(out["fallback_used"])
                self.assertEqual(out["inference_count"], 0)
                self.assertEqual(out["frames_processed"], 0)
                for key in (
                    "height_px",
                    "diameter_px",
                    "surface_y",
                    "tip_y",
                    "threshold_px",
                    "reference_height_px",
                    "score",
                    "tube_score",
                ):
                    self.assertIsNone(out[key])
                self.assertIn("模拟", self.logs[-1][0])
                self.assertIn(text, self.logs[-1][0])
        self.assertFalse(runtime.mock_calls)
        self.assertFalse(devices.mock_calls)
        measure.assert_not_called()

    def test_fixed_meniscus_is_repeatable_without_randomness_camera_or_fallback(self):
        runtime, devices, measure = Mock(), Mock(), Mock()
        handler = MeniscusActionHandler(devices, measure, runtime)
        with patch("src.execution.handlers.vision.choice") as choose:
            for mode, refill, text in (
                ("refill", True, "需要补液"),
                ("sufficient", False, "不需要补液"),
            ):
                params = {
                    "simulate_detection": True,
                    "simulation_result": mode,
                    "on_not_detected": "sufficient" if refill else "refill",
                }
                for _ in range(2):
                    result = handler(params, self.context)
                    self.assertTrue(result.successful)
                    out = result.outputs
                    self.assertTrue(out["simulated"])
                    self.assertEqual(out["method"], "fixed_decision")
                    self.assertEqual(out["result"], text)
                    self.assertIs(out["refill"], refill)
                    self.assertIs(out["sufficient"], not refill)
                    self.assertFalse(out["detected"])
                    self.assertFalse(out["fallback_used"])
                    self.assertIsNone(out["height_px"])
                    self.assertEqual(out["frames_processed"], 0)
                    self.assertEqual(out["inference_count"], 0)
                    self.assertIn("固定", self.logs[-1][0])
                    self.assertIn(text, self.logs[-1][0])
        choose.assert_not_called()
        self.assertFalse(runtime.mock_calls)
        self.assertFalse(devices.mock_calls)
        measure.assert_not_called()

    def test_meniscus_bad_simulation_flag_is_rejected_and_cancel_still_applies(self):
        runtime, measure = Mock(), Mock()
        handler = MeniscusActionHandler(self.runtime, measure, runtime)
        invalid = handler({"simulate_detection": "false", "camera_name": "right"}, self.context)
        self.assertEqual(invalid.code, ActionResultCode.INVALID_PARAMETERS)
        for mode in ("unknown", [], None):
            invalid = handler({"simulate_detection": True, "simulation_result": mode}, self.context)
            self.assertEqual(invalid.code, ActionResultCode.INVALID_PARAMETERS)
        self.context.control.cancel()
        with self.assertRaises(ActionCancelledError):
            handler({"simulate_detection": True}, self.context)
        with self.assertRaises(ActionCancelledError):
            handler({"simulate_detection": True, "simulation_result": "refill"}, self.context)
        self.assertFalse(runtime.mock_calls)
        measure.assert_not_called()

    def test_meniscus_camera_failure_is_not_an_empty_tube_measurement(self):
        runtime = Mock()
        measure = Mock(side_effect=RuntimeError("no frame"))
        handler = MeniscusActionHandler(self.runtime, measure, runtime)
        result = handler({"camera_name": "wrist", "on_not_detected": "refill"}, self.context)
        self.assertEqual(ActionResultCode.DEVICE_OPERATION_FAILED, result.code)
        self.assertFalse(result.outputs)
        runtime.activate_for_execution.assert_called_once_with(("wrist",), require_depth=False)
        runtime.defer_idle_shutdown.assert_called_once()

    def test_unchecked_meniscus_uses_the_selected_camera_and_not_random_choice(self):
        runtime = Mock()
        measure = Mock(
            return_value=VisionPipelineResult(
                True, 1, 1, {"detected": True, "height_px": 152, "threshold_px": 170}
            )
        )
        handler = MeniscusActionHandler(self.runtime, measure, runtime)
        with patch("src.execution.handlers.vision.choice") as choose:
            result = handler(
                {
                    "camera_name": "right",
                    "upright": True,
                    "simulate_detection": False,
                    "simulation_result": "sufficient",
                },
                self.context,
            )
        choose.assert_not_called()
        measure.assert_called_once_with(runtime.activate_for_execution.return_value, "right", True)
        runtime.defer_idle_shutdown.assert_called_once()
        self.assertTrue(result.successful)
        self.assertIs(result.outputs["simulated"], False)
        self.assertEqual(result.outputs["result"], "需要补液")
        self.assertEqual(result.outputs["height_px"], 152)

    def test_meniscus_missing_observation_uses_explicit_decision_without_faking_measurement(self):
        for reason in ("tube_not_found", "meniscus_not_found"):
            out = {
                "detected": False,
                "reason": reason,
                "height_px": None,
                "refill": None,
                "result": None,
            }
            measure = Mock(return_value=VisionPipelineResult(True, 1, 1, out))
            handler = MeniscusActionHandler(self.runtime, measure, Mock())
            for policy, refill in (("refill", True), ("sufficient", False), ("unknown", None)):
                result = handler({"camera_name": "wrist", "on_not_detected": policy}, self.context)
                self.assertTrue(result.successful)
                self.assertFalse(result.outputs["detected"])
                self.assertIsNone(result.outputs["height_px"])
                self.assertIs(result.outputs["refill"], refill)
                self.assertIs(result.outputs["sufficient"], None if refill is None else not refill)
                self.assertIs(result.outputs["fallback_used"], refill is not None)
                self.assertIsNone(result.outputs["result"])
                self.assertIsNone(out["refill"])

    def test_meniscus_unknown_fallback_value_rejected_before_camera_access(self):
        runtime = Mock()
        handler = MeniscusActionHandler(self.runtime, Mock(), runtime)
        result = handler({"camera_name": "wrist", "on_not_detected": "yes"}, self.context)
        self.assertEqual(result.code, ActionResultCode.INVALID_PARAMETERS)
        runtime.activate_for_execution.assert_not_called()

    def test_meniscus_invalid_measurement_cannot_produce_a_decision(self):
        for height, threshold in ((True, 198), (198, None), ("198", 198)):
            observation = VisionPipelineResult(
                True, 1, 1, {"detected": True, "height_px": height, "threshold_px": threshold}
            )
            handler = MeniscusActionHandler(self.runtime, Mock(return_value=observation), Mock())
            result = handler({"camera_name": "wrist"}, self.context)
            self.assertEqual(result.code, ActionResultCode.INVALID_OUTPUT)
            self.assertFalse(result.outputs)

    def test_meniscus_requires_a_boolean_orientation_before_camera_activation(self):
        runtime = Mock()
        handler = MeniscusActionHandler(self.runtime, Mock(), runtime)
        result = handler({"camera_name": "wrist", "upright": "false"}, self.context)
        self.assertEqual(ActionResultCode.INVALID_PARAMETERS, result.code)
        runtime.activate_for_execution.assert_not_called()

    def test_capture_executor_receives_runtime_owned_devices(self):
        received: list[tuple[object, object, dict]] = []

        def executor(
            robot,
            camera,
            parameters,
            settings,
            log,
            _debug_directory,
        ) -> VisionPipelineResult:
            received.append((robot, camera, parameters))
            self.assertIs(self.vision_settings, settings)
            log("capture executor called")
            return VisionPipelineResult(True, frames_processed=1, inference_count=1)

        vision = VisionService(
            self.vision_settings,
            ExecutionContext(),
            capture_pipeline=executor,
        )
        handler = VisionCaptureActionHandler(self.runtime, vision)

        self.assertTrue(
            handler(
                {"workflow": "bottle"},
                self.context,
            ).successful
        )
        robot, camera, parameters = received[0]
        self.assertIs(
            robot._robot,
            self.runtime.require(ROBOT_SYSTEM, RobotSystem),
        )
        self.assertIs(camera, self.runtime.get_if_ready(CAMERA))
        self.assertEqual({"workflow": "bottle"}, parameters)
        self.assertIn(("capture executor called", "info"), self.logs)

    def test_relocalization_receives_shared_execution_context(self):
        domain_context = ExecutionContext()
        received_contexts: list[ExecutionContext] = []

        def executor(
            _robot,
            _camera,
            _parameters,
            execution_context,
            settings,
            _station_storage,
            _debug_directory,
            log,
        ) -> VisionPipelineResult:
            received_contexts.append(execution_context)
            self.assertIs(self.vision_settings, settings)
            log("relocalization executor called")
            return VisionPipelineResult(True, frames_processed=1, inference_count=1)

        vision = VisionService(
            self.vision_settings,
            domain_context,
            relocalization_pipeline=executor,
        )
        handler = VisionRelocalizationActionHandler(self.runtime, vision)

        self.assertTrue(
            handler(
                {"station_id": "A"},
                self.context,
            ).successful
        )
        self.assertEqual([domain_context], received_contexts)
        self.assertIn(
            ("relocalization executor called", "info"),
            self.logs,
        )

    def test_relocalization_configuration_error_is_rejected(self):
        def executor(
            _robot,
            _camera,
            _parameters,
            _execution_context,
            _settings,
            _station_storage,
            _debug_directory,
            _log,
        ) -> VisionPipelineResult:
            raise ValueError(
                "no camera profile is assigned to role 'relocalization' for arm 'right'"
            )

        vision = VisionService(
            self.vision_settings,
            ExecutionContext(),
            relocalization_pipeline=executor,
        )
        handler = VisionRelocalizationActionHandler(self.runtime, vision)

        result = handler({"station_id": "A", "arm": "right"}, self.context)

        self.assertEqual(ActionResultCode.OPERATION_REJECTED, result.code)
        self.assertIn("视觉重定位配置无效", result.message)
        self.assertIn("relocalization", result.message)

    def test_vision_executor_does_not_swallow_cancellation(self):
        control = ExecutionControl()
        context, _logs = _action_context(control)

        def executor(
            _robot,
            _camera,
            _parameters,
            _settings,
            _log,
            _debug_directory,
        ) -> VisionPipelineResult:
            control.cancel()
            return VisionPipelineResult(True, frames_processed=1, inference_count=1)

        vision = VisionService(
            self.vision_settings,
            ExecutionContext(),
            capture_pipeline=executor,
        )
        handler = VisionCaptureActionHandler(self.runtime, vision)

        with self.assertRaises(ActionCancelledError):
            handler({}, context)


class DomainHandlerIntegrationTests(unittest.TestCase):
    def test_change_tool_and_trajectory_use_unified_registry(self):
        settings = replace(
            ApplicationSettings.defaults(),
            execution=ExecutionSettings(
                execution_trajectory_poll_interval_seconds=0.001,
            ),
        )
        services = create_application_services(settings, simulation=True)

        with TemporaryDirectory() as directory:
            path = Path(directory) / "trajectory.txt"
            path.write_text("trajectory", encoding="utf-8")
            definitions = (
                ActionDefinition(
                    id="tool",
                    name="change tool",
                    type=ActionType.CHANGE_GUN,
                    parameters={
                        "Gun_Position": "1",
                        "Operation": "取",
                    },
                ),
                ActionDefinition(
                    id="trajectory",
                    name="run trajectory",
                    type=ActionType.TRAJECTORY,
                    parameters={
                        "robot": "robot1",
                        "file_path": str(path),
                    },
                ),
            )
            sequence = [
                SequenceItem.from_definition(definition)
                for definition in definitions
            ]

            final = services.execution.start_entries(
                sequence,
                origin="test",
            ).wait(1)

        self.assertEqual(ExecutionState.SUCCEEDED, final.state)
        self.assertFalse(services.devices.shutdown_all())


if __name__ == "__main__":
    unittest.main()
