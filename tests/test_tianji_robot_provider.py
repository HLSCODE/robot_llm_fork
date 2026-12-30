from __future__ import annotations

import unittest
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Thread
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from dataclasses import replace

from src.configuration.settings import (
    ApplicationSettings,
    RealManRobotSettings,
    RobotConfiguration,
    RobotSettings,
    TianjiRobotSettings,
)
from src.devices.robots.registry import resolve_robot_provider
from src.devices.robots.tianji.adapter import TianjiRobotAdapter
from src.devices.robots.tianji.driver import TianjiRobotDriver
from src.devices.robots.tianji.provider import TianjiProviderSettings
from src.devices.runtime.arm_models import (
    ArmId,
    CartesianPose,
    MotionMode,
    MotionOptions,
    JointVector,
    RobotOperationError,
)
from src.devices.runtime.models import DeviceCapability, StopMode


class _FakeSdkRuntime:
    def __init__(self) -> None:
        self.initialize_count = 0
        self.close_count = 0
        self.stops: list[str] = []
        self.drag: list[tuple[str, bool]] = []
        self.collecting = False
        self.recordings: list[str] = []
        self.trajectories: list[tuple[str, str, bool]] = []
        self.joint_moves: list[tuple[str, tuple[float, ...], int, bool]] = []
        self.pose_increments: list[tuple[str, tuple[float, ...], int, bool]] = []
        self.moves: list[tuple[str, tuple[float, ...], int, bool]] = []
        self.joint_pose_moves: list[tuple[str, tuple[float, ...], int, bool]] = []
        self.states = {
            "A": {
                "pose": [0.1, 0.2, 0.3, 0.01, 0.02, 0.03],
                "joints": [1.0] * 7,
                "error_code": 0,
            },
            "B": {
                "pose": [0.4, 0.5, 0.6, 0.04, 0.05, 0.06],
                "joints": [2.0] * 7,
                "error_code": 0,
            },
        }

    def initialize(self) -> None:
        self.initialize_count += 1

    def move_linear(
        self,
        arm: str,
        pose: Sequence[float],
        *,
        velocity_percent: int,
        blocking: bool,
        stop_requested: Callable[[], bool] | None = None,
    ) -> None:
        self.moves.append((arm, tuple(pose), velocity_percent, blocking))

    def read_state(self, arm: str) -> dict[str, object]:
        return self.states[arm]

    def move_joint_pose(
        self, arm: str, pose: Sequence[float], *, velocity_percent: int, blocking: bool
    ) -> None:
        self.joint_pose_moves.append((arm, tuple(pose), velocity_percent, blocking))

    def move_joints(
        self, arm: str, joints: Sequence[float], *, velocity_percent: int, blocking: bool
    ) -> None:
        self.joint_moves.append((arm, tuple(joints), velocity_percent, blocking))

    def quick_stop(self, arm: str) -> None:
        self.stops.append(arm)

    def move_linear_step(
        self, arm: str, pose: Sequence[float], *, velocity_percent: int, blocking: bool
    ) -> None:
        self.pose_increments.append((arm, tuple(pose), velocity_percent, blocking))

    def emergency_stop(self) -> None:
        self.stops.append("AB")

    def set_drag_mode(self, arm: str, *, enabled: bool) -> None:
        self.drag.append((arm, enabled))

    def collect_data(self) -> bool:
        if self.collecting:
            return False
        self.collecting = True
        return True

    def save_recording(self, directory: str) -> bool:
        if not self.collecting:
            return False
        self.recordings.append(directory)
        self.collecting = False
        return True

    def run_trajectory(self, arm: str, path: str, *, blocking: bool) -> int:
        self.trajectories.append((arm, path, blocking))
        return 0

    def close(self) -> None:
        self.close_count += 1


class _NativeSdkFailure(RuntimeError):
    native_code = 37
    detail = "controller rejected target"


