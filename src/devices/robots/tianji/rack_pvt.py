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
        self._by_motion = False

    @property
    def started(self) -> bool:
        return self._running or self._by_motion

    def finished(self, elapsed: float) -> bool:
        # The caller also checks fresh, stationary frames and FK at the target.
        return elapsed >= self._min_elapsed and (self._idle_after_run or self._by_motion)

    @staticmethod
    def _status(sample: ArmSample) -> tuple[int | None, int | None, int, int]:
        return sample.pvt_state, sample.pvt_slot, sample.trajectory_state, sample.low_speed_flag

    def diagnostics(self) -> str:
        first = f"首次进展点 {self._first_index / 2 + 1:g}" if self._first_index else "无有效进展"
        return (
            f"允许按运动判断={self._can_infer}，运动帧 {self._moving_frames}，"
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
                self._can_infer = self._by_motion = False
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
            elif silent and self._can_infer and not self._by_motion:
                self._check_progress(sample, elapsed)
            return
        if self._idle_after_run or (sample.pvt_state == _RUNNING and sample.pvt_slot != self.slot):
            raise RuntimeError(f"PVT 槽位或运行状态异常，预期槽位 {self.slot}，{sample.status}")
        if sample.pvt_state == _RUNNING:
            self._running = True
        elif self._running and sample.pvt_state == _LOADING:
            raise RuntimeError(f"PVT 运行中重新加载，{sample.status}")

    def _check_progress(self, sample: ArmSample, elapsed: float) -> None:
        """Require two distinct, advancing commands and corresponding measured movement."""
        if sample.low_speed_flag != 0:
            return
        self._moving_frames += 1
        if len(sample.joint_cmd) != 7:
            return
        cmd = np.asarray(sample.joint_cmd, dtype=float)
        joints = np.asarray(sample.joints)
        if not np.isfinite(cmd).all() or np.max(np.abs(cmd - joints)) > JOINT_TOL:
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
        if self._first_index == 0:
            if np.max(np.abs(cmd - self._end)) <= self._advance:
                return  # A single jump to the endpoint is not evidence of playback.
            self._first_index = index
            self._origin = joints
        else:
            self._by_motion = True
            logger.info(
                "PVT 运行状态和槽号为 0，依据七轴指令和实测位移确认启动，"
                "请求槽位 %d，匹配轨迹点 %g、%g/%d，%s",
                self.slot, self._first_index / 2 + 1, index / 2 + 1, self._count, sample.status,
            )
        remaining = self._count / FMV_HZ - index / _FEEDBACK_HZ
        self._min_elapsed = max(self._min_elapsed, elapsed + remaining)


class PvtPlayback:
    """Validate mode changes and the selected arm's PVT slot on fresh feedback."""

    def __init__(self, session: Any, arm: str, check_stop: Callable[[], None]) -> None:
        self.session = session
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
        with self.session._lock:
            sample = self._sample(ARM_STATE_POSITION)
        if not sample.stopped:
            raise RuntimeError(f"PVT 槽位未停稳，{sample.status}")

    def _switch_locked(self, mode: int) -> None:
        self.check_stop()
        self.switch_requested = True
        if not (
            self.backend.clear_set()
            and self.backend.set_state(self.arm, mode)
            and self.backend.send_cmd_wait_response(_ACK_TIMEOUT_MS)
        ):
            raise RuntimeError(f"PVT 控制器未确认切换至模式 {mode}")

    @contextmanager
    def _ready_locked(
        self, previous: int, modes: tuple[int, ...], minimum: float,
        check_pose: Callable[[ArmSample], None],
    ) -> Iterator[ArmSample]:
        """Keep the final fresh frame and its command under the same SDK lock."""
        started = updated = time.monotonic()
        settled = 0
        while time.monotonic() - started < SETTLE_TIMEOUT:
            self.check_stop()
            time.sleep(POLL_INTERVAL)
            with _try_feedback_lock(self.session) as acquired:
                now = time.monotonic()
                if now - updated >= FEEDBACK_TIMEOUT:
                    raise ArmFeedbackTimeout(f"PVT 切换时反馈未刷新，最后帧号 {previous}")
                if not acquired:
                    continue
                sample = self._sample(*modes)
                if sample.frame == previous:
                    continue
                updated, previous = now, sample.frame
                if sample.pvt_state != _IDLE:
                    raise RuntimeError(f"PVT 切换时槽位非空闲，{sample.status}")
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
        raise RuntimeError(f"PVT 等待模式 {modes[-1]} 停稳超时，最后帧号 {previous}")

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
        with self._upload_window():
            with self._ready_locked(previous, (ARM_STATE_POSITION,), 0, check_pose) as before:
                self._switch_locked(ARM_STATE_PVT)
            modes = (ARM_STATE_POSITION, _TO_PVT, ARM_STATE_PVT)
            with self._ready_locked(before.frame, modes, 0.1, check_pose) as ready:
                # An upload (even a failed one) invalidates the SDK's cached
                # hand-taught file in this slot. Keep the peer's cache intact.
                self.session._uploaded_trajectory_fingerprints.pop(self.arm, None)
                logger.info("PVT 开始上传，臂 %s，槽位 %d，文件 %s", self.arm, self.slot, path)
                self.check_stop()
                sent = time.monotonic()
                # SDK 0.2 has no upload timeout. Never launch after an overrun.
                if not self.backend.send_pvt_file(self.arm, str(path), self.slot):
                    raise RuntimeError(f"PVT 上传失败，臂 {self.arm}，槽位 {self.slot}")
                if time.monotonic() - sent >= FEEDBACK_TIMEOUT:
                    raise ArmFeedbackTimeout(f"PVT 上传超过反馈时限，未启动槽位 {self.slot}")
            with self._ready_locked(ready.frame, (ARM_STATE_PVT,), 0.3, check_pose) as start:
                if not (
                    self.backend.clear_set()
                    and self.backend.set_pvt_id(self.arm, self.slot)
                    and self.backend.send_cmd_wait_response(_ACK_TIMEOUT_MS)
                ):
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
