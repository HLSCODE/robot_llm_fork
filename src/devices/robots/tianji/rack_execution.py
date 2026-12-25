"""Tianji SDK 0.2 boundary for dispatching verified KeepJA point sets."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import logging
import time
from typing import Any

from ....domain.pose import matrix_to_pose
from ....domain.tube_rack import FourCornerRackGeometry, RackJointCalibration, RackPlan, RackSegment
from ...runtime.arm_models import ArmFeedbackTimeout
from .feedback import ArmSample, read_samples_locked
from .rack_motion import JOINT_TOL, MAX_ANGLE_DEG, MAX_SIDE_MM, Line, RackPlanner, same_pose

logger = logging.getLogger(__name__)
FEEDBACK_TIMEOUT = 1.0
POLL_INTERVAL = 0.01
START_SETTLE_TIMEOUT = 2.0
START_SETTLED_FRAMES = 3
PLAYBACK_HZ = 50


class RackExecutor:
    """Use the existing client's session, native mutex and button cancellation guard.

    The 0.2 public movel method always replans with MOVLA. Keep private SDK
    access here so a missing interface fails before any point set is sent.
    """

    def __init__(self, client: Any, arm: Any, planner: RackPlanner) -> None:
        self.client = client
        self.session = client._session
        self.arm = arm
        self.index = {"A": 0, "B": 1}[arm.value]
        self.planner = planner

    def _read_locked(self) -> ArmSample:
        return read_samples_locked(self.session, self.index)[0]

    def _read(self) -> ArmSample:
        with self.session._lock:
            return self._read_locked()

    def _feedback_timeout(self, phase: str, frame: int) -> ArmFeedbackTimeout:
        label = ("左臂", "右臂")[self.index]
        return ArmFeedbackTimeout(
            f"天机{label}{phase}反馈未刷新，{FEEDBACK_TIMEOUT:g} 秒内未收到新帧，最后帧号 {frame}"
        )

    @contextmanager
    def _next_locked(self, previous: int, phase: str) -> Iterator[ArmSample]:
        # OnGetBuf can keep returning the last valid snapshot after a link loss.
        # Release the SDK mutex between polls, then keep it through the caller's
        # final start check and dispatch so another command cannot intervene.
        deadline = time.monotonic() + FEEDBACK_TIMEOUT
        while True:
            time.sleep(POLL_INTERVAL)
            with self.session._lock:
                now = self._read_locked()
                if time.monotonic() >= deadline:
                    raise self._feedback_timeout(phase, previous)
                if now.frame != previous:
                    yield now
                    return

    def check_feedback(self) -> None:
        """Read-only check before reserving a hole on an already-open session."""
        with self._next_locked(self._read().frame, "预留前"):
            return

    def _stationary(self, phase: str = "起点") -> ArmSample:
        first = self._read()
        with self._next_locked(first.frame, phase) as now:
            if not first.stopped or not now.stopped:
                raise ValueError(f"试管架{phase}未停稳")
            return now

    def _wait_for_start(
        self, index: int, stop_requested: Callable[[], bool] | None,
    ) -> ArmSample:
        """Allow a preceding move to settle only before fixing the plan's start."""
        last_update = time.monotonic()
        deadline = last_update + START_SETTLE_TIMEOUT
        previous: int | None = None
        settled = 0
        while True:
            sample = self._read()
            if stop_requested is not None and stop_requested():
                raise RuntimeError("停止或取消后试管架预检已中止")
            now = time.monotonic()
            if previous is not None and now - last_update >= FEEDBACK_TIMEOUT:
                raise self._feedback_timeout("起点", previous)
            if now >= deadline:
                label = ("左臂", "右臂")[self.index]
                message = (
                    f"试管架起点未停稳（天机{label}，第 {index + 1} 孔，"
                    f"等待 {START_SETTLE_TIMEOUT:g} 秒超时，"
                    f"截止前连续停稳 {settled}/{START_SETTLED_FRAMES} 帧，"
                    f"最后帧号 {sample.frame}，m_TrajState={sample.trajectory_state}，"
                    f"low_speed_flag={sample.low_speed_flag}）"
                )
                logger.warning("%s", message)
                raise ValueError(message)
            if sample.frame != previous:
                last_update = now
                previous = sample.frame
                settled = settled + 1 if sample.stopped else 0
                if settled >= START_SETTLED_FRAMES:
                    return sample
            time.sleep(min(POLL_INTERVAL, deadline - now))

    def read_corner(self) -> tuple[list[float], tuple[float, ...]]:
        """Return the world end pose and measured degrees from the same fresh frame."""
        try:
            joints = self._stationary("四角示教").joints
        except (RuntimeError, ValueError, TimeoutError) as exc:
            logger.warning("试管架四角示教读取失败，%s", exc)
            raise
        world = self.planner.fk(joints)
        world[:3, 3] /= 1000
        return matrix_to_pose(world.tolist()), joints

    def prepare(
        self,
        geometry: FourCornerRackGeometry,
        calibration: RackJointCalibration,
        index: int,
        speed: int,
        *,
        stop_requested: Callable[[], bool] | None = None,
    ) -> RackPlan:
        start = self._wait_for_start(index, stop_requested)
        plan = self.planner.plan(geometry, calibration, index, start.joints, speed)
        for step in (*plan.approach, plan.lower, plan.lift):
            logger.info(
                "KeepJA 预检 %s 第 %d 孔 %s %d 点，速度 %d%%，控制器加速度 %d%%，规划加速度 %d mm/s²，"
                "最大侧偏 %.4f mm，姿态偏差 %.4f°，目标关节角 %s",
                geometry.arm,
                index + 1,
                step.name,
                len(step.points_deg),
                step.velocity_percent,
                calibration.controller_acceleration_percent,
                step.acceleration,
                step.peak_mm,
                step.peak_deg,
                step.end_deg,
            )
        return plan

    @staticmethod
    def _check_start(sample: ArmSample, step: RackSegment) -> None:
        if not sample.stopped or any(
            max(abs(a - b), abs(a - c)) > JOINT_TOL
            for a, b, c in zip(sample.joints, step.start_deg, step.points_deg[0], strict=True)
        ):
            raise ValueError(f"{step.name} 起点未停稳或七轴反馈偏离预检起点")

    def execute(
        self, step: RackSegment, cancelled: Callable[[], bool], controller_acceleration_percent: int
    ) -> None:
        if cancelled():
            raise RuntimeError("试管架轨迹已取消")
        self._check_start(self._stationary(), step)
        line = Line(self.planner.fk(step.start_deg), self.planner.fk(step.end_deg))
        with self.client._button_monitor_thread.motion_guard(self.arm) as button_cancel:

            def check_stop() -> None:
                if cancelled() or button_cancel.is_set():
                    raise RuntimeError(f"{step.name} 已取消或被末端按钮中断")

            check_stop()
            kine = self.session.kinematics
            backend = self.session.robot_backend
            arm = self.arm.value
            ptr = kine.create_point_set_from_data([list(q) for q in step.points_deg])
            if not ptr:
                raise RuntimeError("无法创建已预检的 KeepJA 点集")
            submitting = False
            try:
                with self.session._lock:
                    check_stop()
                    self._check_start(self._read_locked(), step)
                    if not (
                        backend.clear_set()
                        and backend.set_vel_acc(
                            arm, step.velocity_percent, controller_acceleration_percent
                        )
                        and backend.send_cmd_wait_response(50)
                    ):
                        raise RuntimeError("天机控制器未确认速度设置，未下发轨迹")
                    baseline = self._read_locked()
                    self._check_start(baseline, step)
                with self._next_locked(baseline.frame, f"{step.name}下发前") as start:
                    self._check_start(start, step)
                    check_stop()
                    # OnSetPlnCart consumes this exact point set synchronously.
                    submitting = True
                    if not backend.set_pln_cart(arm, ptr):
                        raise RuntimeError(f"{step.name} 控制器拒绝 KeepJA 轨迹")
                self._wait(step, line, start.frame, check_stop)
            except Exception:
                if submitting:
                    try:
                        self.session.stop_planned_motion(arm)
                    finally:
                        self.client.quick_stop(self.arm)
                raise
            finally:
                kine.destroy_point_set(ptr)

    def _wait(
        self,
        step: RackSegment,
        line: Line,
        previous: int,
        check_stop: Callable[[], None],
    ) -> None:
        last_update = time.monotonic()
        deadline = last_update + (len(step.points_deg) - 1) / PLAYBACK_HZ + 5
        settled = 0
        while time.monotonic() < deadline:
            check_stop()
            sample = self._read()
            now = time.monotonic()
            if now - last_update > FEEDBACK_TIMEOUT:
                raise self._feedback_timeout(step.name, previous)
            if sample.frame != previous:
                last_update = now
                previous = sample.frame
                measured = self.planner.fk(sample.joints)
                side, angle = line.deviations(measured[None, ...])
                if side > MAX_SIDE_MM or angle > MAX_ANGLE_DEG:
                    raise RuntimeError(
                        f"{step.name} 实测轨迹超限，侧偏 {side:.4f} mm，姿态偏差 {angle:.4f}°"
                    )
                reached = (
                    sample.stopped
                    and same_pose(measured, line.end)
                    and max(abs(a - b) for a, b in zip(sample.joints, step.end_deg, strict=True))
                    <= JOINT_TOL
                )
                settled = settled + 1 if reached else 0
                if settled >= 2:
                    check_stop()
                    logger.info("KeepJA %s 已停稳，实测关节角 %s", step.name, sample.joints)
                    return
            time.sleep(POLL_INTERVAL)
        raise RuntimeError(f"{step.name} 超时，未确认七轴到位并停稳")
