"""Offline MoveL completion checks using the driver's real SDK boundary."""

from threading import Lock
from unittest.mock import Mock

import pytest

from src.configuration.settings import TianjiRobotSettings
from src.devices.robots.tianji import feedback
from src.devices.robots.tianji.adapter import TianjiRobotAdapter
from src.devices.robots.tianji.driver import TianjiRobotDriver
from src.devices.runtime.arm_models import (
    ArmId, CartesianPose, MotionMode, MotionOptions, RobotOperationError,
)
from src.devices.runtime.models import StopMode


POSE = CartesianPose(0.1, 0.2, 0.3, 0, 0, 0)


@pytest.fixture
def device(monkeypatch, tmp_path):
    sdk = pytest.importorskip("tj_robot_proj")
    client = Mock(closed=False, connected=True)
    monkeypatch.setattr(sdk, "RobotClient", lambda config: client)
    client.movel.return_value = 0
    client.movej_p.return_value = 0
    state = client.get_arm_data.return_value
    state.T_end_ref_world.translation = state.T_end_ref_world.rotation.xyz_euler = (0,) * 3
    state.joints_pos.pos_deg = state.joints_vel.vel_deg_s = (0,) * 7
    session = client._session
    lock = session._lock = Lock()
    session.connected = session.initialised = True
    session._dcss.m_Out = [Mock(m_TrajState=0), Mock(m_TrajState=0)]
    clock = Mock()
    clock.monotonic.return_value = 0.0

    def advance(seconds):
        assert not lock.locked()
        clock.monotonic.return_value += seconds

    clock.sleep.side_effect = advance
    monkeypatch.setattr(feedback, "time", clock)
    settings = TianjiRobotSettings()
    driver = TianjiRobotDriver(
        "127.0.0.1", subscription_interval_seconds=0.01,
        left_base_transform=settings.left_base_transform,
        right_base_transform=settings.right_base_transform,
        left_tool_transform=settings.left_tool_transform,
        right_tool_transform=settings.right_tool_transform,
        joint_limits_rad=settings.joint_limits_rad, trajectory_directory=tmp_path,
        movel_tolerance=0.002,
    )
    try:
        yield TianjiRobotAdapter(driver, default_motion=MotionOptions()), client, session, clock
    finally:
        driver.close()


def snapshot(index, frame, low_speed=1):
    # An unrelated arm may be moving or unavailable.
    raw = {"states": [{}, {}], "outputs": [{}, {}]}
    raw["states"][index] = {"cur_state": 1, "err_code": 0}
    raw["outputs"][index] = {
        "frame_serial": frame, "low_speed_flag": [low_speed],
        "tip_di": [0], "fb_joint_pos": [0.0] * 7,
    }
    return raw


@pytest.mark.parametrize("arm,index", [(ArmId.LEFT, 0), (ArmId.RIGHT, 1)])
def test_next_move_waits_for_three_distinct_stopped_frames(device, arm, index):
    robot, client, session, clock = device
    frames = iter([
        (1, 1, 0), (2, 0, 1), (3, 0, 1), (3, 0, 1), (4, 1, 1),
        (5, 0, 1), (6, 0, 1), (7, 0, 0), (8, 0, 1), (9, 0, 1), (10, 0, 1),
        (11, 0, 1), (12, 0, 1), (13, 0, 1),
    ])
    dispatched = []

    def send(*args, **kwargs):
        dispatched.append((session.read_state_buffer.call_count, kwargs))
        return 0

    def read():
        assert session._lock.locked()
        frame, trajectory, low_speed = next(frames)
        session._dcss.m_Out[index].m_TrajState = trajectory
        return snapshot(index, frame, low_speed)

    session.read_state_buffer.side_effect = read
    client.movel.side_effect = send
    robot.move_to_pose(arm, POSE, MotionMode.LINEAR, velocity_percent=20)
    robot.move_to_pose(arm, POSE, MotionMode.LINEAR, velocity_percent=3)
    assert dispatched == [
        (0, {"vel": 20, "is_block": True, "tolerance": 0.002}),
        (11, {"vel": 3, "is_block": True, "tolerance": 0.002}),
    ]
    assert session.read_state_buffer.call_count == 14
    assert clock.monotonic() == pytest.approx(0.12)


