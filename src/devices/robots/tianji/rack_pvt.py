"""Checked PVT transport for one previously validated rack segment."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import logging
from pathlib import Path
from threading import Lock
import time
from typing import Any

import numpy as np

from ....domain.tube_rack import RackSegment
from ...runtime.arm_models import ArmFeedbackTimeout
from .feedback import (
    ARM_STATE_POSITION,
    ARM_STATE_PVT,
    FEEDBACK_TIMEOUT,
    POLL_INTERVAL,
    SETTLE_TIMEOUT,
    ArmSample,
    _try_feedback_lock,
    read_samples_locked,
)
from .motion_diagnostics import MotionDiagnostics
from .rack_fmv import FMV_HZ
from .rack_motion import JOINT_TOL

logger = logging.getLogger(__name__)

# FxRtCSDef.h StateCtr and RT_IN. The planner's m_TrajState alone cannot
# distinguish a loaded PVT file from a running one.
_TO_POSITION = 101
_TO_PVT = 102
_IDLE, _LOADING, _RUNNING = 0, 1, 2
_ACK_TIMEOUT_MS = 50
_CMD_RESOLUTION_DEG = 0.0001  # SDK structure2dict rounds joint angles to four decimals.
_FEEDBACK_HZ = 2 * FMV_HZ  # The 1 ms feedback may contain the midpoint of two 2 ms rows.
# Application bounds for accepting evidence while the low-speed bit stays set.
# These are not the controller's switching thresholds.
_MICRO_SPAN_DEG = 4 * JOINT_TOL
_MICRO_RATE_DEG_S = 1.0
# The native SDK uses a detached file transfer thread. Separate the two
# automatic uploads through its settling period, without blocking peer motion.
_UPLOAD_LOCK = Lock()


class PvtProgress:
    """Track one acknowledged launch. Some controllers leave both RT_IN fields at zero."""

    def __init__(self, slot: int, start: ArmSample, step: RackSegment) -> None:
        self.slot = slot
        self._running = False
        self._idle_after_run = False
        self._can_infer = (start.pvt_state, start.pvt_slot) == (_IDLE, 0)
        self._last_status = self._status(start)
        self._moving_frames = self._tracking_frames = self._matched_frames = 0
        self._count = len(step.points_deg)
        self._min_elapsed = self._count / FMV_HZ
        # Only the first two seconds can contribute to startup confirmation.
        prefix = int((SETTLE_TIMEOUT + _ACK_TIMEOUT_MS / 1000) * FMV_HZ) + 1
        rows = np.asarray(step.points_deg[:prefix])
        # Bound the entire preflighted file, including intermediate excursions.
        self._micro = (
            1 < self._count <= prefix
            and np.ptp(rows, axis=0).max() <= _MICRO_SPAN_DEG
            and np.max(np.abs(np.diff(rows, axis=0))) * FMV_HZ <= _MICRO_RATE_DEG_S
        )
        self._low_speed_frames = 0
        self._low_speed_match = False
        self._end_command_seen = False
        self._tracking_end = False
        # Same row or half-row for all seven joints. Do not independently
        # match each joint or widen the command tolerance to a full step.
        self._points = np.empty((2 * len(rows) - 1, 7))
        self._points[::2] = rows
        self._points[1::2] = (rows[:-1] + rows[1:]) / 2
        self._end = np.asarray(step.points_deg[-1])
        # Even a short segment needs two distinguishable advances. Leave room
        # between them and keep each well above the SDK's rounding resolution.
        span = float(np.max(np.abs(self._end - self._points[0])))
        self._advance = max(10 * _CMD_RESOLUTION_DEG, min(JOINT_TOL, span / 4))
        self._origin = np.asarray(start.joints)
        self._first_index = 0
        self._motion_matched = False
        self._first_movement_at: float | None = None

    @property
    def _by_motion(self) -> bool:
        return self._can_infer and self._motion_matched

    @property
    def started(self) -> bool:
        return self._running or self._by_motion

    @property
    def movement_seen(self) -> bool:
        return self._motion_matched or self._first_movement_at is not None

    @property
    def earliest_end(self) -> float | None:
        if self._motion_matched:
            return self._min_elapsed
        # A controller may confirm the slot without providing usable joint
        # commands. Count a full file from observed motion in that case.
        if self._first_movement_at is not None:
            return max(self._min_elapsed, self._first_movement_at + self._count / FMV_HZ)
        return None

    def finished(self, elapsed: float) -> bool:
        # The caller also checks fresh, stationary frames and FK at the target.
        if self._low_speed_match and not (self._end_command_seen and self._tracking_end):
            return False
        end = self.earliest_end
        return end is not None and elapsed >= end and (self._idle_after_run or self._by_motion)

    def timing(self) -> str:
        end = self.earliest_end
        if end is None:
            return "尚未确认实测位移"
        source = "FMV 匹配" if self._motion_matched else "首次实测位移保守计时"
        if self._low_speed_match:
            source = (
                f"低速微动 FMV 匹配，已见末点指令={self._end_command_seen}，"
                f"实测跟随末点={self._tracking_end}"
            )
        return (
            f"{source}，计入起播延迟 {end - self._count / FMV_HZ:.3f} 秒，"
            f"最早到位确认时间 {end:.3f} 秒"
        )

    @staticmethod
    def _status(sample: ArmSample) -> tuple[int | None, int | None, int, int]:
        return sample.pvt_state, sample.pvt_slot, sample.trajectory_state, sample.low_speed_flag

    def diagnostics(self) -> str:
        first = f"首次进展点 {self._first_index / 2 + 1:g}" if self._first_index else "无有效进展"
        return (
            f"允许按运动判断={self._can_infer}，运动帧 {self._moving_frames}，"
            f"低速微动候选帧 {self._low_speed_frames}，"
            f"指令与实测相符 {self._tracking_frames}，匹配 FMV {self._matched_frames}，{first}"
        )

    def observe(self, sample: ArmSample, elapsed: float) -> None:
        """Use explicit slot feedback whenever the controller provides it."""
        if sample.pvt_slot not in (0, self.slot):
            raise RuntimeError(f"PVT 槽位异常，预期槽位 {self.slot}，{sample.status}")
        if self._by_motion and sample.pvt_state == _LOADING:
            raise RuntimeError(f"PVT 运行中重新加载，{sample.status}")
        silent = (sample.pvt_state, sample.pvt_slot) == (_IDLE, 0)
        if not silent:
            # With RT_IN disabled, an initial load/slot echo can disappear
            # before motion. It never counts as progress. Only subsequent
            # 0/0 frames can supply both independent movement observations.
            initial_echo = (
                not self._running and not self._first_index
                and sample.pvt_state in (_IDLE, _LOADING)
                and dict(sample.pvt_inputs).get("rt_in_switch") == 0
            )
            if not initial_echo:
                self._can_infer = False
        status = self._status(sample)
        if status != self._last_status:
            logger.info(
                "PVT 反馈变化，请求槽位 %d，已等待 %.3f 秒，%s，%s",
                self.slot, elapsed, sample.status, self.diagnostics(),
            )
            self._last_status = status
        if sample.pvt_state == _IDLE:
            if self._running:
                self._idle_after_run = True
        elif self._idle_after_run or (sample.pvt_state == _RUNNING and sample.pvt_slot != self.slot):
            raise RuntimeError(f"PVT 槽位或运行状态异常，预期槽位 {self.slot}，{sample.status}")
        elif sample.pvt_state == _RUNNING:
            self._running = True
        elif self._running and sample.pvt_state == _LOADING:
            raise RuntimeError(f"PVT 运行中重新加载，{sample.status}")

        # A brief running -> idle pulse can precede physical motion. The slot
        # handshake and the playback clock therefore need independent evidence.
        if not self._motion_matched:
            if self._running or (silent and self._can_infer):
                self._check_progress(sample, elapsed)
        elif self._low_speed_match:
            # A partial micro move may already be within both arrival tolerances.
            # Remember the terminal command but recheck tracking on every fresh frame.
            if not self._end_command_seen and len(sample.joint_cmd) == 7:
                self._end_command_seen = bool(
                    np.max(np.abs(self._end - sample.joint_cmd)) <= _CMD_RESOLUTION_DEG
                )
            self._tracking_end = bool(np.max(np.abs(self._end - sample.joints)) <= self._advance)

    def _check_progress(self, sample: ArmSample, elapsed: float) -> None:
        """Require two distinct, advancing commands and corresponding measured movement."""
        joints = np.asarray(sample.joints)
        low_speed = sample.low_speed_flag == 1
        if sample.low_speed_flag == 0:
            self._moving_frames += 1
            if not self.movement_seen and np.max(np.abs(joints - self._origin)) > self._advance:
                self._first_movement_at = elapsed
        elif low_speed and self._micro:
            # A slot pulse plus a small measured shift cannot start the fallback
            # clock. Low-speed frames must pass the full command/feedback check.
            self._low_speed_frames += 1
        else:
            return
        if len(sample.joint_cmd) != 7 or elapsed > SETTLE_TIMEOUT:
            return
        cmd = np.asarray(sample.joint_cmd, dtype=float)
        tracking_tol = self._advance if low_speed else JOINT_TOL
        if not np.isfinite(cmd).all() or np.max(np.abs(cmd - joints)) > tracking_tol:
            return
        self._tracking_frames += 1

        # Search only the prefix that could have played, including the 50 ms
        # command acknowledgement window. Upload and playback can start late.
        limit = int((elapsed + _ACK_TIMEOUT_MS / 1000) * _FEEDBACK_HZ) + 1
        errors = np.max(np.abs(self._points[:limit] - cmd), axis=1)
        index = int(errors.argmin())
        if index <= self._first_index or errors[index] > _CMD_RESOLUTION_DEG:
            return
        self._matched_frames += 1
        delta = self._points[index] - self._points[self._first_index]
        axis = int(np.argmax(np.abs(delta)))
        measured = (joints[axis] - self._origin[axis]) * np.sign(delta[axis])
        if abs(delta[axis]) <= self._advance or measured <= self._advance:
            return
        distance = float(np.max(np.abs(cmd - self._end)))
        if self._first_index == 0 and distance <= self._advance:
            return  # A single jump to the endpoint is not evidence of playback.
        if (low_speed or self._low_speed_match) and distance <= _CMD_RESOLUTION_DEG:
            return  # Require two intermediate matches before the terminal command.
        self._low_speed_match |= low_speed
        if self._first_index == 0:
            self._first_index = index
            self._origin = joints
        else:
            self._motion_matched = True
            logger.info(
                "PVT %s，依据%s七轴指令和实测位移确认起播时间，"
                "请求槽位 %d，匹配轨迹点 %g、%g/%d，%s",
                "已收到槽位运行反馈" if self._running else "运行状态和槽号为 0",
                "低速微动" if self._low_speed_match else "",
                self.slot, self._first_index / 2 + 1, index / 2 + 1, self._count, sample.status,
            )
        remaining = self._count / FMV_HZ - index / _FEEDBACK_HZ
        self._min_elapsed = max(self._min_elapsed, elapsed + remaining)


class PvtPlayback:
    """Validate mode changes and the selected arm's PVT slot on fresh feedback."""

    def __init__(
        self, session: Any, arm: str, check_stop: Callable[[], None], diag: MotionDiagnostics,
    ) -> None:
        self.session = session
        self.diag = diag
        self._sdk_wait = 0.0
        self.backend = session.robot_backend
        self.arm = arm
        self.index = {"A": 0, "B": 1}[arm]
        self.slot = self.index + 1
        self.check_stop = check_stop
        self.switch_requested = False
        methods = ("clear_set", "set_state", "send_cmd_wait_response", "send_pvt_file", "set_pvt_id")
        if not isinstance(getattr(session, "_uploaded_trajectory_fingerprints", None), dict) or any(
            not callable(getattr(self.backend, name, None)) for name in methods
        ):
            raise RuntimeError("天机 SDK 缺少试管架 PVT 回放接口")

    def _sample(self, *modes: int) -> ArmSample:
        return read_samples_locked(self.session, self.index, pvt_modes=modes)[0]

    def check_idle(self) -> None:
        """Do not replace a previous file while its slot is still in use."""
        started = time.monotonic()
        with self.session._lock:
            self._sdk_wait = time.monotonic() - started
            sample = self._sample(ARM_STATE_POSITION)
        if not sample.stopped:
            raise RuntimeError(f"PVT 槽位未停稳，{sample.status}")

    def _switch_locked(self, mode: int) -> None:
        self.diag.stage(f"切换模式 {mode} 等待应答")
        self.check_stop()
        self.switch_requested = True
        sent = time.monotonic()
        if not (
            self.backend.clear_set()
            and self.backend.set_state(self.arm, mode)
            and self.backend.send_cmd_wait_response(_ACK_TIMEOUT_MS)
        ):
            raise RuntimeError(f"PVT 控制器未确认切换至模式 {mode}")
        logger.info(
            "PVT 切模命令已应答，臂 %s，目标模式 %d，耗时 %.3f 秒，等待实际反馈",
            self.arm, mode, time.monotonic() - sent,
        )

    @contextmanager
    def _ready_locked(
        self, previous: int, modes: tuple[int, ...], minimum: float,
        check_pose: Callable[[ArmSample], None],
    ) -> Iterator[ArmSample]:
        """Keep the final fresh frame and its command under the same SDK lock."""
        started = updated = time.monotonic()
        phase = f"等待模式 {modes[-1]} 停稳"
        self.diag.stage(phase)
        busy_since = None
        settled = fresh = 0
        last: ArmSample | None = None
        max_gap = 0.0
        while time.monotonic() - started < SETTLE_TIMEOUT:
            self.check_stop()
            time.sleep(POLL_INTERVAL)
            with _try_feedback_lock(self.session) as acquired:
                now = time.monotonic()
                if now - updated >= FEEDBACK_TIMEOUT:
                    status = last.status if last else f"帧号 {previous}"
                    wait = now - busy_since if busy_since is not None else 0.0
                    raise ArmFeedbackTimeout(
                        f"PVT 切换时反馈未刷新，臂 {self.arm}，目标模式 {modes[-1]}，最后{status}，"
                        f"累计 SDK 锁等待 {self._sdk_wait + wait:.3f} 秒"
                    )
                if not acquired:
                    if busy_since is None:
                        busy_since = now
                        self.diag.stage(f"{phase}，等待 SDK 锁")
                    continue
                if busy_since is not None:
                    self._sdk_wait += now - busy_since
                    self.diag.stage(phase)
                    busy_since = None
                sample = self._sample(*modes)
                if sample.frame == previous:
                    continue
                fresh += 1
                max_gap = max(max_gap, now - updated)
                changed = (
                    last is None or sample.mode != last.mode or sample.stopped != last.stopped
                )
                last = sample
                updated, previous = now, sample.frame
                if sample.pvt_state != _IDLE:
                    raise RuntimeError(f"PVT 切换时槽位非空闲，{sample.status}")
                if len(modes) > 1 and changed:
                    logger.info(
                        "PVT 切模反馈，臂 %s，目标模式 %d，已等待 %.3f 秒，%s",
                        self.arm, modes[-1], now - started, sample.status,
                    )
                if sample.mode != modes[-1] or (len(modes) > 1 and not sample.stopped):
                    settled = 0
                    continue
                # Outside a mode transition, even one moving frame invalidates
                # the previous standstill. Both pose checks require a stopped arm.
                check_pose(sample)
                settled += 1
                if now - started >= minimum and settled >= 2:
                    self.check_stop()
                    yield sample
                    return
        status = last.status if last else f"帧号 {previous}"
        raise RuntimeError(
            f"PVT 等待模式 {modes[-1]} 停稳超时，臂 {self.arm}，最后{status}，"
            f"新帧 {fresh}，连续停稳 {settled}/2，切模阶段最大新帧间隔 {max_gap:.3f} 秒"
        )

    @contextmanager
    def _upload_window(self) -> Iterator[None]:
        deadline = time.monotonic() + SETTLE_TIMEOUT
        while not _UPLOAD_LOCK.acquire(blocking=False):
            self.check_stop()
            if time.monotonic() >= deadline:
                raise RuntimeError("PVT 等待上传超时")
            time.sleep(POLL_INTERVAL)
        try:
            yield
        finally:
            _UPLOAD_LOCK.release()

    def start(
        self, path: Path, previous: int, check_pose: Callable[[ArmSample], None],
    ) -> ArmSample:
        # RobotClient.run_trajectory would first move to the file's first row
        # and then block without a deadline. Here the arm must already be there.
        self.diag.stage("等待上传互斥锁")
        queued = time.monotonic()
        with self._upload_window():
            queue_wait = time.monotonic() - queued
            with self._ready_locked(previous, (ARM_STATE_POSITION,), 0, check_pose) as before:
                self._switch_locked(ARM_STATE_PVT)
            modes = (ARM_STATE_POSITION, _TO_PVT, ARM_STATE_PVT)
            with self._ready_locked(before.frame, modes, 0.1, check_pose) as ready:
                # An upload (even a failed one) invalidates the SDK's cached
                # hand-taught file in this slot. Keep the peer's cache intact.
                self.session._uploaded_trajectory_fingerprints.pop(self.arm, None)
                logger.info(
                    "PVT 开始上传，臂 %s，槽位 %d，文件 %s，上传互斥等待 %.3f 秒，"
                    "累计 SDK 锁等待 %.3f 秒，%s",
                    self.arm, self.slot, path, queue_wait, self._sdk_wait, self.diag.peer(),
                )
                self.diag.stage(f"PVT 上传槽位 {self.slot} 等待 SDK 返回")
                self.check_stop()
                sent = time.monotonic()
                uploaded = self.backend.send_pvt_file(self.arm, str(path), self.slot)
                upload_time = time.monotonic() - sent
            # Keep diagnostic facts for the existing dispatch/failure log. Do not
            # let a slow log handler delay the launch, feedback deadline or stop.
            self.diag.dispatch = (
                f"，PVT 上传返回 {uploaded}，SDK 耗时 {upload_time:.3f} 秒"
            )
            # SDK 0.2 has no upload timeout. Never launch after an overrun.
            if not uploaded:
                raise RuntimeError(f"PVT 上传失败，臂 {self.arm}，槽位 {self.slot}")
            if upload_time >= FEEDBACK_TIMEOUT:
                raise ArmFeedbackTimeout(f"PVT 上传超过反馈时限，未启动槽位 {self.slot}")
            with self._ready_locked(ready.frame, (ARM_STATE_PVT,), 0.3, check_pose) as start:
                # Avoid synchronous log I/O between the final fresh frame and dispatch.
                self.diag.stage(f"PVT 启动命令槽位 {self.slot} 等待应答")
                launched = time.monotonic()
                acknowledged = (
                    self.backend.clear_set()
                    and self.backend.set_pvt_id(self.arm, self.slot)
                    and self.backend.send_cmd_wait_response(_ACK_TIMEOUT_MS)
                )
                elapsed = time.monotonic() - launched
            self.diag.dispatch += (
                f"，PVT 启动命令下发前帧号 {start.frame}，上传返回至发送 {launched - sent - upload_time:.3f} 秒，"
                f"应答结果 {acknowledged}，应答耗时 {elapsed:.3f} 秒，累计 SDK 锁等待 {self._sdk_wait:.3f} 秒"
            )
            if not acknowledged:
                raise RuntimeError(f"PVT 控制器未确认启动槽位 {self.slot}")
            return start

    def read(self) -> ArmSample | None:
        with _try_feedback_lock(self.session) as acquired:
            return self._sample(ARM_STATE_PVT) if acquired else None

    def restore(self, previous: int, check_pose: Callable[[ArmSample], None]) -> None:
        # Do not use change_to_norm_mode: it clears faults and forces 100%.
        with self._ready_locked(previous, (ARM_STATE_PVT,), 0, check_pose) as last:
            self._switch_locked(ARM_STATE_POSITION)
        with self._ready_locked(
            last.frame, (ARM_STATE_PVT, _TO_POSITION, ARM_STATE_POSITION), 0.0, check_pose,
        ):
            return
