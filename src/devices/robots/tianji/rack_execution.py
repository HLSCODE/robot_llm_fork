"""Tianji SDK 0.2 boundary for dispatching verified KeepJA point sets."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import logging
from pathlib import Path
import time
from typing import Any

import numpy as np

from ....domain.holes import coordinate_at
from ....domain.pose import matrix_to_pose
from ....domain.tube_rack import FourCornerRackGeometry, RackJointCalibration, RackPlan, RackSegment
from ...runtime.arm_models import ArmFeedbackTimeout, ArmStandstillTimeout
from .feedback import (
    FEEDBACK_TIMEOUT, POLL_INTERVAL, SETTLE_TIMEOUT, ArmSample, _try_feedback_lock,
    read_samples_locked, wait_for_standstill,
)
from .motion_diagnostics import MotionDiagnostics
from .rack_fmv import FMV_HZ, PLAYBACK_HZ, write_fmv
from .rack_motion import JOINT_TOL, MAX_ANGLE_DEG, MAX_SIDE_MM, Line, RackPlanner, _angles, same_pose
from .rack_pvt import PvtPlayback, PvtProgress
from .rack_speed import SpeedSetting, subscription_snapshot

logger = logging.getLogger(__name__)
PROGRESS_INTERVAL = 0.5


@dataclass(slots=True)
class _SegmentTrace:
    """One dispatch. Only retain feedback already checked by the motion loop."""

    label: str
    step: RackSegment
    line: Line
    start: ArmSample
    sent_at: float
    accepted_at: float | None = None
    sample: ArmSample | None = None
    measured: np.ndarray | None = None
    sampled_at: float = 0.0
    max_gap: float = 0.0
    settled: int = 0
    restoring_at: float | None = None

    def feedback(self) -> str:
        if self.sample is None or self.measured is None:
            return f"下发后未收到新帧，起始{self.start.status}"
        target = self.line.end
        distance = np.linalg.norm(self.measured[:3, 3] - target[:3, 3])
        angle = _angles(self.measured[:3, :3], target[:3, :3])
        errors = np.abs(np.subtract(self.sample.joints, self.step.end_deg))
        joint = int(errors.argmax())
        cmd = f"，fb_joint_cmd={self.sample.joint_cmd}" if self.sample.joint_cmd else ""
        vel = f"，fb_joint_vel={self.sample.joint_vel}" if self.sample.joint_vel else ""
        return (
            f"{self.sample.status}，连续到位 {self.settled}/2，距终点 {distance:.4f} mm，"
            f"终点姿态误差 {angle:.4f}°，最大关节误差 J{joint + 1}={errors[joint]:.4f}°，"
            f"实测关节角 {self.sample.joints}{cmd}{vel}"
        )

    def failure(self, error: Exception, failed_at: float, dispatch: str = "") -> None:
        # The nearest point is an estimate, not a controller playback index.
        # Do the full point-set scan only after issuing the stop commands.
        stop_time = time.monotonic() - failed_at
        if self.accepted_at is None:
            logger.warning(
                "%s 下发异常，%s，下发耗时 %.3f 秒，停止处理 %.3f 秒，%s%s",
                self.label, self.start.status, failed_at - self.sent_at, stop_time, error, dispatch,
            )
            return
        if self.restoring_at is not None:
            # Mode restoration polls its own fresh frames. The final motion
            # sample is not the most recent frame from the mode transition.
            logger.warning(
                "%s 恢复位置模式异常，%s，回放等待 %.3f 秒，恢复耗时 %.3f 秒，"
                "停止处理 %.3f 秒，回放阶段最大新帧间隔 %.3f 秒，切模前反馈 %s",
                self.label, error, self.restoring_at - self.accepted_at,
                failed_at - self.restoring_at, stop_time, self.max_gap, self.feedback(),
            )
            return
        nearest = ""
        last_update = self.accepted_at
        if self.sample is not None:
            last_update = self.sampled_at
            errors = np.abs(np.subtract(self.step.points_deg, self.sample.joints)).max(axis=1)
            index = int(errors.argmin())
            nearest = (
                f"，估计最近轨迹点 {index + 1}/{len(errors)}（最大关节差 {errors[index]:.4f}°）"
                f"，距异常 {failed_at - self.sampled_at:.3f} 秒"
            )
        logger.warning(
            "%s 执行异常，%s，等待耗时 %.3f 秒，停止处理 %.3f 秒，最大新帧间隔 %.3f 秒，"
            "最后有效反馈 %s%s，目标关节角 %s",
            self.label, error, failed_at - self.accepted_at, stop_time,
            max(self.max_gap, failed_at - last_update),
            self.feedback(), nearest, self.step.end_deg,
        )


class RackExecutor:
    """Use the existing client's session, native mutex and button cancellation guard.

    The 0.2 public movel method always replans with MOVLA. Keep private SDK
    access here so a missing interface fails before any point set is sent.
    """

    def __init__(
        self, client: Any, arm: Any, planner: RackPlanner, *, pvt_directory: Path | None = None,
    ) -> None:
        self.client = client
        self.session = client._session
        self.arm = arm
        self.index = {"A": 0, "B": 1}[arm.value]
        self.planner = planner
        self.pvt_directory = pvt_directory

    def _read_locked(self, *, include_speed: bool = False) -> ArmSample:
        return read_samples_locked(self.session, self.index, include_speed=include_speed)[0]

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

    @contextmanager
    def _dispatch_start_locked(
        self, speed: SpeedSetting, baseline: ArmSample, step: RackSegment, check_stop: Callable[[], None],
    ) -> Iterator[ArmSample]:
        if speed.rc != 0:
            speed.after = baseline
            with self._next_locked(baseline.frame, f"{step.name}下发前") as start:
                self._check_start(start, step)
                check_stop()
                yield start
            return

        # No second send. Poll outside the session lock and hold it from
        # the final matching feedback through the point-set dispatch.
        speed.observe_echo(baseline)
        while True:
            check_stop()
            time.sleep(min(POLL_INTERVAL, speed.remaining()))
            with _try_feedback_lock(self.session) as acquired:
                speed.remaining()
                if not acquired:
                    continue
                sample = self._read_locked(include_speed=True)
                self._check_start(sample, step)
                check_stop()
                if speed.observe_echo(sample):
                    yield sample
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
        try:
            return wait_for_standstill(
                self.session, self.index, f"第 {index + 1} 孔试管架起点",
                stop_requested=stop_requested,
            )
        except ArmStandstillTimeout as exc:
            # Rack preflight rejects an unsettled start before planning.
            logger.warning("%s", exc)
            raise ValueError(str(exc)) from exc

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
        picking: bool = False,
        stop_requested: Callable[[], bool] | None = None,
    ) -> RackPlan:
        if calibration.pvt_playback and self.pvt_directory is None:
            raise ValueError("试管架 PVT 回放缺少独立缓存目录，请核对手录轨迹目录设置")
        start = self._wait_for_start(index, stop_requested)
        plan = self.planner.plan(geometry, calibration, index, start.joints, speed, picking=picking)
        override = f"控制器加速度 {calibration.controller_acceleration_percent}%"
        if calibration.pvt_playback:
            override = "PVT 按文件时序回放"
        for step in (*plan.approach, plan.lower, plan.lift):
            acceleration_label = "规划加速度"
            if step.native_point_count is not None:
                acceleration_label = f"平滑前 {step.native_point_count} 点，原生规划加速度"
            logger.info(
                "KeepJA 预检 %s 第 %d 孔 %s %d 点，速度 %d%%，%s，%s %d mm/s²，"
                "最大侧偏 %.4f mm，姿态偏差 %.4f°，孔位 %s，目标关节角 %s",
                geometry.arm,
                index + 1,
                step.name,
                len(step.points_deg),
                step.velocity_percent,
                override,
                acceleration_label,
                step.acceleration,
                step.peak_mm,
                step.peak_deg,
                coordinate_at(index, geometry.columns),
                step.end_deg,
            )
        if not calibration.pvt_playback:
            return plan

        def convert(segment: RackSegment) -> RackSegment:
            result = self.planner.as_fmv(segment, stop_requested=stop_requested)
            logger.info(
                "PVT 预检 %s 第 %d 孔 %s %d 点，%d Hz，最大侧偏 %.4f mm，姿态偏差 %.4f°",
                geometry.arm, index + 1, result.name, len(result.points_deg), FMV_HZ,
                result.peak_mm, result.peak_deg,
            )
            return result

        return RackPlan(
            tuple(convert(s) for s in plan.approach), convert(plan.lower), convert(plan.lift),
        )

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
        start = self._stationary()
        self._check_start(start, step)
        line = Line(self.planner.fk(step.start_deg), self.planner.fk(step.end_deg))
        with self.client._button_monitor_thread.motion_guard(self.arm) as button_cancel:

            def check_stop() -> None:
                if cancelled() or button_cancel.is_set():
                    raise RuntimeError(f"{step.name} 已取消或被末端按钮中断")

            check_stop()
            if step.fmv_hz is not None:
                if self.pvt_directory is None or step.fmv_hz != FMV_HZ:
                    raise ValueError("试管架 PVT 回放缺少缓存目录或采样频率不符")
                with MotionDiagnostics(self.session, self.arm.value, f"PVT {step.name}") as diag:
                    diag.stage("等待 SDK 锁检查槽位")
                    diag.watch_pvt()
                    self._execute_pvt(step, line, start, self.pvt_directory, check_stop, diag)
                return
            kine = self.session.kinematics
            backend = self.session.robot_backend
            arm = self.arm.value
            label = f"天机{('左臂', '右臂')[self.index]} KeepJA {step.name}"
            ptr = kine.create_point_set_from_data([list(q) for q in step.points_deg])
            if not ptr:
                raise RuntimeError("无法创建已预检的 KeepJA 点集")
            trace = None
            speed = None
            try:
                with self.session._lock:
                    check_stop()
                    before = self._read_locked(include_speed=True)
                    self._check_start(before, step)
                    speed = SpeedSetting(step.velocity_percent, controller_acceleration_percent, before)
                    speed.apply_locked(backend, arm)
                    baseline = self._read_locked(include_speed=True)
                    self._check_start(baseline, step)
                with self._dispatch_start_locked(speed, baseline, step, check_stop) as start:
                    # OnSetPlnCart consumes this exact point set synchronously.
                    trace = _SegmentTrace(label, step, line, start, time.monotonic())
                    if not backend.set_pln_cart(arm, ptr):
                        raise RuntimeError(f"{step.name} 控制器拒绝 KeepJA 轨迹")
                self._wait(trace, check_stop, speed=speed)
            except Exception as exc:
                if trace is not None:
                    failed_at = time.monotonic()
                    try:
                        try:
                            self.session.stop_planned_motion(arm)
                        finally:
                            self.client.quick_stop(self.arm)
                    finally:
                        dispatch = f"，{speed.summary()}" if speed and trace.accepted_at is None else ""
                        trace.failure(exc, failed_at, dispatch)
                elif speed is not None:
                    logger.warning(
                        "%s %s，%s，%s: %s", label, speed.summary(),
                        subscription_snapshot(self.session, self.index), type(exc).__name__, exc,
                    )
                raise
            finally:
                kine.destroy_point_set(ptr)

    @staticmethod
    def _at_end(
        sample: ArmSample, measured: np.ndarray, step: RackSegment, line: Line,
    ) -> bool:
        return (
            sample.stopped
            and same_pose(measured, line.end)
            and max(abs(a - b) for a, b in zip(sample.joints, step.end_deg, strict=True))
            <= JOINT_TOL
        )

    def _execute_pvt(
        self, step: RackSegment, line: Line, start: ArmSample, directory: Path, check_stop: Callable[[], None],
        diag: MotionDiagnostics,
    ) -> None:
        pvt = PvtPlayback(self.session, self.arm.value, check_stop, diag)
        pvt.check_idle()
        check_stop()
        diag.stage("写入 FMV 缓存")
        path = write_fmv(directory, self.arm.value, np.asarray(step.points_deg))
        check_stop()
        label = f"天机{('左臂', '右臂')[self.index]} KeepJA PVT 槽位 {pvt.slot} {step.name}"
        trace = _SegmentTrace(label, step, line, start, time.monotonic())

        def check_end(sample: ArmSample) -> None:
            if sample.pvt_slot not in (0, pvt.slot):
                raise RuntimeError(f"{label} 恢复位置模式时槽位发生变化，{sample.status}")
            if not self._at_end(sample, self.planner.fk(sample.joints), step, line):
                raise RuntimeError(f"{label} 恢复位置模式时未停稳或偏离终点，{sample.status}")

        try:
            trace.start = pvt.start(path, start.frame, lambda s: self._check_start(s, step))
            diag.stage("回放")
            last = self._wait(trace, check_stop, pvt=pvt)
            trace.restoring_at = time.monotonic()
            pvt.restore(last.frame, check_end)
            check_stop()
            logger.info("%s 已恢复位置模式，缓存文件 %s", label, path)
        except Exception as exc:
            if pvt.switch_requested:
                failed_at = time.monotonic()
                diag.stage("异常后请求停止")
                try:
                    self.client.quick_stop(self.arm)
                finally:
                    trace.failure(exc, failed_at, diag.dispatch)
            raise

    def _wait(
        self,
        trace: _SegmentTrace,
        check_stop: Callable[[], None],
        *,
        pvt: PvtPlayback | None = None,
        speed: SpeedSetting | None = None,
    ) -> ArmSample:
        step, line, previous = trace.step, trace.line, trace.start.frame
        last_update = time.monotonic()
        trace.accepted_at = last_update
        progress = PvtProgress(pvt.slot, trace.start, step) if pvt else None
        expected = (len(step.points_deg) - 1) / (step.fmv_hz or PLAYBACK_HZ)
        deadline = last_update + expected + 5
        next_log = last_update + PROGRESS_INTERVAL
        logged_early_stop = False
        dispatch = pvt.diag.dispatch if pvt else ""
        if speed is not None:
            dispatch = f"，{speed.summary()}"
        logger.info(
            "%s 已下发，%d 点，起始%s，下发耗时 %.3f 秒，预计 %.3f 秒，等待上限 %.3f 秒，"
            "起点关节角 %s%s",
            trace.label, len(step.points_deg), trace.start.status, last_update - trace.sent_at,
            expected, expected + 5, trace.start.joints, dispatch,
        )
        settled = 0
        while time.monotonic() < deadline:
            check_stop()
            sample = pvt.read() if pvt else self._read()
            now = time.monotonic()
            if now - last_update > FEEDBACK_TIMEOUT:
                raise self._feedback_timeout(step.name, previous)
            if sample is not None and sample.frame != previous:
                trace.max_gap = max(trace.max_gap, now - last_update)
                last_update = now
                previous = sample.frame
                measured = self.planner.fk(sample.joints)
                was_moving = trace.sample is not None and not trace.sample.stopped
                trace.sample, trace.measured, trace.sampled_at = sample, measured, now
                side, angle = line.deviations(measured[None, ...])
                if side > MAX_SIDE_MM or angle > MAX_ANGLE_DEG:
                    raise RuntimeError(
                        f"{step.name} 实测轨迹超限，侧偏 {side:.4f} mm，姿态偏差 {angle:.4f}°"
                    )
                elapsed = now - trace.accepted_at
                if progress:
                    if pvt:
                        pvt.diag.stage("回放")
                    progress.observe(sample, elapsed)
                    if not progress.started and elapsed >= SETTLE_TIMEOUT:
                        raise RuntimeError(
                            f"{trace.label} 未确认启动，{progress.diagnostics()}，{sample.status}"
                        )
                reached = self._at_end(sample, measured, step, line)
                finished = progress is None or progress.finished(elapsed)
                settled = settled + 1 if reached and finished else 0
                trace.settled = settled
                if settled >= 2:
                    check_stop()
                    logger.info(
                        "%s 已停稳，等待耗时 %.3f 秒，%s，实测关节角 %s%s",
                        trace.label, now - trace.accepted_at, sample.status, sample.joints,
                        f"，{progress.timing()}" if progress else "",
                    )
                    return sample
                early_stop = (
                    was_moving and sample.stopped and not reached and not logged_early_stop
                    and (progress is None or (progress.started and progress.movement_seen))
                )
                if (early_stop or now >= next_log) and logger.isEnabledFor(logging.INFO):
                    logged_early_stop |= early_stop
                    next_log = now + PROGRESS_INTERVAL
                    logger.info(
                        "%s %s，已等待 %.3f 秒，%s",
                        trace.label, "转为停稳但未到位" if early_stop else "执行进度",
                        now - trace.accepted_at, trace.feedback(),
                    )
            time.sleep(POLL_INTERVAL)
        timing = f"，{progress.timing()}" if progress else ""
        raise RuntimeError(f"{step.name} 超时，未确认七轴到位并停稳{timing}")