@pytest.mark.parametrize("result", [1, None, -1, True])
def test_joint_pose_interruption_or_unknown_status_is_not_success(device, result):
    robot, client, _, _clock = device
    client.movej_p.return_value = result
    expected = "中断" if type(result) is int and result == 1 else "返回值无效"
    with pytest.raises(RobotOperationError, match=expected):
        robot.move_to_pose(ArmId.RIGHT, POSE, MotionMode.JOINT)


def test_replayed_pair_cannot_confirm_standstill_or_extend_feedback_deadline(device):
    robot, client, session, clock = device
    session.read_state_buffer.side_effect = lambda: snapshot(
        0, 42 + session.read_state_buffer.call_count % 2,
    )
    with pytest.raises(RobotOperationError, match="反馈未刷新"):
        robot.move_to_pose(ArmId.LEFT, POSE, MotionMode.LINEAR)
    assert clock.monotonic() == pytest.approx(1.01, abs=0.01)
    client.movel.assert_called_once()


def test_busy_session_lock_counts_toward_feedback_deadline(device):
    robot, client, session, clock = device
    busy = session._lock = Mock()
    busy.acquire.return_value = False
    with pytest.raises(RobotOperationError, match="反馈未刷新"):
        robot.move_to_pose(ArmId.RIGHT, POSE, MotionMode.LINEAR)
    assert clock.monotonic() == pytest.approx(1.0, abs=0.01)
    busy.acquire.assert_called_with(blocking=False)
    busy.release.assert_not_called()
    session.read_state_buffer.assert_not_called()
    client.movel.assert_called_once()


@pytest.mark.parametrize("frozen,deadline,reason", [(True, 1, "反馈未刷新"), (False, 2, "未停稳")])
def test_blocking_move_times_out_without_resending(device, frozen, deadline, reason):
    robot, client, session, clock = device
    session._dcss.m_Out[1].m_TrajState = 3
    session.read_state_buffer.side_effect = lambda: snapshot(
        1, 29 if frozen else session.read_state_buffer.call_count, 0,
    )
    with pytest.raises(RobotOperationError, match=reason) as failure:
        robot.move_to_pose(ArmId.RIGHT, POSE, MotionMode.LINEAR)
    assert isinstance(failure.value.__cause__, TimeoutError)
    for field in ("右臂", "MoveL", "帧号", "m_TrajState=3", "low_speed_flag=0"):
        assert field in failure.value.detail
    assert clock.monotonic() == pytest.approx(deadline, abs=0.01)
    client.movel.assert_called_once()


@pytest.mark.parametrize("mode", [StopMode.QUICK, StopMode.EMERGENCY])
def test_stop_while_waiting_aborts_even_on_the_last_good_frame(device, mode):
    robot, client, session, clock = device

    def read():
        frame = session.read_state_buffer.call_count
        if frame == 3:
            robot.stop(mode)
        return snapshot(0, frame)

    session.read_state_buffer.side_effect = read
    with pytest.raises(RobotOperationError, match="停止|取消"):
        robot.move_to_pose(ArmId.LEFT, POSE, MotionMode.LINEAR)
    assert clock.monotonic() < 0.1
    client.movel.assert_called_once()


@pytest.mark.parametrize("result", [1, None, False, 2])
def test_sdk_interruption_or_unknown_result_does_not_become_success(device, result):
    robot, client, session, _ = device
    client.movel.return_value = result
    with pytest.raises(RobotOperationError, match="中断" if result == 1 else "返回"):
        robot.move_to_pose(ArmId.RIGHT, POSE, MotionMode.LINEAR)
    session.read_state_buffer.assert_not_called()
    client.movel.assert_called_once()


def test_fault_on_an_otherwise_stopped_frame_fails_immediately(device):
    robot, client, session, clock = device
    alarm = snapshot(1, 3)
    alarm["states"][1].update(cur_state=100, err_code=13)
    session.read_state_buffer.side_effect = [snapshot(1, 1), snapshot(1, 2), alarm]
    with pytest.raises(RobotOperationError, match="急停.*err_code=13"):
        robot.move_to_pose(ArmId.RIGHT, POSE, MotionMode.LINEAR)
    assert clock.monotonic() < 0.1
    client.movel.assert_called_once()


