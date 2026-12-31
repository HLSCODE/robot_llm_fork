"""One native KeepJA speed command and its diagnostic record."""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from .feedback import ArmSample, speed_inputs

_TIMEOUT_MS = 50
_STAGES = ("clear_set", "set_vel_acc", "send_cmd_wait_response")
_UNCONFIRMED = "天机控制器未确认速度设置，未下发轨迹"
_FRAME_MODULUS = 1_000_000  # FxRtCSDef.h, RT_OUT.m_OutFrameSerial
# At 1 ms per output frame allow one extra response window for buffer delay.
_MAX_FRAME_ADVANCE = 2 * _TIMEOUT_MS
_REQUIRED_MATCHES = 2
# Site-approved exception for this exact (velocity, acceleration) request only.
# The controller's reason for the lower readback is unknown.
_COMPATIBLE_REQUEST = (25, 3)
_COMPATIBLE_ECHO = (25, 2)


def _native_wait(backend: Any, send: Callable[[int], bool]) -> Any:
    """Only use the native signature for the pinned, unmodified SDK wrapper."""
    lib = getattr(backend, "_lib", None)
    if not isinstance(lib, ctypes.CDLL):
        return None
    try:
        from tj_robot_proj import __version__
        from tj_robot_proj.native.backend.robot_backend import RobotBackend

        if (
            __version__ != "0.2.0"
            or getattr(send, "__func__", None) is not RobotBackend.send_cmd_wait_response
        ):
            return None
        # Indexing does not alter the SDK's shared function prototype.
        native = lib["OnSetSendWaitResponse"]
        native.restype = ctypes.c_long
        return native
    except (ImportError, AttributeError):
        return None


def _echo(fields: tuple[tuple[str, int], ...]) -> str:
    return "，".join(f"{key}={value}" for key, value in fields) or "RT_IN 不可用"


def _feedback(sample: ArmSample) -> str:
    # read_samples_locked only accepts samples with zero controller error.
    return f"{sample.status}，cur_state={sample.mode}，err_code=0，{_echo(sample.speed_inputs)}"


def _ratios(sample: ArmSample) -> tuple[int, int]:
    fields = dict(sample.speed_inputs)
    velocity = fields.get("joint_vel_ratio", -1)
    acceleration = fields.get("joint_acc_ratio", -1)
    if fields.get("rt_in_switch") != 0:
        raise RuntimeError(f"{_UNCONFIRMED}，无法确认实时输入已关闭")
    if not (1 <= velocity <= 100 and 1 <= acceleration <= 100):
        raise RuntimeError(f"{_UNCONFIRMED}，速度或加速度回显缺失或无效")
    return velocity, acceleration


def subscription_snapshot(session: Any, index: int) -> str:
    """Read only the last subscription cache after releasing the SDK mutex."""
    try:
        raw = session.get_sub_data_raw()
        state, out = raw["states"][index], raw["outputs"][index]
        return (
            f"订阅缓存帧号 {out['frame_serial']}，cur_state={state['cur_state']}，"
            f"err_code={state['err_code']}，low_speed_flag={out['low_speed_flag'][0]}，"
            f"{_echo(speed_inputs(raw, index))}"
        )
    except Exception:
        return "订阅缓存不可用"


