"""Read-only Tianji feedback for teaching, linear motion and rack motion."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import logging
import math
import time
from typing import Any

from ...runtime.arm_models import ArmFeedbackTimeout, ArmStandstillTimeout

logger = logging.getLogger(__name__)

FEEDBACK_TIMEOUT = 1.0
POLL_INTERVAL = 0.01
SETTLE_TIMEOUT = 2.0
SETTLED_FRAMES = 3
ARM_STATE_IDLE = 0
ARM_STATE_POSITION = 1
ARM_STATE_PVT = 2


@dataclass(frozen=True)
class ArmSample:
    frame: int
    joints: tuple[float, ...]
    trajectory_state: int
    low_speed_flag: int
    mode: int
    # The PVT startup check can compare the command with a preflighted FMV.
    # Arrival always uses measured joints.
    joint_cmd: tuple[float, ...] = ()
    joint_vel: tuple[float, ...] = ()
    pvt_state: int | None = None
    pvt_slot: int | None = None
    pvt_inputs: tuple[tuple[str, int], ...] = ()
    speed_inputs: tuple[tuple[str, int], ...] = ()

    @property
    def stopped(self) -> bool:
        return self.trajectory_state == 0 and self.low_speed_flag == 1 and self.pvt_state in (None, 0)

    @property
    def status(self) -> str:
        pvt = "" if self.pvt_state is None else (
            f"，cur_state={self.mode}，pvt_run_state={self.pvt_state}，pvt_run_id={self.pvt_slot}"
            + "".join(f"，{key}={value}" for key, value in self.pvt_inputs)
        )
        return (
            f"帧号 {self.frame}，m_TrajState={self.trajectory_state}，"
            f"low_speed_flag={self.low_speed_flag}{pvt}"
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


def speed_inputs(raw: dict[str, Any], index: int) -> tuple[tuple[str, int], ...]:
    """Optional RT_IN echoes. They may be stale even when RT_OUT is current."""
    inputs = raw.get("inputs")
    if not isinstance(inputs, (tuple, list)) or len(inputs) <= index:
        return ()
    data = inputs[index]
    if not isinstance(data, dict):
        return ()
    return tuple(
        (key, data[key]) for key in (
            "joint_vel_ratio", "joint_acc_ratio", "rt_in_switch", "in_frame_serial", "frame_miss_cnt",
        ) if type(data.get(key)) is int
    )


def read_samples_locked(
    session: Any, *indices: int, allow_idle_index: int | None = None,
    pvt_modes: tuple[int, ...] | None = None, include_speed: bool = False,
) -> tuple[ArmSample, ...]:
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
        idle_peer = index == allow_idle_index and mode == ARM_STATE_IDLE
        valid_mode = mode in pvt_modes if pvt_modes else mode == ARM_STATE_POSITION
        if (not valid_mode and not idle_peer) or error or button:
            # FxRtCSDef.h defines ARM_STATE_ERROR=100 and ARM_ERR_Emcy=13.
            if error == 13:
                reason = "控制器报告急停，请先在示教器上核对急停状态"
            elif error or mode == 100:
                reason = "控制器报警，请先在示教器上核对故障"
            elif button:
                reason = "末端按钮已按下，请松开按钮，待恢复位置模式并停稳后重试"
            elif mode == ARM_STATE_IDLE:
                reason = "处于下使能状态（IDLE），请在示教器上核对使能状态和位置模式"
            elif pvt_modes:
                reason = f"PVT 控制模式异常，预期 {pvt_modes}"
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
        cmd, vel = out.get("fb_joint_cmd"), out.get("fb_joint_vel")
        pvt_state = pvt_slot = None
        pvt_inputs: tuple[tuple[str, int], ...] = ()
        if pvt_modes:
            try:
                data = raw["inputs"][index]
                pvt_state, pvt_slot = data["pvt_run_state"], data["pvt_run_id"]
            except (KeyError, IndexError, TypeError) as exc:
                raise RuntimeError(f"天机{arm}缺少 PVT 状态反馈") from exc
            if (
                type(pvt_state) is not int or pvt_state not in (0, 1, 2)
                or type(pvt_slot) is not int or not 0 <= pvt_slot <= 255
            ):
                raise RuntimeError(f"天机{arm} PVT 状态异常，状态 {pvt_state}，槽位 {pvt_slot}，帧号 {frame}")
            # These RT_IN fields help distinguish an unrefreshed input channel
            # from a controller that only omits PVT run-state reporting.
            pvt_inputs = tuple(
                (key, data[key]) for key in ("rt_in_switch", "in_frame_serial", "pvt_id", "pvt_id_update")
                if type(data.get(key)) is int
            )
        samples.append(ArmSample(
            frame, joints, trajectory_state, out["low_speed_flag"][0], mode,
            joint_cmd=tuple(cmd) if isinstance(cmd, (list, tuple)) and len(cmd) == 7 else (),
            joint_vel=tuple(vel) if isinstance(vel, (list, tuple)) and len(vel) == 7 else (),
            pvt_state=pvt_state, pvt_slot=pvt_slot, pvt_inputs=pvt_inputs,
            speed_inputs=speed_inputs(raw, index) if include_speed else (),
        ))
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


def confirm_standstill(session: Any, *, teaching_index: int | None = None) -> bool:
    """Require fresh, stationary feedback in a stable mode on both arms."""
    # A jog restores position mode only on the taught arm. The other arm may
    # already be servo-off after a quick stop and must still prove standstill.
    peer = 1 - teaching_index if teaching_index is not None else None
    with session._lock:
        first = read_samples_locked(session, 0, 1, allow_idle_index=peer)
    # Never wait for a moving arm to settle. Only allow a short frame refresh.
    current = first
    deadline = time.monotonic() + 0.05
    while time.monotonic() < deadline:
        for arm, initial, sample in zip(("左臂", "右臂"), first, current, strict=True):
            if not sample.stopped or sample.mode != initial.mode:
                logger.warning(
                    "天机%s退出示教时停稳确认失败，首帧模式=%d，cur_state=%d，%s",
                    arm, initial.mode, sample.mode, sample.status,
                )
                return False
        if all(a.frame != b.frame for a, b in zip(first, current, strict=True)):
            return True
        time.sleep(POLL_INTERVAL)
        with session._lock:
            current = read_samples_locked(session, 0, 1, allow_idle_index=peer)
    logger.warning(
        "天机退出示教时反馈未刷新或超时，左臂首帧 %d，最后%s，右臂首帧 %d，最后%s",
        first[0].frame, current[0].status, first[1].frame, current[1].status,
    )
    return False