@pytest.mark.parametrize("missing", [False, True])
def test_rejection_captures_current_feedback_without_masking_sdk_error(device, caplog, missing):
    robot, client, session, _ = device
    rejection = RuntimeError("Controller rejected linear trajectory")
    client.movel.side_effect = rejection
    if missing:
        session.read_state_buffer.side_effect = RuntimeError("disconnected")
    else:
        session._dcss.m_Out[1].m_TrajState = 2
        session.read_state_buffer.return_value = snapshot(1, 71, 0)
    with pytest.raises(RobotOperationError, match="Controller rejected") as failure:
        robot.move_to_pose(ArmId.RIGHT, POSE, MotionMode.LINEAR)
    assert failure.value.__cause__ is rejection
    client.movel.assert_called_once()
    session.read_state_buffer.assert_called_once()
    assert "右臂" in caplog.text
    if not missing:
        for field in ("71", "m_TrajState=2", "low_speed_flag=0", "cur_state=1", "err_code=0"):
            assert field in caplog.text


def test_nonblocking_linear_and_joint_moves_do_not_wait(device):
    robot, client, session, _ = device
    robot.move_to_pose(ArmId.LEFT, POSE, MotionMode.LINEAR, MotionOptions(blocking=False))
    robot.move_to_pose(ArmId.RIGHT, POSE, MotionMode.JOINT)
    client.movel.assert_called_once()
    client.movej_p.assert_called_once()
    session.read_state_buffer.assert_not_called()


def test_movel_reports_while_blocked_without_competing_for_sdk_or_stopping(device, caplog):
    import logging
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from src.observability.logging_config import LoggingContextFilter, log_context

    robot, client, session, _ = device
    raw = snapshot(0, 510, low_speed=0)
    raw["outputs"][0].update(fb_joint_vel=[1.] * 7, fb_joint_cmd=[2.] * 7)
    session.get_sub_data_raw.return_value = raw
    session._dcss.m_Out[0].m_OutFrameSerial = 510
    session._dcss.m_Out[0].m_TrajState = 2
    session.read_state_buffer.side_effect = [snapshot(0, f) for f in (511, 512, 513)]
    peer_ready, release, warned = Event(), Event(), Event()

    class Probe(logging.Handler):
        def emit(self, record):
            if "订阅帧未刷新" in record.getMessage():
                warned.set()

    handler = Probe()
    handler.addFilter(LoggingContextFilter())
    root = logging.getLogger()
    root.addHandler(handler)

    def peer(**kwargs):
        peer_ready.set()
        assert release.wait(6)
        return 0

    def stalled(*args, **kwargs):
        with session._lock:
            assert warned.wait(3), "MoveL 没有在 SDK 阻塞期间告警"
            session.read_state_buffer.assert_not_called()
            client.quick_stop.assert_not_called()
        session._dcss.m_Out[0].m_TrajState = 0
        return 0

    client.movej.side_effect = lambda *args, **kwargs: peer()
    client.movel.side_effect = stalled
    try:
        with caplog.at_level("INFO"), ThreadPoolExecutor(max_workers=1) as pool:
            from src.devices.runtime.arm_models import JointVector

            future = pool.submit(robot.move_to_joints, ArmId.RIGHT, JointVector((0.,) * 7))
            try:
                assert peer_ready.wait(1)
                with log_context(run_id="left-stalled", operation="execution.run"):
                    robot.move_to_pose(ArmId.LEFT, POSE, MotionMode.LINEAR)
            finally:
                release.set()
            future.result(timeout=2)
    finally:
        root.removeHandler(handler)
    diagnostics = [r for r in caplog.records if "MoveL 诊断" in r.message]
    assert diagnostics and all(r.run_id == "left-stalled" for r in diagnostics)
    report = "\n".join(r.message for r in diagnostics)
    for field in ("帧号 510", "cur_state=1", "low_speed_flag=0", "SDK 锁忙", "fb_joint_vel",
                  "fb_joint_cmd", "实测关节角", "距终点", "姿态误差", "对侧右臂 MoveJ", "stalled"):
        assert field in report
    assert report.count("调用栈") == 1
    assert session.read_state_buffer.call_count == 3
    client.movel.assert_called_once()
    client.quick_stop.assert_not_called()