class _FailingMoveRuntime(_FakeSdkRuntime):
    def move_linear(
        self,
        arm: str,
        pose: Sequence[float],
        *,
        velocity_percent: int,
        blocking: bool,
        stop_requested: Callable[[], bool] | None = None,
    ) -> None:
        del arm, pose, velocity_percent, blocking
        raise _NativeSdkFailure


def _driver(
    runtime: _FakeSdkRuntime | None = None,
) -> tuple[TianjiRobotDriver, _FakeSdkRuntime]:
    selected = runtime or _FakeSdkRuntime()
    identity = (
        (1.0, 0.0, 0.0, 0.0),
        (0.0, 1.0, 0.0, 0.0),
        (0.0, 0.0, 1.0, 0.0),
        (0.0, 0.0, 0.0, 1.0),
    )
    driver = TianjiRobotDriver(
        "192.168.1.190",
        subscription_interval_seconds=0.01,
        left_base_transform=identity,
        right_base_transform=identity,
        left_tool_transform=identity,
        right_tool_transform=identity,
        joint_limits_rad=((-3.14, 3.14),) * 7,
        sdk_runtime=selected,
    )
    return driver, selected


class TianjiProviderTests(unittest.TestCase):
    def test_standstill_without_teaching_uses_original_runtime_check(self) -> None:
        class StationaryRuntime(_FakeSdkRuntime):
            def confirm_standstill(self) -> bool:
                return True

        driver, _ = _driver(StationaryRuntime())
        self.addCleanup(driver.close)
        self.assertTrue(driver.confirm_standstill())

    def test_invalid_motion_tolerances_are_rejected(self) -> None:
        for name in (
            "movej_tolerance", "movej_p_tolerance", "movel_tolerance",
            "movel_step_tolerance", "run_trajectory_tolerance",
        ):
            for value in (0, -0.01, float("nan"), float("inf"), True):
                with self.subTest(field=name, value=value):
                    with self.assertRaisesRegex(ValueError, name):
                        replace(TianjiRobotSettings(), **{name: value})

    def test_provider_passes_all_tolerances_to_sdk_runtime(self) -> None:
        from src.devices.robots.tianji.provider import _create_tianji_robot

        tolerances = {
            "movej_tolerance": 0.003,
            "movej_p_tolerance": 0.004,
            "movel_tolerance": 0.005,
            "movel_step_tolerance": 0.006,
            "run_trajectory_tolerance": 0.007,
        }
        configuration = RobotConfiguration(
            common=RobotSettings(provider="tianji"),
            realman=RealManRobotSettings(),
            tianji=replace(TianjiRobotSettings(), **tolerances),
        )
        with patch(
            "src.devices.robots.tianji.driver._OfficialTianjiSdkRuntime",
            return_value=_FakeSdkRuntime(),
        ) as factory:
            robot = _create_tianji_robot(configuration)
            try:
                for name, expected in tolerances.items():
                    self.assertEqual(expected, factory.call_args.kwargs[name])
            finally:
                robot.close()

    def test_recording_directory_follows_configured_robot_profile(self) -> None:
        with TemporaryDirectory() as directory:
            defaults = ApplicationSettings.defaults()
            settings = replace(
                defaults,
                robot=replace(defaults.robot, provider="tianji", profile_id="lab-tianji"),
                data=replace(defaults.data, robot_data_dir=directory),
            )
            self.assertEqual(
                str((Path(directory) / "profiles/lab-tianji/trajectories").resolve()),
                settings.robot_configuration().trajectory_directory,
            )

    def test_installed_sdk_configuration_and_public_motion_boundary(self) -> None:
        try:
            from tj_robot_proj import Arm
        except ImportError:
            self.skipTest("platform Tianji SDK wheel is not installed")
        from src.devices.robots.tianji.driver import _OfficialTianjiSdkRuntime

        settings = TianjiRobotSettings()
        client = MagicMock()
        client.movel.return_value = 0
        client.movej.return_value = client.movej_p.return_value = 0
        with (
            TemporaryDirectory() as directory,
            patch("src.devices.robots.tianji.driver.wait_for_standstill"),
            patch(
                "tj_robot_proj.RobotClient",
                return_value=client,
            ) as factory,
        ):
            runtime = _OfficialTianjiSdkRuntime(
                controller_ip=settings.controller_ip,
                subscription_interval_seconds=settings.subscription_interval_seconds,
                left_base_transform=settings.left_base_transform,
                right_base_transform=settings.right_base_transform,
                left_tool_transform=settings.left_tool_transform,
                right_tool_transform=settings.right_tool_transform,
                joint_limits_rad=settings.joint_limits_rad,
                trajectory_directory=directory,
                movej_tolerance=0.003,
                movej_p_tolerance=0.004,
                movel_tolerance=0.005,
                movel_step_tolerance=0.006,
                run_trajectory_tolerance=0.007,
            )
            config = factory.call_args.args[0]
            self.assertEqual(tuple(range(7)), config.left_arm_collection_data_option.data_types)
            self.assertEqual(Arm.RIGHT, config.right_arm_collection_data_option.arm)
            self.assertEqual(str(Path(directory).resolve()), config.traj_data_dir)
            runtime.move_joints("B", [1.0] * 7, velocity_percent=12, blocking=False)
            client.movej.assert_called_once_with(
                Arm.RIGHT,
                joints_deg=[1.0] * 7,
                vel=12,
                is_block=False,
                tolerance=0.003,
            )
            runtime.move_joint_pose("A", [0.1, 0.2, 0.3, 0, 0, 0],
                                    velocity_percent=14, blocking=False)
            args, kwargs = client.movej_p.call_args
            self.assertEqual(Arm.LEFT, args[0])
            self.assertEqual([0.1, 0.2, 0.3], list(args[1].translation))
            self.assertEqual({"vel": 14, "is_block": False, "tolerance": 0.004}, kwargs)
            runtime.move_linear("A", [0] * 6, velocity_percent=15, blocking=True)
            self.assertEqual(0.005, client.movel.call_args.kwargs["tolerance"])
            runtime.move_linear("A", [0] * 6, velocity_percent=5, blocking=True, tolerance=0.00001)
            self.assertEqual(0.00001, client.movel.call_args.kwargs["tolerance"])
            runtime.move_linear("A", [0] * 6, velocity_percent=15, blocking=True)
            self.assertEqual(0.005, client.movel.call_args.kwargs["tolerance"])
            runtime.move_linear_step("B", [0] * 6, velocity_percent=16, blocking=True)
            self.assertEqual(0.006, client.movel_step.call_args.kwargs["tolerance"])
            runtime.run_trajectory("A", "recording.fmv", blocking=True)
            self.assertEqual(0.007, client.run_trajectory.call_args.kwargs["tolerance"])
            runtime.quick_stop("A")
            client.quick_stop.assert_called_once_with(Arm.LEFT)
            runtime.emergency_stop()
            client.soft_emergency_stop.assert_called_once_with()
            runtime.close()

    def test_registry_exposes_only_public_sdk_capabilities(self) -> None:
        provider = resolve_robot_provider(RobotSettings(provider="tianji"))

        self.assertEqual("tianji", provider.name)
        self.assertIn(DeviceCapability.ARM_MOTION, provider.capabilities)
        self.assertIn(DeviceCapability.ARM_STATE, provider.capabilities)
        self.assertIn(DeviceCapability.QUICK_STOP, provider.capabilities)
        self.assertIn(DeviceCapability.EMERGENCY_STOP, provider.capabilities)
        self.assertNotIn(DeviceCapability.GRIPPER, provider.capabilities)
        self.assertIn(DeviceCapability.TRAJECTORY, provider.capabilities)

    def test_provider_settings_include_sdk_session_configuration(self) -> None:
        settings = TianjiProviderSettings.from_settings(
            RobotConfiguration(
                common=RobotSettings(provider="tianji"),
                realman=RealManRobotSettings(),
                tianji=TianjiRobotSettings(
                    model="tj-dual-7",
                    controller_ip="10.0.0.8",
                    subscription_interval_seconds=0.02,
                ),
            )
        )

        self.assertEqual("10.0.0.8", settings.controller_ip)
        self.assertEqual("tj-dual-7", settings.model)
        self.assertEqual(0.02, settings.subscription_interval_seconds)
        self.assertEqual(7, len(settings.joint_limits_rad))


