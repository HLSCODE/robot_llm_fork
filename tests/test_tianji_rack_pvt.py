"""Offline controller simulation. No session connects to a device."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event, Lock
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

np = pytest.importorskip("numpy")

from src.devices.robots.tianji import rack_execution  # noqa: E402
from src.devices.robots.tianji.rack_motion import RackPlanner  # noqa: E402
from src.domain.tube_rack import RackPlan, RackSegment  # noqa: E402


def segment(a=0., b=2.):
    start = (a, 0., 0., 0., 0., 0., 0.)
    end = (b, *start[1:])
    points = tuple(map(tuple, np.linspace(start, end, 51).tolist()))
    return RackSegment("对准", start, end, points, 25, 50, 0., 0.)


def planner():
    def fk(q):
        pose = np.eye(4)
        pose[:3, 3] = q[:3]
        return pose.tolist()

    return RackPlanner(SimpleNamespace(fk=fk), np.eye(4), [(-180, 180, 180, 900)] * 7)


def test_pvt_cache_is_profile_local_even_with_a_custom_recording_location(tmp_path):
    from src.configuration.settings import ApplicationSettings

    base = ApplicationSettings.defaults()
    settings = replace(
        base,
        robot=replace(base.robot, provider="tianji", profile_id="test-pvt"),
        data=replace(base.data, robot_data_dir=str(tmp_path), trajectories_directory=str(tmp_path / "teach")),
    )
    config = settings.robot_configuration()
    assert Path(config.rack_pvt_directory) == tmp_path / "profiles/test-pvt/runtime/pvt_cache"
    assert Path(config.trajectory_directory) == tmp_path / "teach"
    conflict = replace(
        settings, data=replace(settings.data, trajectories_directory=config.rack_pvt_directory),
    )
    assert not conflict.robot_configuration().rack_pvt_directory


def test_all_segments_prechecked_before_first_upload(tmp_path):
    control, session, _ = simulation(tmp_path)
    original = RackPlan((segment(),), segment(2., 3.), segment(3., 1.))
    control.planner.plan = Mock(return_value=original)
    control._wait_for_start = Mock()
    plan = control.prepare(
        SimpleNamespace(arm="left", columns=8),
        SimpleNamespace(pvt_playback=True, controller_acceleration_percent=3),
        15, 25,
    )
    for step in (*plan.approach, plan.lower, plan.lift):
        assert step.fmv_hz == 500 and len(step.points_deg) == 501
    assert plan.lift.points_deg[-1] == original.lift.points_deg[-1]
    session.robot_backend.send_pvt_file.assert_not_called()
    assert not list(tmp_path.rglob("*.fmv"))
    control.planner.plan.return_value = replace(original, lift=segment(3., 150.))
    with pytest.raises(ValueError, match="速度"):
        control.prepare(
            SimpleNamespace(arm="left", columns=8),
            SimpleNamespace(pvt_playback=True, controller_acceleration_percent=3),
            15, 25,
        )
    assert not session.robot_backend.method_calls


@pytest.mark.parametrize("bad", ["pos", "joint", "rate", "cancel"])
def test_densified_samples_are_revalidated(bad, monkeypatch):
    motion = planner()
    step = segment()
    if bad == "pos":
        original = motion.kine.fk

        def fk(q):
            pose = original(q)
            if 0.04 < q[0] < 0.08:
                pose[1][3] = 2.
            return pose

        motion.kine.fk = fk
    if bad == "joint":
        motion.limits[0, 1] = 1.0
    if bad == "rate":
        motion.limits[0, 3] = 50.
    with pytest.raises((ValueError, RuntimeError), match="侧偏|限位|速度|取消"):
        motion.as_fmv(step, stop_requested=lambda: bad == "cancel")


def simulation(directory, arm="A"):
    session = Mock(connected=True, initialised=True)
    session._lock = Lock()
    session._uploaded_trajectory_fingerprints = {"A": "old-a", "B": "old-b"}
    session._dcss.m_Out = [SimpleNamespace(m_TrajState=0), SimpleNamespace(m_TrajState=0)]
    client = Mock()
    client._session = session
    client._button_monitor_thread.motion_guard.return_value = nullcontext(Event())
    state = SimpleNamespace(
        time=0., mode=1, running_since=None, frame=0, fault=None, cancelled=False,
        target=segment(), uploaded=[], commands=[],
    )
    backend = session.robot_backend
    index = 0 if arm == "A" else 1
    slot = index + 1
    state.slot = slot

    def sleep(dt):
        assert not session._lock.locked()
        state.time += dt

    def read():
        assert session._lock.locked()
        playing = state.running_since is not None
        if not playing or state.fault != "stale":
            state.frame += 1
        t = state.time - state.running_since if playing else 0.
        q = state.target.points_deg[min(round(t * 50), 50)]
        if state.fault == "early_idle" and playing:
            q = state.target.points_deg[5]
        if state.fault == "drift" and playing:
            q = (q[0], 3., *q[2:])
        if state.fault == "start" and state.uploaded:
            q = state.target.end_deg
        pvt = 2 if playing and t < 1.0 else 0
        if playing:
            pvt = {"no_start": 0, "error": 3, "endless": 2}.get(state.fault, pvt)
            if state.fault == "cancel":
                state.cancelled = True
        if state.mode == 1:
            pvt = 2 if state.fault == "busy" else 0
            if state.fault == "restore" and playing:
                q = state.target.points_deg[0]
        if state.fault == "loading" and playing and t < 0.08:
            pvt = 1
        mode = 3 if state.fault == "mode" and playing else state.mode
        out = dict(frame_serial=state.frame, tip_di=[0], low_speed_flag=[int(pvt != 2)], fb_joint_pos=q)
        if state.fault == "moved" and state.uploaded:
            out["low_speed_flag"] = [0]
            state.fault = None
        raw = dict(
            states=[dict(cur_state=mode, err_code=0)] * 2, outputs=[out] * 2,
            inputs=[dict(pvt_run_state=pvt, pvt_run_id=(
                0 if pvt == 1 else 3 if state.fault == "slot" and pvt else slot
            ))] * 2,
        )
        if state.fault == "missing":
            del raw["inputs"]
        if state.fault == "slot_changed" and playing and pvt == 0:
            raw["inputs"][index]["pvt_run_id"] = 3
        return raw

    def switch(arm, state_value):
        assert session._lock.locked()
        state.commands.append(("mode", arm, state_value))
        if state_value == 1:
            state.restore_at = state.time - state.running_since
        if state.fault != "stuck":
            state.mode = state_value
        return True

    def upload(arm, path, pvt_id):
        assert session._lock.locked()
        assert state.mode == 2 and pvt_id == slot
        state.uploaded.append(Path(path))
        if state.fault == "cancel_upload":
            state.cancelled = True
        if state.fault == "slow_upload":
            state.time += 1.2
        return state.fault != "upload"

    def launch(arm, pvt_id):
        assert session._lock.locked()
        state.commands.append(("play", arm, pvt_id))
        state.running_since = state.time
        return state.fault != "launch"

    session.read_state_buffer.side_effect = read
    backend.set_state.side_effect = switch
    backend.send_pvt_file.side_effect = upload
    backend.set_pvt_id.side_effect = launch
    state.clock = SimpleNamespace(monotonic=lambda: state.time, sleep=sleep)
    executor = rack_execution.RackExecutor(
        client, SimpleNamespace(value=arm), planner(), pvt_directory=directory,
    )
    return executor, session, state


def setup(monkeypatch, tmp_path, arm="A"):
    from src.devices.robots.tianji import rack_pvt

    control, session, state = simulation(tmp_path, arm)
    for module in (rack_execution, rack_pvt):
        monkeypatch.setattr(module, "time", state.clock)
    return control, session, state


@pytest.mark.parametrize(("arm", "filename", "slot"), [("A", "left.fmv", 1), ("B", "right.fmv", 2)])
def test_pvt_runs_checked_slot_and_restores_position(monkeypatch, tmp_path, arm, filename, slot):
    control, session, state = setup(monkeypatch, tmp_path, arm)
    path = tmp_path / filename
    path.write_text("old")
    step = control.planner.as_fmv(state.target)
    control.execute(step, lambda: False, 3)
    assert state.commands == [("mode", arm, 2), ("play", arm, slot), ("mode", arm, 1)]
    assert state.time - state.running_since >= 1.0
    assert state.uploaded == [path] and path.read_text().splitlines()[0] == "PoinType=9@501"
    assert session._uploaded_trajectory_fingerprints.get(arm) not in ("old-a", "old-b")
    assert session._uploaded_trajectory_fingerprints["B" if arm == "A" else "A"].startswith("old")
    session.robot_backend.set_pln_cart.assert_not_called()
    control.client.movej.assert_not_called()
    control.client.quick_stop.assert_not_called()
    session.robot_backend.clear_error.assert_not_called()


def silent_pvt(session, state, step, *, delay=0.074, fault=None, low_speed=False, pulse=False):
    """Replay a 500 Hz file with the field behaviour seen on the B8 run."""
    original = session.read_state_buffer.side_effect
    points = step.points_deg

    def read():
        raw = original()
        data, out = raw["inputs"][0], raw["outputs"][0]
        data.update(pvt_run_state=0, pvt_run_id=0, in_frame_serial=123, rt_in_switch=0,
                    pvt_id=0, pvt_id_update=0)
        if state.running_since is None:
            return raw
        elapsed = state.time - state.running_since
        t = elapsed - delay
        i = max(0, int(t * 500))
        playing = 0 < i < len(points)
        out["low_speed_flag"] = [int(not playing)]
        cmd = points[min(i, len(points) - 1)]
        actual = points[max(0, min(i - 2, len(points) - 1))]
        if fault in ("midpoints", "off_path", "load_then_midpoints") and playing:
            nxt = points[min(i + 1, len(points) - 1)]
            cmd = tuple((a + b) / 2 for a, b in zip(cmd, nxt, strict=True))
            if fault == "off_path":
                cmd = (*cmd[:6], cmd[6] + 0.0004)
        out["fb_joint_cmd"] = tuple(round(v, 4) for v in cmd)
        out["fb_joint_pos"] = actual
        if fault == "static":
            out["fb_joint_pos"] = points[0]
        if fault == "jump":
            out["fb_joint_cmd"] = out["fb_joint_pos"] = points[-1]
        if low_speed or fault == "no_motion_flag":
            out["low_speed_flag"] = [1]
        if pulse and 0.01 <= elapsed < 0.04:
            data.update(pvt_run_state=2, pvt_run_id=state.slot)
        if fault == "feedback_stall" and i >= 110:
            out["fb_joint_pos"] = points[110]
        if fault == "short_stall" and i >= 135:
            out["fb_joint_cmd"] = out["fb_joint_pos"] = points[135]
        if fault == "feedback_after_end" and i >= 180:
            out["fb_joint_cmd"] = out["fb_joint_pos"] = (0.0544, *points[-1][1:])
        if fault == "bad_command":
            out["fb_joint_cmd"] = (*cmd[:6], 5.)
        if fault == "no_command":
            del out["fb_joint_cmd"]
        if fault == "nonfinite":
            out["fb_joint_cmd"] = (*cmd[:6], float("nan"))
        if fault == "stalled" and t > 0.4:
            out["fb_joint_pos"] = out["fb_joint_cmd"] = points[200]
            out["low_speed_flag"] = [1]
        if fault == "wrong_slot" and i > len(points) // 2:
            data["pvt_run_id"] = 3
        if fault in ("loaded", "load_then_midpoints", "live_load") and t < 0:
            data["pvt_run_state"] = 1
        if fault == "live_load":
            data["rt_in_switch"] = 1
        if fault == "slot_echo" and t < 0:
            data["pvt_run_id"] = 1
        if fault == "still_loading" or (fault == "reload" and t > 0.5):
            data["pvt_run_state"] = 1
        if fault == "late_running" and t > 0.5:
            data.update(pvt_run_state=2, pvt_run_id=1)
        if fault == "late_valid" and 0.5 < t < 1.5:
            data.update(pvt_run_state=2, pvt_run_id=1)
        if fault == "early_end" and t > 0.6:
            out["fb_joint_cmd"] = out["fb_joint_pos"] = points[-1]
            out["low_speed_flag"] = [1]
        if fault == "bad_restore_slot" and state.mode == 1:
            data["pvt_run_id"] = 3
        if fault == "late_error" and t > 0.5:
            data["pvt_run_state"] = 3
        return raw

    session.read_state_buffer.side_effect = read


def micro_step(control):
    # Like A2, 191 FMV rows including a stationary tail. A partial move can
    # already be within the ordinary joint and Cartesian arrival tolerances.
    original = segment(0., 0.05343)
    rows = tuple(map(tuple, np.linspace(original.start_deg, original.end_deg, 16).tolist()))
    return control.planner.as_fmv(replace(original, points_deg=rows + (original.end_deg,) * 4))


@pytest.mark.parametrize(("arm", "pulse", "fault"), [
    ("B", False, None), ("B", True, "feedback_after_end"), ("A", False, "load_then_midpoints"),
])
def test_low_speed_micro_pvt_waits_for_full_playback(monkeypatch, tmp_path, arm, pulse, fault):
    control, session, state = setup(monkeypatch, tmp_path, arm)
    step = micro_step(control)
    silent_pvt(session, state, step, delay=0.126, low_speed=True, pulse=pulse, fault=fault)
    control.execute(step, lambda: False, 3)
    assert 0.126 + 191 / 500 <= state.restore_at < 0.65
    assert state.commands == [
        ("mode", arm, 2), ("play", arm, 1 if arm == "A" else 2), ("mode", arm, 1),
    ]


@pytest.mark.parametrize(("fault", "pulse"), [
    ("static", False), ("jump", False), ("off_path", False), ("wrong_slot", False),
    ("short_stall", False), ("feedback_stall", False),
    ("jump", True), ("no_command", True), ("nonfinite", True),
])
def test_low_speed_micro_pvt_requires_advances_and_end_command(
    monkeypatch, tmp_path, fault, pulse,
):
    control, session, state = setup(monkeypatch, tmp_path, "B")
    step = micro_step(control)
    silent_pvt(session, state, step, low_speed=True, fault=fault, pulse=pulse)
    with pytest.raises(RuntimeError):
        control.execute(step, lambda: False, 3)
    assert state.commands == [("mode", "B", 2), ("play", "B", 2)]
    control.client.quick_stop.assert_called_once_with(control.arm)


@pytest.mark.parametrize(("distance", "count"), [
    (0.25, 51),  # Slow but outside the micro-motion range.
    (0.17, 10),  # Small but peak joint speed above 1 degree/s.
])
def test_low_speed_flag_cannot_confirm_larger_or_faster_pvt(
    monkeypatch, tmp_path, distance, count,
):
    control, session, state = setup(monkeypatch, tmp_path)
    original = segment(0., distance)
    rows = tuple(map(tuple, np.linspace(original.start_deg, original.end_deg, count).tolist()))
    step = control.planner.as_fmv(replace(original, points_deg=rows))
    silent_pvt(session, state, step, low_speed=True)
    with pytest.raises(RuntimeError, match="未确认启动"):
        control.execute(step, lambda: False, 3)


@pytest.mark.parametrize(("arm", "distance"), [("A", 2.), ("B", -0.19), ("B", 0.08)])
def test_zero_pvt_feedback_uses_actual_fmv_progress(monkeypatch, tmp_path, caplog, arm, distance):
    control, session, state = setup(monkeypatch, tmp_path, arm)
    state.target = segment(0., distance)
    step = control.planner.as_fmv(state.target)
    silent_pvt(session, state, step)
    with caplog.at_level("INFO"):
        control.execute(step, lambda: False, 3)
    assert "七轴指令和实测位移" in caplog.text
    assert "in_frame_serial=123" in caplog.text
    assert state.commands == [("mode", arm, 2), ("play", arm, 1 if arm == "A" else 2), ("mode", arm, 1)]
    assert state.time - state.running_since >= 0.074 + len(step.points_deg) / 500
    control.client.quick_stop.assert_not_called()


@pytest.mark.parametrize("fault", ["midpoints", "loaded", "load_then_midpoints", "slot_echo"])
def test_pvt_accepts_half_frames_and_initial_transients_when_rt_in_off(
    monkeypatch, tmp_path, caplog, fault,
):
    control, session, state = setup(monkeypatch, tmp_path)
    step = control.planner.as_fmv(state.target)
    silent_pvt(session, state, step, fault=fault)
    with caplog.at_level("INFO"):
        control.execute(step, lambda: False, 3)
    assert "七轴指令和实测位移" in caplog.text
    if "midpoints" in fault:
        assert ".5/" in caplog.text
    if fault != "midpoints":
        assert "PVT 反馈变化" in caplog.text
    assert state.time - state.running_since >= 0.074 + len(step.points_deg) / 500
    assert state.commands == [("mode", "A", 2), ("play", "A", 1), ("mode", "A", 1)]
    control.client.quick_stop.assert_not_called()


@pytest.mark.parametrize("fault", [
    "static", "jump", "no_motion_flag", "no_command", "bad_command", "nonfinite", "stalled",
    "wrong_slot", "live_load", "still_loading", "late_running", "late_error", "off_path", "reload",
])
def test_zero_feedback_cannot_mask_incomplete_or_conflicting_motion(monkeypatch, tmp_path, fault):
    control, session, state = setup(monkeypatch, tmp_path)
    step = control.planner.as_fmv(state.target)
    silent_pvt(session, state, step, fault=fault)
    with pytest.raises(RuntimeError):
        control.execute(step, lambda: False, 3)
    assert state.commands == [("mode", "A", 2), ("play", "A", 1)]
    control.client.quick_stop.assert_called_once_with(control.arm)
    session.robot_backend.clear_error.assert_not_called()
    session.robot_backend.set_pln_cart.assert_not_called()
    if fault in ("wrong_slot", "late_error"):
        assert state.time - state.running_since < 1
    elif fault == "stalled":
        assert state.time - state.running_since >= 6
    elif fault not in ("late_running", "reload"):
        assert 2 <= state.time - state.running_since < 2.1


@pytest.mark.parametrize(("fault", "minimum"), [("late_valid", 1.5), ("early_end", 1.002)])
def test_silent_pvt_waits_for_delayed_playback_and_any_late_running_state(
    monkeypatch, tmp_path, fault, minimum,
):
    control, session, state = setup(monkeypatch, tmp_path)
    step = control.planner.as_fmv(state.target)
    silent_pvt(session, state, step, delay=0.250, fault=fault)
    control.execute(step, lambda: False, 3)
    assert state.time - state.running_since >= 0.250 + minimum
    assert state.restore_at < 0.250 + minimum + 0.12
    assert state.commands[-1] == ("mode", "A", 1)
    control.client.quick_stop.assert_not_called()


@pytest.mark.parametrize(("report", "command"), [
    ("silent", None), ("pulse", None), ("sustained", None),
    ("pulse", "no_command"), ("pulse", "nonfinite"), ("pulse", "off_path"),
])
def test_lift_waits_for_delayed_playback_including_repeated_endpoints(
    monkeypatch, tmp_path, caplog, report, command,
):
    """A1 reported running for one poll before the delayed 3901-row lift started."""
    control, session, state = setup(monkeypatch, tmp_path)
    original = segment(0., 8.)
    rows = tuple(map(tuple, np.linspace(original.start_deg, original.end_deg, 388).tolist()))
    step = control.planner.as_fmv(replace(original, points_deg=rows + (original.end_deg,) * 3))
    assert len(step.points_deg) == 3901
    delay = 0.213
    finish = delay + len(step.points_deg) / 500
    silent_pvt(session, state, step, delay=delay, fault=command)
    read = session.read_state_buffer.side_effect

    def lift():
        raw = read()
        if state.running_since is not None:
            t = state.time - state.running_since
            data, out = raw["inputs"][0], raw["outputs"][0]
            if t < 0.047:
                data.update(pvt_run_state=1, pvt_run_id=1)
            elif (report == "pulse" and t < 0.058) or (report == "sustained" and t < finish - 0.064):
                data.update(pvt_run_state=2, pvt_run_id=1)
            if t >= finish - 0.064:
                out["low_speed_flag"] = [1]
        return raw

    session.read_state_buffer.side_effect = lift
    with caplog.at_level("INFO"):
        control.execute(step, lambda: False, 3)
    # Check the command itself. Waiting for mode feedback can hide an early request.
    assert finish <= state.restore_at < finish + 0.20
    assert "转为停稳但未到位" not in caplog.text
    assert "起播延迟" in caplog.text
    assert state.commands == [("mode", "A", 2), ("play", "A", 1), ("mode", "A", 1)]
    control.client.quick_stop.assert_not_called()


@pytest.mark.parametrize(("mode", "moving"), [(2, False), (101, False), (1, True)])
def test_restore_timeout_reports_fresh_transition_feedback_separately(
    monkeypatch, tmp_path, caplog, mode, moving,
):
    control, session, state = setup(monkeypatch, tmp_path)
    read = session.read_state_buffer.side_effect

    def stuck():
        raw = read()
        if state.mode == 1 and state.running_since is not None:
            raw["states"][0]["cur_state"] = mode
            raw["outputs"][0]["low_speed_flag"] = [int(not moving)]
        return raw

    session.read_state_buffer.side_effect = stuck
    with caplog.at_level("INFO"), pytest.raises(RuntimeError, match="等待模式 1 停稳超时") as exc:
        control.execute(control.planner.as_fmv(state.target), lambda: False, 3)
    assert f"cur_state={mode}" in str(exc.value)
    assert f"low_speed_flag={int(not moving)}" in str(exc.value)
    assert f"帧号 {state.frame}" in str(exc.value)
    assert "切模反馈" in caplog.text and "恢复位置模式异常" in caplog.text
    assert "最大新帧间隔 2." not in caplog.text
    assert state.commands == [("mode", "A", 2), ("play", "A", 1), ("mode", "A", 1)]
    control.client.quick_stop.assert_called_once_with(control.arm)


def test_silent_pvt_rejects_wrong_slot_even_during_restore(monkeypatch, tmp_path):
    control, session, state = setup(monkeypatch, tmp_path)
    step = control.planner.as_fmv(state.target)
    silent_pvt(session, state, step, fault="bad_restore_slot")
    with pytest.raises(RuntimeError, match="槽位"):
        control.execute(step, lambda: False, 3)
    control.client.quick_stop.assert_called_once_with(control.arm)


@pytest.mark.parametrize("fault", [
    "cancel_upload", "cancel", "stale", "upload", "launch", "mode", "error",
    "slot", "slot_changed", "no_start", "early_idle", "endless", "stuck", "drift", "start",
    "slow_upload", "moved",
])
def test_pvt_failures_stop_without_retry_or_forced_reset(monkeypatch, tmp_path, fault):
    control, session, state = setup(monkeypatch, tmp_path)
    state.fault = fault
    with pytest.raises((ValueError, RuntimeError, TimeoutError)):
        control.execute(control.planner.as_fmv(state.target), lambda: state.cancelled, 3)
    assert state.time < 12
    control.client.quick_stop.assert_called_once_with(control.arm)
    assert ("mode", "A", 1) not in state.commands
    if fault in ("cancel_upload", "upload", "stuck", "start", "slow_upload", "moved"):
        session.robot_backend.set_pvt_id.assert_not_called()
    else:
        session.robot_backend.set_pvt_id.assert_called_once()
    session.robot_backend.set_pln_cart.assert_not_called()
    session.robot_backend.clear_error.assert_not_called()


@pytest.mark.parametrize("fault", ["missing", "busy", "unsupported"])
def test_pvt_unavailable_preserves_cache_and_refuses_before_switch(monkeypatch, tmp_path, fault):
    control, session, state = setup(monkeypatch, tmp_path)
    state.fault = fault
    if fault == "unsupported":
        del session._uploaded_trajectory_fingerprints
    previous = tmp_path / "left.fmv"
    previous.write_text("last segment")
    with pytest.raises((ValueError, RuntimeError), match="PVT|停稳"):
        control.execute(control.planner.as_fmv(state.target), lambda: False, 3)
    assert previous.read_text() == "last segment"
    assert not state.commands
    control.client.quick_stop.assert_not_called()


def test_pvt_allows_loading_before_the_slot_is_identified(monkeypatch, tmp_path):
    control, session, state = setup(monkeypatch, tmp_path)
    state.fault = "loading"
    control.execute(control.planner.as_fmv(state.target), lambda: False, 3)
    assert state.commands[-1] == ("mode", "A", 1)
    control.client.quick_stop.assert_not_called()


def test_restore_rechecks_end_feedback(monkeypatch, tmp_path):
    control, session, state = setup(monkeypatch, tmp_path)
    state.fault = "restore"
    with pytest.raises(RuntimeError, match="偏离终点"):
        control.execute(control.planner.as_fmv(state.target), lambda: False, 3)
    assert state.commands[-1] == ("mode", "A", 1)
    control.client.quick_stop.assert_called_once_with(control.arm)


def test_stale_during_upload_wait_never_launches(monkeypatch, tmp_path):
    control, session, state = setup(monkeypatch, tmp_path)
    read = session.read_state_buffer.side_effect

    def freeze():
        result = read()
        if state.uploaded:
            for output in result["outputs"]:
                output["frame_serial"] = 1234
        return result

    session.read_state_buffer.side_effect = freeze
    with pytest.raises(TimeoutError):
        control.execute(control.planner.as_fmv(state.target), lambda: False, 3)
    session.robot_backend.set_pvt_id.assert_not_called()
    control.client.quick_stop.assert_called_once_with(control.arm)


def test_dual_pvt_uses_shared_session_and_overlaps_playback_only(tmp_path):
    left, session, a = simulation(tmp_path, "A")
    right, peer, b = simulation(tmp_path, "B")
    b.target = segment(2., 0.)
    right.session = right.client._session = session
    peer._lock = session._lock
    # The two arms may expose different PVT telemetry on the same session.
    silent_pvt(session, a, left.planner.as_fmv(a.target))
    both = Barrier(2)
    events = []
    overlap = Event()
    readers = (session.read_state_buffer.side_effect, peer.read_state_buffer.side_effect)

    def read():
        a.time = b.time = time.monotonic()
        first, second = (reader() for reader in readers)
        return {key: [first[key][0], second[key][1]] for key in first}

    session.read_state_buffer.side_effect = read

    def route(method):
        calls = {arm: getattr(s.robot_backend, method).side_effect for arm, s in (
            ("A", session), ("B", peer),
        )}

        def dispatch(arm, *args):
            events.append((method, arm, args[-1]))
            if method == "set_pvt_id" and (a.running_since or b.running_since):
                assert a.mode == b.mode == 2
                overlap.set()
            return calls[arm](arm, *args)

        return dispatch

    for name in ("set_state", "send_pvt_file", "set_pvt_id"):
        getattr(session.robot_backend, name).side_effect = route(name)

    def run(control, state):
        step = control.planner.as_fmv(state.target)
        both.wait(timeout=3)
        control.execute(step, lambda: False, 3)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run, left, a), pool.submit(run, right, b)]
        for future in futures:
            future.result(timeout=8)
    assert overlap.is_set()
    assert [event[0] for event in events if event[0] != "set_state"] == [
        "send_pvt_file", "set_pvt_id", "send_pvt_file", "set_pvt_id",
    ]
    assert a.uploaded == [tmp_path / "left.fmv"] and b.uploaded == [tmp_path / "right.fmv"]
    assert a.mode == b.mode == 1
    assert not session._uploaded_trajectory_fingerprints


def test_pvt_diagnoses_blocked_upload_and_records_ack_separately(monkeypatch, tmp_path, caplog):
    import logging

    control, session, state = setup(monkeypatch, tmp_path)
    uploaded = session.robot_backend.send_pvt_file.side_effect
    warned = Event()

    class Probe(logging.Handler):
        def emit(self, record):
            if "PVT 上传" in record.getMessage() and "调用栈" in record.getMessage():
                warned.set()

    def blocked_upload(*args):
        assert session._lock.locked()
        assert warned.wait(3), "PVT 上传未返回时没有独立告警"
        session.robot_backend.set_pvt_id.assert_not_called()
        control.client.quick_stop.assert_not_called()
        return uploaded(*args)

    session.robot_backend.send_pvt_file.side_effect = blocked_upload
    handler = Probe()
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        with caplog.at_level("INFO"):
            control.execute(control.planner.as_fmv(state.target), lambda: False, 3)
    finally:
        root.removeHandler(handler)
    for text in ("blocked_upload", "SDK 锁等待", "上传互斥等待", "PVT 上传返回",
                 "PVT 启动命令", "应答耗时", "对侧右臂"):
        assert text in caplog.text
    assert caplog.text.index("PVT 上传返回") < caplog.text.index("PVT 启动命令")
    assert state.commands == [("mode", "A", 2), ("play", "A", 1), ("mode", "A", 1)]
    control.client.quick_stop.assert_not_called()


def test_pvt_ack_logging_does_not_postpone_feedback_timeout(monkeypatch, tmp_path, caplog):
    import logging
    from src.devices.robots.tianji import rack_pvt

    control, session, state = setup(monkeypatch, tmp_path)
    delays = []

    class SlowLog(logging.Handler):
        def emit(self, record):
            if "PVT 启动命令" in record.getMessage() and not delays:
                delays.append((session._lock.locked(), rack_pvt._UPLOAD_LOCK.locked()))
                state.time += 1.25

    handler = SlowLog()
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        with caplog.at_level("INFO"), pytest.raises(TimeoutError, match="反馈未刷新"):
            control.execute(control.planner.as_fmv(state.target), lambda: False, 3)
    finally:
        root.removeHandler(handler)
    assert delays == [(False, False)]
    assert state.time - state.running_since < 1.5
    control.client.quick_stop.assert_called_once_with(control.arm)