@pytest.mark.parametrize("motion", ["MoveJ", "MoveJ_P", "MoveL", "MoveL_nonblocking"])
def test_stop_during_diagnostic_registration_cancels_dispatch(device, monkeypatch, motion):
    from src.devices.robots.tianji.motion_diagnostics import MotionDiagnostics
    from src.devices.runtime.arm_models import JointVector

    robot, client, _, _ = device
    enter = MotionDiagnostics.__enter__

    def stop_on_enter(observer):
        result = enter(observer)
        robot.stop(StopMode.QUICK)
        return result

    monkeypatch.setattr(MotionDiagnostics, "__enter__", stop_on_enter)
    with pytest.raises(RobotOperationError, match="停止后"):
        if motion == "MoveJ":
            robot.move_to_joints(ArmId.LEFT, JointVector((0.,) * 7))
        else:
            mode = MotionMode.JOINT if motion == "MoveJ_P" else MotionMode.LINEAR
            opts = MotionOptions(blocking=motion != "MoveL_nonblocking")
            robot.move_to_pose(ArmId.LEFT, POSE, mode, opts)
    client.movej.assert_not_called()
    client.movej_p.assert_not_called()
    client.movel.assert_not_called()


@pytest.mark.parametrize("mode", ["no_motion", "early_stop", "at_goal", "bad_cache"])
def test_observer_reports_without_refreshing_or_replacing_sdk_feedback(
    mode, device, monkeypatch, caplog,
):
    from src.devices.robots.tianji import motion_diagnostics as diagnostics
    from tj_robot_proj import SE3

    _, _, session, _ = device
    now = 0.
    base = SE3.identity().matrix
    target = SE3.exp([0, 0, 0, 0, 0, .8705 if mode == "at_goal" else .9005])
    observer = diagnostics.MotionDiagnostics(session, "A", "MoveL")

    def advance(dt):
        nonlocal now
        now += dt
        return now > 4

    def read_cache():
        if mode == "bad_cache":
            raise ValueError("subscription unavailable")
        frame = round(now * 1000)
        session._dcss.m_Out[0].m_OutFrameSerial = frame
        raw = snapshot(0, frame)
        if mode == "early_stop" and now > .3:
            raw["outputs"][0]["fb_joint_pos"][0] = 1.
        return raw

    session.get_sub_data_raw.side_effect = read_cache
    monkeypatch.setattr(diagnostics, "monotonic", lambda: now)
    monkeypatch.setattr(observer._done, "wait", advance)
    with caplog.at_level("INFO"), observer:
        observer.stage("等待 SDK 返回")
        observer._observe_movel(base, target, .002)
    assert caplog.text.count("调用栈") == 1
    assert {
        "no_motion": "尚未观察到明显关节位移",
        "early_stop": "运动后关节无明显变化",
        "at_goal": "估算已到位但 SDK 未返回",
        "bad_cache": "未获得订阅反馈",
    }[mode] in caplog.text
    if mode != "bad_cache":
        assert "m_TrajState=0" in caplog.text
        assert "订阅帧未刷新" not in caplog.text
    session.read_state_buffer.assert_not_called()
    assert observer._done.is_set()


def test_watcher_start_failure_does_not_replace_sdk_result(device, monkeypatch, caplog):
    from src.devices.robots.tianji import motion_diagnostics as diagnostics

    robot, client, session, _ = device
    session.read_state_buffer.side_effect = [snapshot(0, i) for i in range(3)]
    monkeypatch.setattr(diagnostics.Thread, "start", Mock(side_effect=RuntimeError("no thread")))
    robot.move_to_pose(ArmId.LEFT, POSE, MotionMode.LINEAR)
    assert "诊断线程不可用" in caplog.text
    client.movel.assert_called_once()
    client.quick_stop.assert_not_called()