class TianjiMotionLoggingTests(unittest.TestCase):
    def setUp(self) -> None:
        from src.devices.robots.tianji.driver import _OfficialTianjiSdkRuntime

        # Exercise the SDK call boundary without importing the wheel or connecting.
        self.runtime = _OfficialTianjiSdkRuntime.__new__(_OfficialTianjiSdkRuntime)
        self.client = self.runtime._client = MagicMock()
        self.runtime._arm_type = {"A": "left", "B": "right"}
        self.runtime._pose_factory = tuple
        self.runtime._movej_tolerance = self.runtime._movej_p_tolerance = 0.001
        self.runtime._movel_tolerance = 0.002
        self.driver, _ = _driver()
        self.driver._runtime = self.runtime
        self.addCleanup(self.driver.close)

    def test_stop_while_logging_prevents_dispatch(self) -> None:
        self.client.movej.return_value = self.client.movel.return_value = 0
        self.client.movej_p.return_value = 0
        with patch(
            "src.devices.robots.tianji.driver.logger.info",
            side_effect=lambda *_: self.driver.quick_stop("A"),
        ):
            with self.assertRaisesRegex(RuntimeError, "停止后"):
                self.driver.move_to_joints("A", [1.5] * 7, velocity_percent=20, blocking=True)
            for linear in (True, False):
                with self.assertRaisesRegex(RuntimeError, "停止后"):
                    self.driver.move_to_pose(
                        "A", [0.1] * 6, linear=linear, velocity_percent=15, blocking=False,
                    )
        self.client.movej.assert_not_called()
        self.client.movel.assert_not_called()
        self.client.movej_p.assert_not_called()

    def test_joint_calls_log_arm_type_and_target_without_claiming_standstill(self) -> None:
        self.client.movej.return_value = self.client.movej_p.return_value = 0
        with self.assertLogs("src.devices.robots.tianji.driver") as logs:
            self.driver.move_to_joints("B", [1.5] * 7, velocity_percent=20, blocking=True)
            self.driver.move_to_pose("A", [0.2] * 6, linear=False, velocity_percent=15, blocking=False)
        start, end, pose_start, pose_end = logs.output
        self.assertIn("天机右臂 MoveJ 准备调用 SDK，速度 20%，blocking=True", start)
        self.assertIn("目标关节角（°）", start)
        self.assertIn(str((1.5,) * 7), start)
        self.assertIn("天机右臂 MoveJ SDK 返回，结果 0，耗时", end)
        self.assertIn("天机左臂 MoveJ_P 准备调用 SDK，速度 15%，blocking=False", pose_start)
        self.assertIn(str((0.2,) * 6), pose_start)
        self.assertIn("天机左臂 MoveJ_P SDK 返回", pose_end)
        self.assertNotIn("停稳", "".join(logs.output))
        self.assertEqual(2, len(self.client.method_calls))

    def test_movel_sdk_return_is_logged_before_standstill(self) -> None:
        self.client.movel.return_value = 0
        with (
            patch("src.devices.robots.tianji.driver.monotonic", side_effect=(7.0, 8.125)),
            patch("src.devices.robots.tianji.driver.wait_for_standstill") as wait,
            self.assertLogs("src.devices.robots.tianji.driver") as logs,
        ):
            self.driver.move_to_pose("B", [0.1] * 6, linear=True, velocity_percent=3, blocking=True)
        start, end, settled = logs.output
        self.assertIn("天机右臂 MoveL 准备调用 SDK，速度 3%，blocking=True", start)
        self.assertIn("目标位姿（m/rad）", start)
        self.assertIn("天机右臂 MoveL SDK 返回，结果 0，耗时 1.125 s", end)
        self.assertIn("天机右臂 MoveL 已停稳", settled)
        wait.assert_called_once()

    def test_sdk_exception_logs_elapsed_time_and_preserves_error(self) -> None:
        error = _NativeSdkFailure()
        self.client.movej.side_effect = error
        with (
            self.assertLogs("src.devices.robots.tianji.driver") as logs,
            self.assertRaises(_NativeSdkFailure) as caught,
        ):
            self.driver.move_to_joints("A", [0] * 7, velocity_percent=10, blocking=True)
        self.assertIs(caught.exception, error)
        self.assertIn("天机左臂 MoveJ SDK 异常，耗时", logs.output[-1])
        self.assertIn("_NativeSdkFailure", logs.output[-1])
        self.client.movej.assert_called_once()


