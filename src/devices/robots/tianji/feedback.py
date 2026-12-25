"""Read-only Tianji feedback shared by manual teaching and rack motion."""

from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Any


@dataclass(frozen=True)
class ArmSample:
    frame: int
    joints: tuple[float, ...]
    trajectory_state: int
    low_speed_flag: int

    @property
    def stopped(self) -> bool:
        return self.trajectory_state == 0 and self.low_speed_flag == 1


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