@dataclass(slots=True)
class SpeedSetting:
    velocity: int
    acceleration: int
    before: ArmSample
    after: ArmSample | None = None
    failed_stage: str = ""
    rc: int | None = None
    results: dict[str, tuple[bool | None, float]] = field(default_factory=dict)
    deadline: float = 0.0
    matches: int = 0
    fresh_frames: int = 0
    used_compatible_echo: bool = False

    def _call(self, name: str, operation: Callable[[], bool]) -> None:
        self.failed_stage = name
        ok = None
        started = monotonic()
        try:
            ok = bool(operation())
        finally:
            self.results[name] = (ok, (monotonic() - started) * 1000)
        if not ok:
            if name != "send_cmd_wait_response" or self.rc != 0:
                raise RuntimeError(_UNCONFIRMED)
            # A raw zero is ambiguous. Keep the failure pending until the
            # requested change is visible within the original response budget.
            self.deadline = started + _TIMEOUT_MS / 1000
            self.remaining()
            if _ratios(self.before) == (self.velocity, self.acceleration):
                raise RuntimeError(f"{_UNCONFIRMED}，设置前比例已相同，无法确认本次写入")
            return
        self.failed_stage = ""

    def apply_locked(self, backend: Any, arm: str) -> None:
        def send() -> bool:
            wrapper = backend.send_cmd_wait_response
            native = _native_wait(backend, wrapper)
            if native is None:
                return bool(wrapper(_TIMEOUT_MS))
            # Same call and success condition as SDK 0.2.0. Never retry on error.
            self.rc = native(ctypes.c_long(_TIMEOUT_MS))
            return self.rc > 0

        self._call("clear_set", lambda: backend.clear_set())
        self._call("set_vel_acc", lambda: backend.set_vel_acc(arm, self.velocity, self.acceleration))
        self._call("send_cmd_wait_response", send)

    def remaining(self) -> float:
        seconds = self.deadline - monotonic()
        if seconds <= 0:
            detail = "未取得可复核的新帧"
            if self.fresh_frames and self.after is not None:
                velocity, acceleration = _ratios(self.after)
                detail = (
                    f"请求速度 {self.velocity}%、加速度 {self.acceleration}%，"
                    f"末次回显速度 {velocity}%、加速度 {acceleration}%，"
                    f"连续匹配 {self.matches}/{_REQUIRED_MATCHES}"
                )
            raise RuntimeError(f"{_UNCONFIRMED}，速度回显确认超时，{detail}")
        return seconds

    def observe_echo(self, sample: ArmSample) -> bool:
        """For raw zero, require a transition and two new frames after the baseline."""
        self.remaining()
        baseline = self.after is None
        previous = self.after or self.before
        self.after = sample
        # RT_IN may retain its serial when real-time streaming is off. Only
        # a change in the actual pair of limits counts as a refreshed echo.
        received = _ratios(sample)
        requested = (self.velocity, self.acceleration)
        compatible = requested == _COMPATIBLE_REQUEST and received == _COMPATIBLE_ECHO
        # Two different acceptable pairs must never form a confirmation.
        if received != _ratios(previous):
            self.matches = 0
        for serial in (previous.frame, sample.frame):
            if type(serial) is not int or not 0 <= serial < _FRAME_MODULUS:
                raise RuntimeError(f"{_UNCONFIRMED}，速度回显帧号无效")
        last = (previous.frame - self.before.frame) % _FRAME_MODULUS
        current = (sample.frame - self.before.frame) % _FRAME_MODULUS
        if not last <= current <= _MAX_FRAME_ADVANCE:
            raise RuntimeError(f"{_UNCONFIRMED}，速度回显帧号倒退或跳变")
        if baseline or current == last:
            return False
        self.fresh_frames += 1
        if received == _ratios(self.before) or (received != requested and not compatible):
            return False
        self.matches += 1
        if self.matches < _REQUIRED_MATCHES:
            return False
        self.used_compatible_echo = compatible
        self.failed_stage = ""
        return True

    def summary(self) -> str:
        status = f"失败，失败步骤={self.failed_stage}" if self.failed_stage else "已确认"
        calls = dict.fromkeys(_STAGES, "未调用")
        for name, (ok, elapsed_ms) in self.results.items():
            calls[name] = f"{ok if ok is not None else '异常'}（耗时 {elapsed_ms:.3f} ms）"
        details = "，".join(f"{name}={result}" for name, result in calls.items())
        if self.rc == 0:
            status += f"，速度回显确认 {self.matches}/{_REQUIRED_MATCHES}，复核新帧 {self.fresh_frames}"
            if self.used_compatible_echo:
                status += "，采用兼容回显 25%/2%（请求 25%/3%）"
        source = "复核末次" if self.rc == 0 else "确认后"
        after = f"，{source}{_feedback(self.after)}" if self.after else ""
        return (
            f"速度设置{status}，速度 {self.velocity}%，控制器加速度 {self.acceleration}%，"
            f"应答等待上限 {_TIMEOUT_MS} ms，{details}，rc={self.rc if self.rc is not None else '不可用'}，"
            f"设置前{_feedback(self.before)}{after}"
        )