class TianjiDriverTests(unittest.TestCase):
    def test_blocking_playback_requires_explicit_success(self) -> None:
        from src.devices.runtime.arm_models import TrajectoryInterruptedError

        driver, runtime = _driver()
        self.addCleanup(driver.close)
        adapter = TianjiRobotAdapter(driver, default_motion=MotionOptions())
        with TemporaryDirectory() as directory:
            path = Path(directory) / "right.fmv"
            path.write_text("PoinType=9@1\n", encoding="utf-8")
            adapter.execute_trajectory(ArmId.RIGHT, path)
            self.assertEqual([("B", str(path.resolve()), True)], runtime.trajectories)
            with patch.object(runtime, "run_trajectory", return_value=1):
                with self.assertRaises(TrajectoryInterruptedError):
                    adapter.execute_trajectory(ArmId.RIGHT, path)
            for invalid in (None, True, 2):
                with self.subTest(result=invalid), patch.object(
                    runtime, "run_trajectory", return_value=invalid,
                ), self.assertRaises(RobotOperationError):
                    adapter.execute_trajectory(ArmId.RIGHT, path)

    def test_driver_initializes_and_preserves_public_sdk_units(self) -> None:
        driver, runtime = _driver()
        self.addCleanup(driver.close)

        state = driver.read_state("A")
        succeeded = driver.move_to_pose(
            "B",
            [0.4, 0.5, 0.6, 0.1, 0.2, 0.3],
            linear=True,
            velocity_percent=20,
            blocking=False,
        )

        self.assertTrue(succeeded)
        self.assertEqual(1, runtime.initialize_count)
        self.assertEqual([0.1, 0.2, 0.3, 0.01, 0.02, 0.03], state["pose"])
        self.assertEqual([1.0] * 7, state["joints"])
        self.assertEqual(
            ("B", (0.4, 0.5, 0.6, 0.1, 0.2, 0.3), 20, False),
            runtime.moves[-1],
        )

    def test_teaching_tolerance_reaches_runtime_without_changing_normal_calls(self) -> None:
        driver, runtime = _driver()
        self.addCleanup(driver.close)
        adapter = TianjiRobotAdapter(driver, default_motion=MotionOptions())
        pose = CartesianPose(.101, .2, .3, 0, 0, 0)
        with patch.object(runtime, "move_linear") as move:
            adapter.move_to_pose(ArmId.LEFT, pose, MotionMode.LINEAR,
                                 MotionOptions(velocity_percent=5, cartesian_tolerance=.0001))
            self.assertEqual(.0001, move.call_args.kwargs["tolerance"])
            adapter.move_to_pose(ArmId.LEFT, pose, MotionMode.LINEAR)
            self.assertNotIn("tolerance", move.call_args.kwargs)

    def test_invalid_command_tolerance_never_reaches_sdk(self) -> None:
        driver, runtime = _driver()
        self.addCleanup(driver.close)
        for value in (0, -1, float("nan"), float("inf"), True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                MotionOptions(cartesian_tolerance=value)
            with self.subTest(driver_value=value), self.assertRaises(ValueError):
                driver.move_to_pose("A", [0] * 6, linear=True, velocity_percent=5,
                                    blocking=True, cartesian_tolerance=value)
        self.assertEqual([], runtime.moves)

    def test_sdk_none_detail_preserves_original_message_and_exception_chain(self) -> None:
        driver, runtime = _driver()
        self.addCleanup(driver.close)
        adapter = TianjiRobotAdapter(driver, default_motion=MotionOptions())
        for detail in (None, "", "  ", "native planner rejected"):
            error = RuntimeError("Linear trajectory planning failed")
            error.detail = detail
            error.native_code = 42
            with self.subTest(detail=detail), patch.object(runtime, "move_linear", side_effect=error):
                with self.assertRaises(RobotOperationError) as caught:
                    adapter.move_to_pose(ArmId.LEFT, CartesianPose(.1, .2, .3, 0, 0, 0), MotionMode.LINEAR)
                expected = (detail or "").strip() or "Linear trajectory planning failed"
                self.assertEqual(expected, caught.exception.detail)
                self.assertIs(error, caught.exception.__cause__)
                self.assertEqual(42, caught.exception.code)

    def test_close_is_idempotent(self) -> None:
        driver, runtime = _driver()

        driver.close()
        driver.close()

        self.assertEqual(1, runtime.close_count)

    def test_adapter_maps_arm_ids_and_state(self) -> None:
        driver, _ = _driver()
        self.addCleanup(driver.close)
        adapter = TianjiRobotAdapter(driver, default_motion=MotionOptions())

        state = adapter.read_arm_state(ArmId.RIGHT)
        adapter.move_to_pose(
            ArmId.LEFT,
            CartesianPose(0.1, 0.2, 0.3, 0.0, 0.0, 0.0),
            MotionMode.LINEAR,
            MotionOptions(blocking=False),
        )

        self.assertEqual(ArmId.RIGHT, state.arm)
        assert state.joints is not None
        self.assertEqual((2.0,) * 7, state.joints.positions_deg)

    def test_adapter_rejects_capabilities_missing_from_public_sdk(self) -> None:
        driver, _ = _driver()
        self.addCleanup(driver.close)
        adapter = TianjiRobotAdapter(driver, default_motion=MotionOptions())

        with self.assertRaisesRegex(ValueError, "unsupported robot stop mode"):
            adapter.stop(StopMode.CONTROLLED)

    def test_cartesian_joint_motion_uses_pose_interface(self) -> None:
        driver, runtime = _driver()
        self.addCleanup(driver.close)
        adapter = TianjiRobotAdapter(driver, default_motion=MotionOptions())
        pose = CartesianPose(0.1, 0.2, 0.3, 0.0, 0.0, 0.0)
        adapter.move_to_pose(ArmId.RIGHT, pose, MotionMode.JOINT,
                             MotionOptions(velocity_percent=15, blocking=False))
        self.assertEqual([("B", tuple(pose.to_list()), 15, False)], runtime.joint_pose_moves)
        self.assertEqual([], runtime.moves)
        self.assertEqual([], runtime.joint_moves)

    def test_action_speed_reaches_sdk_for_pose_and_joint_targets(self) -> None:
        driver, runtime = _driver()
        self.addCleanup(driver.close)
        adapter = TianjiRobotAdapter(
            driver, default_motion=MotionOptions(velocity_percent=12, blocking=False),
        )
        pose = CartesianPose(0.1, 0.2, 0.3, 0.0, 0.0, 0.0)
        joints = JointVector.from_iterable([10] * 7)
        adapter.move_to_pose(ArmId.LEFT, pose, MotionMode.LINEAR, velocity_percent=4)
        adapter.move_to_pose(ArmId.LEFT, pose, MotionMode.JOINT, velocity_percent=5)
        adapter.move_to_joints(ArmId.LEFT, joints, velocity_percent=6)
        adapter.move_to_joints(ArmId.LEFT, joints)
        self.assertEqual((4, False), runtime.moves[-1][2:])
        self.assertEqual((5, False), runtime.joint_pose_moves[-1][2:])
        self.assertEqual([(6, False), (12, False)], [call[2:] for call in runtime.joint_moves])

    def test_joint_targets_are_separate_and_rejected_before_sdk_clipping(self) -> None:
        driver, runtime = _driver()
        self.addCleanup(driver.close)
        adapter = TianjiRobotAdapter(driver, default_motion=MotionOptions())
        adapter.move_to_joints(
            ArmId.RIGHT,
            JointVector((10.0,) * 7),
            MotionOptions(blocking=False),
        )
        self.assertEqual(("B", (10.0,) * 7, 10, False), runtime.joint_moves[0])
        for target in ([0.0] * 6, [float("nan")] * 7, [200.0] * 7):
            with self.subTest(target=target), self.assertRaises((ValueError, RuntimeError)):
                driver.move_to_joints("A", target, velocity_percent=10, blocking=False)
        self.assertEqual(1, len(runtime.joint_moves))

    def test_two_arm_blocking_calls_are_independent_and_close_waits_for_both(self) -> None:
        both = Barrier(3, timeout=3)
        release = Event()

        class Rendezvous(_FakeSdkRuntime):
            def move_linear(self, arm, pose, **kwargs):
                super().move_linear(arm, pose, **kwargs)
                both.wait()
                assert release.wait(3)

            def move_joints(self, arm, joints, **kwargs):
                super().move_joints(arm, joints, **kwargs)
                both.wait()
                assert release.wait(3)

        driver, runtime = _driver(Rendezvous())
        with ThreadPoolExecutor(max_workers=3) as pool:
            left = pool.submit(
                driver.move_to_pose, "A", [0] * 6,
                linear=True, velocity_percent=12, blocking=True,
            )
            right = pool.submit(
                driver.move_to_joints, "B", [0] * 7, velocity_percent=20, blocking=True,
            )
            try:
                both.wait()
                self.assertFalse(driver.confirm_standstill())
                closing = pool.submit(driver.close)
                driver.emergency_stop()
                self.assertEqual(runtime.stops, ["AB"])
                self.assertFalse(closing.done())
                self.assertEqual(runtime.close_count, 0)
            finally:
                release.set()
            left.result(3)
            right.result(3)
            closing.result(3)
        self.assertEqual(runtime.close_count, 1)
        self.assertEqual(runtime.moves[0][2:], (12, True))
        self.assertEqual(runtime.joint_moves[0][2:], (20, True))

    def test_pose_poll_skips_a_busy_arm_without_waiting_or_reading_the_sdk(self) -> None:
        entered, release = Event(), Event()

        class BlockingRuntime(_FakeSdkRuntime):
            def move_linear(self, arm, pose, **kwargs):
                entered.set()
                assert release.wait(4)

        driver, runtime = _driver(BlockingRuntime())
        self.addCleanup(driver.close)
        adapter = TianjiRobotAdapter(driver, default_motion=MotionOptions())
        with ThreadPoolExecutor(max_workers=2) as pool:
            motion = pool.submit(
                driver.move_to_pose, "A", [0.0] * 6, linear=True, velocity_percent=10, blocking=True,
            )
            try:
                self.assertTrue(entered.wait(2))
                with patch.object(runtime, "read_state", wraps=runtime.read_state) as read:
                    poll = pool.submit(adapter.try_read_arm_state, ArmId.LEFT)
                    self.assertIsNone(poll.result(timeout=1))
                    read.assert_not_called()
                    right = adapter.try_read_arm_state(ArmId.RIGHT)
                    self.assertEqual(right, adapter.read_arm_state(ArmId.RIGHT))
                    self.assertFalse(motion.done())
            finally:
                release.set()
            motion.result(timeout=2)
        self.assertEqual(adapter.try_read_arm_state(ArmId.LEFT), adapter.read_arm_state(ArmId.LEFT))

    def test_stops_bypass_blocking_motion_lock(self) -> None:
        entered = Event()
        release = Event()

        class BlockingRuntime(_FakeSdkRuntime):
            def move_linear(
                self, arm: str, pose: Sequence[float], *, velocity_percent: int, blocking: bool,
                stop_requested: Callable[[], bool] | None = None,
            ) -> None:
                entered.set()
                release.wait(3)

        driver, runtime = _driver(BlockingRuntime())
        adapter = TianjiRobotAdapter(driver, default_motion=MotionOptions())
        worker = Thread(
            target=lambda: driver.move_to_pose(
                "A",
                [0.0] * 6,
                linear=True,
                velocity_percent=10,
                blocking=True,
            )
        )
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            adapter.stop(StopMode.QUICK)
            adapter.stop(StopMode.EMERGENCY)
            self.assertEqual(["A", "B", "AB"], runtime.stops)
            self.assertTrue(worker.is_alive())
        finally:
            release.set()
            worker.join(4)
            driver.close()

    def test_joint_increment_uses_feedback_and_pose_increment_uses_sdk_frame(self) -> None:
        driver, runtime = _driver()
        self.addCleanup(driver.close)
        adapter = TianjiRobotAdapter(driver, default_motion=MotionOptions(blocking=False))
        adapter.move_joint_increment(ArmId.RIGHT, JointVector((3.0,) * 7))
        self.assertEqual(("B", (5.0,) * 7, 10, False), runtime.joint_moves[0])
        delta = CartesianPose(0.01, 0, 0, 0, 0, 0.1)
        adapter.move_pose_increment(ArmId.LEFT, delta)
        self.assertEqual(("A", tuple(delta.to_list()), 10, False), runtime.pose_increments[0])

    def test_quick_stop_attempts_right_arm_even_if_left_fails(self) -> None:
        class FailingStopRuntime(_FakeSdkRuntime):
            def quick_stop(self, arm: str) -> None:
                super().quick_stop(arm)
                if arm == "A":
                    raise _NativeSdkFailure()

        driver, runtime = _driver(FailingStopRuntime())
        self.addCleanup(driver.close)
        adapter = TianjiRobotAdapter(driver, default_motion=MotionOptions())
        with self.assertRaises(ExceptionGroup):
            adapter.stop(StopMode.QUICK)
        self.assertEqual(["A", "B"], runtime.stops)

    def test_recording_and_fmv_playback_preserve_sdk_semantics(self) -> None:
        driver, runtime = _driver()
        self.addCleanup(driver.close)
        adapter = TianjiRobotAdapter(driver, default_motion=MotionOptions())
        with TemporaryDirectory() as directory:
            adapter.start_drag_teaching(ArmId.LEFT)
            adapter.start_recording()
            with self.assertRaises(RuntimeError):
                adapter.start_recording()
            adapter.stop_drag_teaching(ArmId.LEFT)
            adapter.save_recording(directory)
            self.assertEqual([("A", True), ("A", False)], runtime.drag)
            self.assertEqual([str(Path(directory).resolve())], runtime.recordings)
            with self.assertRaises(RuntimeError):
                adapter.save_recording(directory)
            path = Path(directory) / "left.fmv"
            path.write_text("PoinType=9@1\n", encoding="utf-8")
            adapter.run_trajectory(ArmId.LEFT, path, blocking=False)
            self.assertEqual([("A", str(path.resolve()), False)], runtime.trajectories)
            with self.assertRaises(RobotOperationError):
                adapter.run_trajectory(ArmId.RIGHT, Path(directory) / "missing.txt")

    def test_adapter_preserves_sdk_error_code_and_detail(self) -> None:
        driver, _ = _driver(_FailingMoveRuntime())
        self.addCleanup(driver.close)
        adapter = TianjiRobotAdapter(driver, default_motion=MotionOptions())

        with self.assertRaises(RobotOperationError) as raised:
            adapter.move_to_pose(
                ArmId.LEFT,
                CartesianPose(0.1, 0.2, 0.3, 0.0, 0.0, 0.0),
                MotionMode.LINEAR,
            )

        self.assertEqual(37, raised.exception.code)
        self.assertEqual("controller rejected target", raised.exception.detail)


if __name__ == "__main__":
    unittest.main()
