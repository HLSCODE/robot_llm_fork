"""Read-only Tianji feedback for teaching, linear motion and rack motion."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import math
import time
from typing import Any

from ...runtime.arm_models import ArmFeedbackTimeout, ArmStandstillTimeout

FEEDBACK_TIMEOUT = 1.0
POLL_INTERVAL = 0.01
SETTLE_TIMEOUT = 2.0
SETTLED_FRAMES = 3


@dataclass(frozen=True)
class ArmSample:
    frame: int
    joints: tuple[float, ...]
    trajectory_state: int
    low_speed_flag: int

    @property
    def stopped(self) -> bool:
        return self.trajectory_state == 0 and self.low_speed_flag == 1

    @property
    def status(self) -> str:
        return (
            f"帧号 {self.frame}，m_TrajState={self.trajectory_state}，"
            f"low_speed_flag={self.low_speed_flag}"
        )


@contextmanager
def _try_feedback_lock(session: Any) -> Iterator[bool]:
    """Keep SDK mutex contention inside the caller's polling deadline."""
    acquired = session._lock.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            session._lock.release()


def describe_feedback(client: Any, index: int) -> str:
    """Take one diagnostic snapshot without masking a failed SDK call."""
    try:
        session = client._session
        with _try_feedback_lock(session) as acquired:
            if not acquired:
                return "SDK 会话忙，未读取反馈"
            raw = session.read_state_buffer()
            state, out = raw["states"][index], raw["outputs"][index]
            return (
                f"帧号 {out['frame_serial']}，cur_state={state['cur_state']}，"
                f"err_code={state['err_code']}，tip_di={out['tip_di'][0]}，"
                f"m_TrajState={session._dcss.m_Out[index].m_TrajState}，"
                f"low_speed_flag={out['low_speed_flag'][0]}"
            )
    except Exception as exc:
        return f"反馈读取失败（{exc}）"


def read_samples_locked(session: Any, *indices: int) -> tuple[ArmSample, ...]:
    """Read the requested arms from one native buffer under the caller's SDK lock."""
    if not session.connected or not session.initialised:
        raise RuntimeError("天机控制器未连接或尚未初始化")
    raw = session.read_state_buffer()
    samples = []
    for index in indices:
        state, out = raw["states"][index], raw["outputs"][index]
        mode, error, button = state["cur_state"], state["err_code"], out["tip_di"][0]
        frame = out["frame_serial"]
        arm = ("左臂", "右臂")[index]
        if mode != 1 or error or button:
            # FxRtCSDef.h defines ARM_STATE_ERROR=100 and ARM_ERR_Emcy=13.
            if error == 13:
                reason = "控制器报告急停，请先在示教器上核对急停状态"
            elif error or mode == 100:
                reason = "控制器报警，请先在示教器上核对故障"
            elif button:
                reason = "末端按钮已按下，请松开按钮，待恢复位置模式并停稳后重试"
            else:
                reason = "未处于正常位置模式，请在示教器上核对使能状态和控制模式"
            raise RuntimeError(
                f"天机{arm}{reason}（cur_state={mode}，err_code={error}，"
                f"tip_di={button}，帧号 {frame}）"
            )
        joints = tuple(out["fb_joint_pos"])
        if len(joints) != 7 or not all(math.isfinite(q) for q in joints):
            raise RuntimeError(f"天机{arm}七轴反馈无效")
        # read_state_buffer refreshes _dcss but omits trajectory state from raw.
        trajectory_state = session._dcss.m_Out[index].m_TrajState
        samples.append(ArmSample(frame, joints, trajectory_state, out["low_speed_flag"][0]))
    return tuple(samples)


def wait_for_standstill(
    session: Any,
    index: int,
    phase: str,
    *,
    stop_requested: Callable[[], bool] | None = None,
) -> ArmSample:
    """Confirm consecutive stationary frames of one arm, releasing the lock between polls."""
    arm = ("左臂", "右臂")[index]
    last_update = time.monotonic()
    deadline = last_update + SETTLE_TIMEOUT
    # A replayed pair must not keep the link alive or satisfy three frames.
    # The short poll window bounds this set even when the serial wraps.
    seen_frames: set[int] = set()
    previous: ArmSample | None = None
    settled = 0
    while True:
        with _try_feedback_lock(session) as acquired:
            sample = read_samples_locked(session, index)[0] if acquired else None
        if stop_requested is not None and stop_requested():
            raise RuntimeError(f"天机{arm}{phase}停稳确认已停止或取消")
        now = time.monotonic()
        if now - last_update >= FEEDBACK_TIMEOUT:
            status = f"最后{previous.status}" if previous is not None else "未获得首帧"
            raise ArmFeedbackTimeout(
                f"天机{arm}{phase}反馈未刷新，{FEEDBACK_TIMEOUT:g} 秒内未收到新帧，{status}"
            )
        if now >= deadline:
            last = sample or previous
            status = f"最后{last.status}" if last is not None else "未获得首帧"
            raise ArmStandstillTimeout(
                f"天机{arm}{phase}未停稳（等待 {SETTLE_TIMEOUT:g} 秒超时，"
                f"截止前连续停稳 {settled}/{SETTLED_FRAMES} 帧，{status}）"
            )
        if sample is not None and sample.frame not in seen_frames:
            seen_frames.add(sample.frame)
            last_update = now
            previous = sample
            settled = settled + 1 if sample.stopped else 0
            if settled >= SETTLED_FRAMES:
                return sample
        time.sleep(min(POLL_INTERVAL, deadline - now))


def confirm_standstill(session: Any) -> bool:
    """Require two stopped frames on each arm before a normal teaching exit."""
    with session._lock:
        first = read_samples_locked(session, 0, 1)
    if not all(arm.stopped for arm in first):
        return False
    # Never wait for a moving arm to settle. Only allow a short frame refresh.
    deadline = time.monotonic() + 0.05
    while time.monotonic() < deadline:
        time.sleep(0.01)
        with session._lock:
            now = read_samples_locked(session, 0, 1)
        if not all(arm.stopped for arm in now) or time.monotonic() >= deadline:
            return False
        if all(a.frame != b.frame for a, b in zip(first, now, strict=True)):
            return True
    return False
