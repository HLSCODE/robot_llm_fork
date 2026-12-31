"""Observe blocking Tianji calls without issuing commands or polling the controller."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextvars import copy_context
import logging
from pathlib import Path
import sys
from threading import Event, Lock, Thread, get_ident
from time import monotonic
from types import TracebackType
from typing import Any

from .diagnostic_pose import describe_pose
from .feedback import FEEDBACK_TIMEOUT, SETTLE_TIMEOUT, _try_feedback_lock

logger = logging.getLogger(__name__)

# Logging thresholds only. No timer here releases a motion lock, stops or resends a command.
_REPORT_INTERVAL = 0.5
_SAMPLE_INTERVAL = 0.05
_LONG_CALL = 30.0
_ACTIVE: dict[tuple[int, str], MotionDiagnostics] = {}
_ACTIVE_LOCK = Lock()


def _stack(ident: int) -> str:
    """Only the motion thread, with no locals, arguments or source text."""
    try:
        frame = sys._current_frames().get(ident)
        parts: list[str] = []
        while frame is not None and len(parts) < 12:
            code = frame.f_code
            parts.append(f"{Path(code.co_filename).name}:{frame.f_lineno} {code.co_name}")
            frame = frame.f_back
        return " <- ".join(parts) or "线程已退出"
    except Exception:
        return "不可用"


class MotionDiagnostics:
    """Register one in-flight call per session/arm. Only MoveL and PVT need a watcher."""

    def __init__(self, session: Any, arm: str, command: str) -> None:
        self.session = session
        self.arm = arm
        self.index = 0 if arm == "A" else 1
        self.label = ("左臂", "右臂")[self.index] + " " + command
        self._key = (id(session), arm)
        self._ident = get_ident()
        self._done = Event()
        self._phase = ("", monotonic())
        self.dispatch = ""

    def __enter__(self) -> MotionDiagnostics:
        with _ACTIVE_LOCK:
            _ACTIVE[self._key] = self
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._done.set()
        with _ACTIVE_LOCK:
            if _ACTIVE.get(self._key) is self:
                del _ACTIVE[self._key]

    def peer(self) -> str:
        other = "B" if self.arm == "A" else "A"
        with _ACTIVE_LOCK:
            active = _ACTIVE.get((id(self.session), other))
        if active is None:
            return "对侧" + ("右臂" if other == "B" else "左臂") + " 无在途调用"
        return f"对侧{active.label} {active._phase[0]}".rstrip()

    def stage(self, name: str) -> None:
        self._phase = (name, monotonic())

    def _start(self, observe: Callable[[], None]) -> None:
        try:
            Thread(
                target=copy_context().run, args=(observe,), daemon=True,
                name=f"TianjiWatch-{self.arm}",
            ).start()
        except Exception as exc:
            logger.warning("天机%s 诊断线程不可用，%s", self.label, type(exc).__name__)

    def watch_pvt(self) -> None:
        self._start(self._observe_pvt)

    def _observe_pvt(self) -> None:
        warned = None
        while not self._done.wait(_SAMPLE_INTERVAL):
            phase = self._phase
            name, since = phase
            if phase == warned or monotonic() - since < FEEDBACK_TIMEOUT:
                continue
            stack = _stack(self._ident)
            if self._done.is_set() or self._phase is not phase:
                continue
            warned = phase
            logger.warning(
                "天机%s 诊断，%s 已等待 %.3f 秒，%s%s，调用栈 %s",
                self.label, name, monotonic() - since, self.peer(), self.dispatch, stack,
            )

    def watch_movel(self, base: Sequence[Sequence[float]], target: Any, tolerance: float) -> None:
        self.stage("等待 SDK 返回")
        self._start(lambda: self._observe_movel(base, target, tolerance))

    def _trajectory(self, frame: int) -> str:
        # The SDK subscription omits m_TrajState. Only use the native buffer
        # when it still describes the same frame. Never refresh or wait for it.
        try:
            with _try_feedback_lock(self.session) as acquired:
                if not acquired:
                    return "未知（SDK 锁忙）"
                out = self.session._dcss.m_Out[self.index]
                if out.m_OutFrameSerial == frame:
                    return str(out.m_TrajState)
                return "未知（帧号不同）"
        except Exception:
            return "未知"

    def _observe_movel(self, base: Sequence[Sequence[float]], target: Any, tolerance: float) -> None:
        started = updated = monotonic()
        next_log = started + _REPORT_INTERVAL
        last_frame = None
        last_joints = None
        last_motion = started
        seen_motion = False
        gap = 0.0
        warned: set[str] = set()
        while not self._done.wait(_SAMPLE_INTERVAL):
            now = monotonic()
            at_goal = False
            try:
                # SDK 0.2 returns a copy under its separate subscription cache lock.
                raw = self.session.get_sub_data_raw()
                state, out = raw["states"][self.index], raw["outputs"][self.index]
                frame = out["frame_serial"]
                joints = tuple(out["fb_joint_pos"])
                low = out["low_speed_flag"][0]
                if frame != last_frame:
                    gap = max(gap, now - updated)
                    last_frame, updated = frame, now
                    if last_joints is None:
                        last_joints = joints
                    elif max(abs(x - y) for x, y in zip(joints, last_joints, strict=True)) > 0.01:
                        seen_motion = True
                        last_motion, last_joints = now, joints
                if now < next_log:
                    continue
                trajectory = self._trajectory(frame)
                try:
                    pose, at_goal = describe_pose(base, joints, target, tolerance)
                    pose += f"，估算满足 SDK 容差={at_goal}"
                except Exception as exc:
                    pose = f"位姿估算不可用（{type(exc).__name__}）"
                detail = (
                    f"订阅帧号 {frame}，cur_state={state.get('cur_state')}，"
                    f"err_code={state.get('err_code')}，m_TrajState={trajectory}，"
                    f"low_speed_flag={low}，实测关节角 {joints}，fb_joint_vel={out.get('fb_joint_vel')}，"
                    f"fb_joint_cmd={out.get('fb_joint_cmd')}，{pose}"
                )
            except Exception as exc:
                if now < next_log:
                    continue
                detail = f"订阅缓存不可用（{type(exc).__name__}）"
            if self._done.is_set():
                return
            name, since = self._phase
            reason = ""
            if now - updated >= FEEDBACK_TIMEOUT:
                reason = "订阅帧未刷新" if last_frame is not None else "未获得订阅反馈"
            elif now - last_motion >= SETTLE_TIMEOUT:
                if at_goal and name == "等待 SDK 返回":
                    reason = "估算已到位但 SDK 未返回"
                else:
                    reason = "运动后关节无明显变化" if seen_motion else "尚未观察到明显关节位移"
            elif now - since >= _LONG_CALL:
                reason = "调用长时间未返回"
            suffix = ""
            if reason and reason not in warned:
                warned.add(reason)
                suffix = f"，{reason}，调用栈 {_stack(self._ident)}"
            logger.log(
                logging.WARNING if suffix else logging.INFO,
                "天机%s 诊断，%s，累计 %.3f 秒，%s，观测最大新帧间隔 %.3f 秒，"
                "距上次新帧 %.3f 秒，%s%s",
                self.label, name, now - started, self.peer(), gap, now - updated, detail, suffix,
            )
            gap = 0.0
            next_log = now + _REPORT_INTERVAL
