"""Offline tests. No controller is connected, and no installation data is required."""

import ctypes
from dataclasses import replace
from unittest.mock import ANY, MagicMock, Mock

import pytest

from src.domain.tube_rack import FourCornerRackGeometry, RackJointCalibration
from src.devices.robots.tianji.provider import TIANJI_PROVIDER

np = pytest.importorskip("numpy")
from src.devices.robots.tianji.rack_motion import RackPlanner  # noqa: E402


class Kinematics:
    """Redundant test arm. J7 changes posture without changing the end pose."""

    def __init__(self):
        self.calls = []
        self.released = []
        self.corrupt = None

    def fk(self, joints):
        m = np.eye(4)
        m[:3, 3] = joints[:3]
        return m.tolist()

    def ik(self, matrix, seed):
        return [*np.array(matrix)[:3, 3], *seed[3:]]

    def plan_linear_keep_j(self, start, end, vel, acc, freq_hz):
        self.calls.append((start, end, vel, acc, freq_hz))
        qs = np.linspace(start, end, 201)
        # Simulate a lateral planning error on long traverses.
        if abs(end[0] - start[0]) > 55:
            qs[100, 1] += 1.5
        if self.corrupt:
            self.corrupt(qs)
        return qs.tolist(), len(self.calls)

    def destroy_point_set(self, ptr):
        self.released.append(ptr)


ENTRY = (0.0, 0.0, 90.0, 0.0, 0.0, 0.0, 5.0)
CORNERS = ((0.0, 1.0, 10.0), (80.0, 1.0, 10.0), (0.0, 31.0, 10.0), (80.0, 31.0, 10.0))
GEOMETRY = FourCornerRackGeometry(
    "left",
    3,
    3,
    tuple((x / 1000, (y - 1) / 1000, z / 1000, 0.0, 0.0, 0.0) for x, y, z in CORNERS),
    60.0,
)
CAL = RackJointCalibration(
    tuple((*p, 0.0, 0.0, 0.0, i * 10.0) for i, p in enumerate(CORNERS)),
    -1.0,
    max_velocity_percent=10,
    controller_acceleration_percent=3,
    entry_joints_deg=ENTRY,
)


def planner(kin):
    return RackPlanner(kin, np.eye(4), [(-180, 180, 500, 50000)] * 7)


def test_profile_calibration_preserves_inventory_and_validates_left_entry(tmp_path):
    from src.domain.models import ActionDefinition, ActionType
    from src.persistence.tube_racks import TubeRacks

    actions = [
        ActionDefinition(
            str(i),
            str(i),
            ActionType.MOVE,
            {"模式": "move_l", "臂": "左", "点位": list(pose)},
        )
        for i, pose in enumerate(GEOMETRY.corners)
    ]
    catalog = tmp_path / "stations.toml"
    content = """[specs.s]
rows = 3
columns = 3
[stations.test]
spec = "s"
arm = "left"
corner_actions = ["0", "1", "2", "3"]
clearance_mm = 60
"""
    catalog.write_text(content, encoding="utf-8")
    racks = TubeRacks(tmp_path, lambda: actions, simulation=False)
    original, empty = racks.station("test")
    assert original == GEOMETRY and empty is None
    racks.initialize("test", original, {8})
    before = racks.snapshot("test")
    content += f"""[stations.test.keep_ja]
corner_joints_deg = {[list(q) for q in CAL.corner_joints_deg]}
world_y_offset_mm = -1
max_velocity_percent = 10
controller_acceleration_percent = 3
"""
    catalog.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match="entry_joints_deg"):
        racks.station("test")
    catalog.write_text(content + f"entry_joints_deg = {list(ENTRY)}\n", encoding="utf-8")
    assert racks.station("test") == (GEOMETRY, CAL)
    assert before.matches_layout(racks.geometry("test"))
    assert before == racks.snapshot("test")


@pytest.mark.parametrize(("arm", "clearance", "top"), [
    ("left", 60.0, 120.0),
    ("right", 55.86, 115.86),
])
def test_extra_pick_lift_only_changes_the_prechecked_exit(arm, clearance, top):
    rack = replace(GEOMETRY, arm=arm, clearance_mm=clearance)
    cal = CAL if arm == "left" else replace(CAL, entry_joints_deg=())
    planner_ = planner(Kinematics())
    original = planner_.plan(rack, cal, 4, ENTRY, 5)
    extended = replace(rack, pick_extra_lift_mm=50.0)
    assert planner_.plan(extended, cal, 4, ENTRY, 5, picking=False) == original
    assert planner_.plan(rack, cal, 4, ENTRY, 5, picking=True) == original
    pick = planner_.plan(extended, cal, 4, ENTRY, 5, picking=True)
    assert pick.approach == original.approach
    assert pick.lower == original.lower
    assert pick.lift.start_deg == pick.lower.end_deg
    assert pick.lift.end_deg[:3] == pytest.approx((40.0, 15.0, top))
    assert pick.lift.points_deg[-1] == pick.lift.end_deg


def test_pick_lift_retries_unreachable_seed_without_changing_the_goal():
    class RestrictedWrist(Kinematics):
        def ik(self, matrix, seed):
            if matrix[2][3] > 100 and seed[-1] == 0:
                return None
            return super().ik(matrix, seed)

    rack = replace(GEOMETRY, pick_extra_lift_mm=50.0)
    plan = planner(RestrictedWrist()).plan(rack, CAL, 0, ENTRY, 5, picking=True)
    assert plan.lift.start_deg == plan.lower.end_deg
    assert plan.lift.end_deg[:3] == pytest.approx((0, 0, 120))


@pytest.mark.parametrize("bad_lift", ["unreachable", "deviation"])
def test_extended_lift_fails_closed_before_dispatch(bad_lift):
    class BadLift(Kinematics):
        def ik(self, matrix, seed):
            if bad_lift == "unreachable" and matrix[2][3] > 100:
                return None
            return super().ik(matrix, seed)

    def corrupt(qs):
        if qs[-1, 2] > 100:
            qs[100, 0] += 2

    kin = BadLift()
    kin.corrupt = corrupt
    rack = replace(GEOMETRY, pick_extra_lift_mm=50.0)
    with pytest.raises(ValueError, match="逆解" if bad_lift == "unreachable" else "侧偏"):
        planner(kin).plan(rack, CAL, 0, ENTRY, 5, picking=True)
    assert len(kin.released) == len(kin.calls)


@pytest.mark.parametrize("fault", ["rate", "deviation"])
def test_extended_pick_refines_failed_level_approach_only(fault):
    # This 15 mm traverse is shorter than the normal long-traverse split threshold.
    kin = Kinematics()

    def corrupt(qs):
        if abs(qs[-1, 1] - qs[0, 1]) > 2:
            if fault == "rate":
                qs[100, 6] += 10
            else:
                qs[100, 0] += 1.5

    kin.corrupt = corrupt
    rack = replace(GEOMETRY, pick_extra_lift_mm=50.0)
    motion = planner(kin)
    with pytest.raises(ValueError, match="加速度|侧偏"):
        motion.plan(rack, CAL, 3, ENTRY, 5, picking=False)
    with pytest.raises(ValueError, match="加速度|侧偏"):
        motion.plan(GEOMETRY, CAL, 3, ENTRY, 5, picking=True)
    pick = motion.plan(rack, CAL, 3, ENTRY, 5, picking=True)
    assert pick.approach[0].start_deg == ENTRY
    for prev, following in zip(pick.approach, (*pick.approach[1:], pick.lower), strict=True):
        assert prev.end_deg == following.start_deg
        assert prev.peak_mm <= 1
    assert all(s.end_deg[2] == 90 for s in pick.approach[:-1])
    assert pick.lower.start_deg[:3] == pytest.approx((0, 15, 70))
    assert pick.lift.end_deg[:3] == pytest.approx((0, 15, 120))
    assert len(kin.calls) == len(kin.released)


def test_pick_preflight_rejects_persistent_traverse_error_and_corrupt_samples():
    kin = Kinematics()
    rack = replace(GEOMETRY, pick_extra_lift_mm=50.0)
    kin.corrupt = lambda qs: qs.__setitem__((100, 0), 1.5)
    with pytest.raises(ValueError, match="侧偏"):
        planner(kin).plan(rack, CAL, 3, ENTRY, 5, picking=True)
    assert len(kin.calls) == len(kin.released) == 4
    kin.corrupt = lambda qs: qs.__setitem__((100, 0), float("nan"))
    with pytest.raises(ValueError, match="构型无效"):
        planner(kin).plan(rack, CAL, 3, ENTRY, 5, picking=True)
    assert len(kin.calls) == len(kin.released) == 5


@pytest.mark.parametrize("arm", ["left", "right"])
@pytest.mark.parametrize("picking", [True, False])
def test_smooth_approach_only_shortens_horizontal_segments_and_preserves_stops(arm, picking):
    motion = planner(Kinematics())
    rack = replace(GEOMETRY, arm=arm, pick_extra_lift_mm=50 if arm == "left" else 0)
    cal = replace(CAL, max_velocity_percent=25, entry_joints_deg=ENTRY if arm == "left" else ())
    start = ENTRY if arm == "left" else (-66, 0, 90, 0, 0, 0, 0)
    original = motion.plan(rack, cal, 8, start, 40, picking=picking)
    fast = motion.plan(rack, replace(cal, smooth_approach=True), 8, start, 40, picking=picking)
    assert fast.lower == original.lower and fast.lift == original.lift
    assert len(fast.approach) == len(original.approach)
    shortened = 0
    for before, after in zip(original.approach, fast.approach, strict=True):
        if before.start_deg[2] != before.end_deg[2]:
            assert after == before
            continue
        assert after.start_deg == before.start_deg and after.end_deg == before.end_deg
        assert after.points_deg[0] == before.points_deg[0]
        assert after.points_deg[-1] == before.points_deg[-1]
        assert after.velocity_percent == 25
        assert after.native_point_count == len(before.points_deg)
        assert 6 <= len(after.points_deg) < len(before.points_deg)
        q = np.array(after.points_deg)
        v = np.diff(q, axis=0, prepend=[after.start_deg]) * 100
        a = np.diff(v, axis=0, prepend=np.zeros((1, 7)), append=np.zeros((1, 7))) * 100
        assert np.max(np.abs(v) / motion.limits[:, 2]) <= 1
        assert np.max(np.abs(a) / motion.limits[:, 3]) <= 0.8
        tcp_speed = np.linalg.norm(v[:, :3], axis=1)
        assert tcp_speed.max() <= 112.5
        assert max(tcp_speed[1], tcp_speed[-1]) < 0.1 * tcp_speed.max()
        assert np.linalg.norm(a[:, :3], axis=1).max() <= 500
        shortened += 1
    assert shortened >= 2


def test_short_traverse_with_repeated_stop_samples_can_still_be_shortened():
    class ShortTraverse(Kinematics):
        def plan_linear_keep_j(self, start, end, vel, acc, freq_hz):
            if start[2] != end[2]:
                return super().plan_linear_keep_j(start, end, vel, acc, freq_hz)
            # The SDK can repeat the final sample. J7 stops abruptly while
            # the TCP slows down, so peak acceleration depends on sample timing.
            t = np.minimum(np.arange(77) / 73, 1.0)
            progress = np.where(t < 0.5, 2 * t**2, 1 - 2 * (1 - t)**2)
            q = start + progress[:, None] * np.subtract(end, start)
            q[:, 6] = start[6] + t * (end[6] - start[6])
            return q.tolist(), 1

    motion = planner(ShortTraverse())
    motion.limits[6, 3] = 685
    cal = replace(CAL, smooth_approach=True, max_velocity_percent=25)
    segment = motion.plan(GEOMETRY, cal, 3, ENTRY, 25).approach[0]
    assert segment.native_point_count == 77
    assert len(segment.points_deg) < 77
    j7 = np.array(segment.points_deg)[:, 6]
    acceleration = np.diff(j7, n=2, prepend=j7[0], append=j7[-1]) * 100**2
    assert np.max(np.abs(acceleration)) <= 0.8 * motion.limits[6, 3]


@pytest.mark.parametrize("failure", ["speed", "orientation", "bad_fk"])
def test_smoothing_falls_back_to_the_exact_checked_native_segment(failure):
    class Arm(Kinematics):
        def fk(self, joints):
            frame = np.array(super().fk(joints))
            # Only interpolated samples fall between native 0.075 mm steps.
            step = joints[1] / 0.075
            if joints[2] == 90 and abs(step - round(step)) > 1e-6:
                if failure == "orientation":
                    frame[:2, :2] = [[0, -1], [1, 0]]
                elif failure == "bad_fk":
                    frame[0, 3] = np.nan
            return frame

    motion = planner(Arm())
    speed = 1 if failure == "speed" else 10
    native = motion.plan(GEOMETRY, CAL, 3, ENTRY, speed)
    fast = motion.plan(GEOMETRY, replace(CAL, smooth_approach=True), 3, ENTRY, speed)
    assert fast == native


def test_keepja_high_traverse_split_and_whole_cycle_prechecked():
    kin = Kinematics()
    plan = planner(kin).plan(GEOMETRY, CAL, 8, ENTRY, 5)
    np.testing.assert_allclose(
        [s.end_deg[:3] for s in plan.approach],
        [(40.0, 15.0, 90.0), (80.0, 30.0, 90.0), (80.0, 30.0, 70.0)],
    )
    assert plan.lower.end_deg == (80.0, 30.0, 10.0, 0.0, 0.0, 0.0, 30.0)
    assert plan.lift.end_deg == plan.approach[-1].end_deg
    assert all(c[2:] == (25, 500, 100) for c in kin.calls)
    assert len(kin.calls) == len(kin.released) == 6
    assert planner(kin).plan(GEOMETRY, CAL, 4, ENTRY, 5).lower.end_deg[-1] == 15.0


def test_preflight_rejects_wrong_posture_low_start_and_changed_calibration():
    kin = Kinematics()
    for start in [(*ENTRY[:-1], 20.0), (20.0, 20.0, 2.0, 0.0, 0.0, 0.0, 0.0)]:
        with pytest.raises(ValueError):
            planner(kin).plan(GEOMETRY, CAL, 8, start, 5)
    with pytest.raises(ValueError, match="四角"):
        planner(kin).plan(GEOMETRY, replace(CAL, world_y_offset_mm=0), 8, ENTRY, 5)
    assert not kin.calls


def test_mismatches_identify_the_actual_corners_and_world_residuals_before_planning():
    kin = Kinematics()
    changed = list(GEOMETRY.corners)
    changed[1] = (0.08, -0.003, 0.014, 0.0, 0.0, 0.0)
    changed[2] = (0.0, 0.03, 0.01, 0.0, 0.0, np.pi / 180)
    with pytest.raises(ValueError, match="四角") as error:
        planner(kin).plan(replace(GEOMETRY, corners=tuple(changed)), CAL, 8, ENTRY, 5)
    message = str(error.value)
    assert "A3" in message and "C1" in message and "C3" not in message
    assert "5.000 mm" in message and "1.000°" in message
    assert "-3.000" in message and "世界 Y" in message and "-1 mm" in message
    assert not kin.calls


def test_rack_limits_can_only_reduce_the_requested_speed():
    kin = Kinematics()
    cal = replace(CAL, max_velocity_percent=3)
    for requested in (5, 1):
        plan = planner(kin).plan(GEOMETRY, cal, 4, ENTRY, requested)
        expected = min(requested, 3)
        assert plan.lower.velocity_percent == expected
        assert kin.calls[-1][2] == 5 * expected
    for invalid in (True, 1.5, 0, 101):
        with pytest.raises(ValueError):
            replace(cal, controller_acceleration_percent=invalid)
        with pytest.raises(ValueError):
            replace(cal, max_velocity_percent=invalid)


def test_rejects_bad_vertical_segment_before_any_submission():
    kin = Kinematics()

    def corrupt(qs):
        if qs[0, 2] > qs[-1, 2] and qs[-1, 2] == 10:
            qs[100, 0] += 2

    kin.corrupt = corrupt
    with pytest.raises(ValueError, match="侧偏"):
        planner(kin).plan(GEOMETRY, CAL, 8, ENTRY, 5)
    assert len(kin.released) == len(kin.calls)


@pytest.mark.parametrize("smooth", [False, True])
def test_malformed_keepja_plan_is_destroyed_and_never_retried_as_movla(smooth):
    kin = Kinematics()
    kin.corrupt = lambda qs: qs.__setitem__((0, 6), float("nan"))
    with pytest.raises(ValueError):
        planner(kin).plan(GEOMETRY, replace(CAL, smooth_approach=smooth), 8, ENTRY, 5)
    assert kin.released == [1]


def test_excess_joint_rate_replans_by_halving_acceleration():
    kin = Kinematics()
    kin.corrupt = lambda qs: qs.__setitem__((50, 6), 25.0) if kin.calls[-1][3] > 125 else None
    planner(kin).plan(GEOMETRY, CAL, 4, ENTRY, 5)
    assert [c[3] for c in kin.calls[:3]] == [500, 250, 125]
    assert len(kin.calls) == len(kin.released)


def test_rack_handler_reuses_preflight_and_never_falls_back_to_pose_calls():
    from src.execution.handlers.rack import RackHandler
    from src.devices.runtime.contracts import RackMotion
    from contextlib import nullcontext

    racks = Mock(simulation=False)
    racks.station.return_value = GEOMETRY, CAL
    racks.reserve.return_value = (8, "token")
    racks.inventory_lease.return_value = nullcontext()
    robot = Mock()
    robot.move_to_pose = Mock()
    robot.check_rack_feedback = Mock()
    robot.prepare_rack_motion = Mock()
    assert isinstance(robot, RackMotion)
    runtime = Mock()
    runtime.require.return_value = robot
    runtime.get_if_ready.return_value = None
    runtime.snapshot.return_value.capabilities = TIANJI_PROVIDER.capabilities
    context = Mock(stop_requested=False)
    context.invoke.side_effect = lambda op, fn: fn()
    context.success.return_value = "ok"
    context.failure.return_value = "fail"
    handler = RackHandler(runtime, racks, 5)

    def step(stage):
        return handler({"rack": "s", "direction": "取管", "stage": stage}, context)

    assert step("预留") == "ok"
    runtime.require.assert_not_called()
    for stage in ("到孔上方", "下探", "抬升", "完成"):
        assert step(stage) == "ok"
    robot.prepare_rack_motion.assert_called_once_with(
        GEOMETRY, CAL, 8, 5, picking=True, stop_requested=ANY,
    )
    run = robot.prepare_rack_motion.return_value
    assert [call.args[0] for call in run.call_args_list] == ["到孔上方", "下探", "抬升"]
    racks.finish.assert_called_once()
    robot.move_to_pose.assert_not_called()
    racks.station.return_value = GEOMETRY, None
    assert step("预留") == "fail"
    assert racks.reserve.call_count == 1
    robot.move_to_pose.assert_not_called()
    handler.end_run()


@pytest.mark.parametrize("change", ["device", "calibration"])
def test_handler_rejects_changes_while_the_hole_is_reserved(change):
    from contextlib import nullcontext
    from src.execution.handlers.rack import RackHandler

    racks = Mock(simulation=False)
    racks.station.return_value = GEOMETRY, CAL
    racks.reserve.return_value = (8, "token")
    racks.inventory_lease.return_value = nullcontext()
    robot = Mock(prepare_rack_motion=Mock(), check_rack_feedback=Mock())
    runtime = Mock()
    runtime.require.return_value = robot
    runtime.get_if_ready.return_value = robot
    runtime.snapshot.return_value.capabilities = TIANJI_PROVIDER.capabilities
    context = Mock(stop_requested=False)
    context.invoke.side_effect = lambda op, fn: fn()
    context.success.return_value = "ok"
    context.failure.return_value = "fail"
    handler = RackHandler(runtime, racks, 5)

    def step(stage):
        return handler({"rack": "s", "direction": "取管", "stage": stage}, context)

    try:
        assert step("预留") == "ok"
        assert step("到孔上方") == "ok"
        if change == "device":
            runtime.require.return_value = Mock(
                prepare_rack_motion=Mock(), check_rack_feedback=Mock()
            )
        else:
            racks.station.return_value = GEOMETRY, replace(CAL, controller_acceleration_percent=1)
        assert step("下探") == "fail"
        assert robot.prepare_rack_motion.return_value.call_count == 1
        racks.finish.assert_not_called()
    finally:
        handler.end_run()


@pytest.mark.parametrize("picking", [True, False])
@pytest.mark.parametrize(("height", "speed"), [(90, 5), (90, 25), (70, 25)])
def test_right_entry_refines_excess_rotation_without_extra_lift(picking, height, speed):
    class Wrist(Kinematics):
        def fk(self, joints):
            frame = np.array(super().fk(joints))
            angle = np.deg2rad(joints[3])
            c, s = np.cos(angle), np.sin(angle)
            frame[:2, :2] = [[c, -s], [s, c]]
            return frame

    def drift(qs):
        # Splitting once leaves 33 mm segments with excessive wrist rotation.
        if abs(qs[-1, 0] - qs[0, 0]) > 20:
            qs[100, 3] = 1.2

    kin = Wrist()
    kin.corrupt = drift
    rack = replace(GEOMETRY, arm="right")
    cal = replace(CAL, entry_joints_deg=(), max_velocity_percent=speed)
    start = (-66.0, 0.0, float(height), 0.0, 0.0, 0.0, 0.0)
    plan = planner(kin).plan(rack, cal, 0, start, 40, picking=picking)
    np.testing.assert_allclose(
        [s.end_deg[:3] for s in plan.approach[:4]],
        [(x, 0, height) for x in (-49.5, -33, -16.5, 0)],
    )
    previous = start
    for segment in (*plan.approach, plan.lower, plan.lift):
        assert segment.start_deg == previous
        assert segment.velocity_percent == speed
        assert segment.peak_mm <= 1 and segment.peak_deg <= 1
        previous = segment.end_deg
    assert plan.lower.end_deg[:3] == pytest.approx((0, 0, 10))
    assert plan.lift.end_deg[:3] == pytest.approx((0, 0, 70))
    assert len(kin.calls) == len(kin.released)


def test_right_entry_keeps_valid_lines_and_rejects_persistent_drift():
    kin = Kinematics()
    rack = replace(GEOMETRY, arm="right")
    cal = replace(CAL, entry_joints_deg=(), max_velocity_percent=25)
    start = (-30.0, 0.0, 90.0, 0.0, 0.0, 0.0, 0.0)
    motion = planner(kin)
    plan = motion.plan(rack, cal, 0, start, 40)
    np.testing.assert_allclose([s.end_deg[:3] for s in plan.approach], [(0, 0, 90), (0, 0, 70)])
    kin.corrupt = lambda qs: qs.__setitem__((100, 1), 1.5)
    with pytest.raises(ValueError, match="侧偏"):
        motion.plan(rack, cal, 0, start, 40)
    assert len(kin.calls) == len(kin.released)


def test_right_direct_hole_uses_high_traverse_before_descent():
    # The right rack can request a non-adjacent hole at a different height.
    kin = Kinematics()
    corners = (*GEOMETRY.corners[:3], (0.08, 0.03, 0.005, 0.0, 0.0, 0.0))
    geo = replace(GEOMETRY, arm="right", corners=corners)
    calib = replace(
        CAL,
        corner_joints_deg=(*CAL.corner_joints_deg[:3], (80.0, 31.0, 5.0, 0.0, 0.0, 0.0, 30.0)),
        entry_joints_deg=(),
    )
    plan = planner(kin).plan(geo, calib, 8, (0, 0, 70, 0, 0, 0, 0), 5)
    np.testing.assert_allclose([step.end_deg[2] for step in plan.approach], [70, 70, 65])


def fake_session(arm_key="A"):
    from contextlib import nullcontext
    from threading import Event, Lock
    from src.devices.robots.tianji.rack_execution import RackExecutor

    kin = Kinematics()
    kin.create_point_set_from_data = Mock(return_value=901)
    client = Mock()
    session = client._session
    session.kinematics = kin
    session._lock = Lock()
    session._dcss.m_Out = [Mock(m_TrajState=0), Mock(m_TrajState=0)]
    session.closed = False
    session.connected = session.initialised = True
    cancel = Event()
    client._button_monitor_thread.motion_guard.return_value = nullcontext(cancel)
    arm = Mock(value=arm_key)
    control = RackExecutor(client, arm, planner(kin))
    return control, session, cancel


def sample(frame, q, stopped=True):
    return {
        "states": [{"cur_state": 1, "err_code": 0}],
        "outputs": [
            {
                "frame_serial": frame,
                "fb_joint_pos": list(q),
                "tip_di": [0],
                "low_speed_flag": [int(stopped)],
            }
        ],
    }


def dual_sample(frame):
    left = sample(frame, ENTRY)
    right = sample(frame, (5.0, 3.0, 25.0, 0.0, 0.0, 0.0, 42.1234))
    return {key: left[key] + right[key] for key in ("states", "outputs")}


@pytest.fixture
def teaching_device(monkeypatch, tmp_path):
    from src.devices.robots.tianji.adapter import TianjiRobotAdapter
    from src.devices.robots.tianji.driver import TianjiRobotDriver
    from src.devices.runtime.arm_models import MotionOptions

    sdk = pytest.importorskip("tj_robot_proj")
    control, session, _ = fake_session("B")
    client = control.client
    client.movel.return_value = 0
    client.closed = False
    client.connected = True
    data = client.get_arm_data.return_value
    data.T_end_ref_world.translation = [0.0] * 3
    data.T_end_ref_world.rotation.xyz_euler = [0.0] * 3
    data.joints_pos.pos_deg = ENTRY
    data.joints_vel.vel_deg_s = [0.0] * 7
    data.button_pressed = False
    monkeypatch.setattr(sdk, "RobotClient", lambda config: client)
    driver = TianjiRobotDriver(
        "127.0.0.1", subscription_interval_seconds=0.01,
        left_base_transform=np.eye(4), right_base_transform=np.eye(4),
        left_tool_transform=np.eye(4), right_tool_transform=np.eye(4),
        joint_limits_rad=((-3.14, 3.14),) * 7, trajectory_directory=tmp_path,
    )
    try:
        yield TianjiRobotAdapter(driver, default_motion=MotionOptions()), client, session
    finally:
        driver.close()


@pytest.mark.parametrize(("side", "peer_mode", "expected_joints"), [
    ("右", 1, (5.0, 3.0, 25.0, 0.0, 0.0, 0.0, 42.1234)),
    ("左", 0, ENTRY),
    ("右", 0, (5.0, 3.0, 25.0, 0.0, 0.0, 0.0, 42.1234)),
])
def test_teaching_exit_preserves_position_mode_for_corner_capture(
    teaching_device, side, peer_mode, expected_joints,
):
    from src.application.services import RobotQueryService
    from src.application.teaching import TeachingService
    from src.devices import ResourceArbiter
    from src.devices.runtime.arm_models import ArmId

    robot, client, session = teaching_device
    runtime = Mock()
    runtime.get_if_ready.return_value = robot
    teaching = TeachingService(runtime, ResourceArbiter())
    arm = ArmId.parse(side)
    index = 0 if arm is ArmId.LEFT else 1

    def read():
        raw = dual_sample(session.read_state_buffer.call_count)
        raw["states"][1 - index]["cur_state"] = peer_mode
        # OnEMG can leave the taught arm disabled or latch an emergency.
        if client.quick_stop.called:
            if peer_mode == 0:
                raw["states"][index]["cur_state"] = 0
            else:
                raw["states"][index].update(cur_state=100, err_code=13)
        return raw

    session.read_state_buffer.side_effect = read
    teaching.begin(arm)
    teaching.step(joint=False, axis=1, amount=-1, speed=5)
    teaching.close(allow_idle_exit=True)
    point = RobotQueryService(runtime).read_rack_corner(side)
    assert point.pose.to_list() == pytest.approx([q / 1000 for q in expected_joints[:3]] + [0, 0, 0])
    assert point.joints.positions_deg == expected_joints
    client.quick_stop.assert_not_called()
    client.change_to_norm_mode.assert_not_called()
    assert not session.robot_backend.method_calls


@pytest.mark.parametrize("peer_mode", [1, 0])
@pytest.mark.parametrize("fault", [
    "stale", "moving", "trajectory", "button", "alarm", "mode", "mode_change", "active_idle",
    "peer_moving", "peer_alarm", "invalid_joints",
])
def test_tianji_exit_requires_two_fresh_stable_stopped_frames_for_both_arms(
    teaching_device, fault, peer_mode, caplog,
):
    from src.application.teaching import TeachingService
    from src.devices import ResourceArbiter
    from src.devices.runtime.arm_models import ArmId

    robot, client, session = teaching_device
    runtime = Mock()
    runtime.get_if_ready.return_value = robot
    teaching = TeachingService(runtime, ResourceArbiter())
    first, second = dual_sample(17), dual_sample(18)
    for raw in (first, second):
        raw["states"][0]["cur_state"] = peer_mode
    if fault == "stale":
        second["outputs"][0]["frame_serial"] = 17
    elif fault == "moving":
        first["outputs"][1]["low_speed_flag"] = [0]
    elif fault == "trajectory":
        session._dcss.m_Out[0].m_TrajState = 3
    elif fault == "button":
        second["outputs"][0]["tip_di"] = [1]
    elif fault == "alarm":
        second["states"][1]["err_code"] = 2
    elif fault == "mode":
        first["states"][0]["cur_state"] = 3
    elif fault == "mode_change":
        second["states"][0]["cur_state"] = 1 - peer_mode
    elif fault == "active_idle":
        first["states"][1]["cur_state"] = second["states"][1]["cur_state"] = 0
    elif fault == "peer_moving":
        second["outputs"][0]["low_speed_flag"] = [0]
    elif fault == "peer_alarm":
        first["states"][0]["err_code"] = 13
    elif fault == "invalid_joints":
        second["outputs"][0]["fb_joint_pos"][3] = float("nan")
    session.read_state_buffer.side_effect = lambda: (
        first if session.read_state_buffer.call_count == 1 else second
    )
    teaching.begin(ArmId.RIGHT)
    teaching.close(allow_idle_exit=True)
    assert [call.args[0].value for call in client.quick_stop.call_args_list] == ["A", "B"]
    client.change_to_norm_mode.assert_not_called()
    if fault == "peer_moving":
        for detail in ("左臂", f"cur_state={peer_mode}", "帧号 18", "low_speed_flag=0", "m_TrajState=0"):
            assert detail in caplog.text
    if fault == "stale":
        assert "反馈未刷新" in caplog.text
        assert "帧号 17" in caplog.text


@pytest.fixture
def feedback_clock(monkeypatch):
    from src.devices.robots.tianji import feedback, rack_execution, rack_speed

    clock = Mock()
    clock.monotonic.return_value = 0.0

    def advance(seconds):
        clock.monotonic.return_value += seconds

    clock.sleep.side_effect = advance
    monkeypatch.setattr(rack_execution, "time", clock)
    monkeypatch.setattr(feedback, "time", clock)
    monkeypatch.setattr(rack_speed, "monotonic", clock.monotonic)
    return clock


def test_stale_arm_feedback_prevents_reservation_without_initializing_or_moving(
    feedback_clock, caplog
):
    from src.devices.runtime.arm_models import ArmId
    from src.execution.control import ExecutionControl
    from src.execution.handler_api import ActionExecutionContext
    from src.execution.handlers.rack import RackHandler

    control, session, _ = fake_session()
    session.read_state_buffer.return_value = sample(45221, ENTRY)
    robot = Mock(prepare_rack_motion=Mock(), check_rack_feedback=Mock())
    robot.check_rack_feedback.side_effect = lambda arm: control.check_feedback()
    runtime = Mock()
    runtime.snapshot.return_value.capabilities = TIANJI_PROVIDER.capabilities
    runtime.get_if_ready.return_value = robot
    racks = Mock(simulation=False)
    racks.station.return_value = GEOMETRY, CAL
    handler = RackHandler(runtime, racks, 5)
    context = ActionExecutionContext("rack", ExecutionControl(), 5, Mock())
    result = handler({"rack": "test", "direction": "取管", "stage": "预留"}, context)
    assert not result.successful and result.error_category == "timeout"
    assert "反馈" in result.message and "网络" in result.message
    assert "45221" in caplog.text and "左臂" in caplog.text
    robot.check_rack_feedback.assert_called_once_with(ArmId.LEFT)
    runtime.require.assert_not_called()
    racks.inventory_lease.assert_not_called()
    racks.reserve.assert_not_called()
    session.robot_backend.set_vel_acc.assert_not_called()
    session.robot_backend.set_pln_cart.assert_not_called()
    assert handler.current is None


def test_start_requires_a_new_frame_from_the_selected_arm_even_if_the_other_arm_is_live(
    feedback_clock,
):
    control, session, _ = fake_session()
    frame = 4

    def read():
        nonlocal frame
        frame += 1
        raw = sample(45221, ENTRY)
        raw["outputs"].append(sample(frame, ENTRY)["outputs"][0])
        return raw

    session.read_state_buffer.side_effect = read
    with pytest.raises(TimeoutError, match="45221"):
        control.prepare(GEOMETRY, CAL, 4, 5)
    assert not session.kinematics.calls
    session.robot_backend.set_pln_cart.assert_not_called()


def test_preflight_logs_native_and_retimed_counts_only_for_smoothed_segments(
    feedback_clock, caplog,
):
    control, session, _ = fake_session()
    session.read_state_buffer.side_effect = lambda: sample(session.read_state_buffer.call_count, ENTRY)
    plan = control.planner.plan(GEOMETRY, CAL, 4, ENTRY, 5)
    first = plan.approach[0]
    retimed = replace(
        first,
        points_deg=tuple(map(tuple, np.linspace(first.start_deg, first.end_deg, 81))),
        acceleration=7,
        native_point_count=201,
    )
    control.planner.plan = Mock(return_value=replace(plan, approach=(retimed, *plan.approach[1:])))
    with caplog.at_level("INFO", logger="src.devices.robots.tianji.rack_execution"):
        control.prepare(GEOMETRY, CAL, 4, 5)
    approach = next(line for line in caplog.messages if "前置位高度对准" in line)
    assert "前置位高度对准 81 点" in approach
    assert "孔位 B2" in approach
    assert "平滑前 201 点" in approach and "原生规划加速度 7 mm/s²" in approach
    lower = next(line for line in caplog.messages if "下探" in line)
    assert "下探 201 点" in lower and "规划加速度 500 mm/s²" in lower
    assert "平滑前" not in lower


@pytest.mark.parametrize("arm, key, rows, columns", [
    ("left", "A", 12, 8),
    ("right", "B", 6, 4),
])
def test_preflight_uses_the_third_consecutive_stopped_frame_after_motion(
    feedback_clock, arm, key, rows, columns,
):
    control, session, _ = fake_session(key)
    geometry = replace(GEOMETRY, arm=arm, rows=rows, columns=columns)
    calibration = CAL if arm == "left" else replace(CAL, entry_joints_deg=())
    selected = 0 if arm == "left" else 1
    # A repeated frame must not count. Either moving flag breaks the streak.
    frames = iter([
        (1, 0, 0), (2, 0, 1), (2, 0, 1), (3, 0, 1), (4, 3, 1),
        (5, 0, 1), (6, 0, 1), (7, 0, 0), (8, 0, 1), (9, 0, 1), (10, 0, 1),
    ])

    def read():
        frame, trajectory, low_speed = next(frames)
        raw = dual_sample(frame)
        session._dcss.m_Out[selected].m_TrajState = trajectory
        raw["outputs"][selected].update(
            low_speed_flag=[low_speed], fb_joint_pos=[4 + frame / 1000, *ENTRY[1:]],
        )
        raw["outputs"][1 - selected]["low_speed_flag"] = [0]
        return raw

    session.read_state_buffer.side_effect = read
    plan = control.prepare(geometry, calibration, 0, 5)
    assert plan.approach[0].start_deg == (4.01, *ENTRY[1:])
    assert feedback_clock.monotonic() < 0.2
    assert not session.robot_backend.method_calls


@pytest.mark.parametrize("final_trajectory, streak", [(3, 0), (0, 1)])
def test_preflight_stop_deadline_reports_last_controller_flags_without_planning(
    feedback_clock, caplog, final_trajectory, streak,
):
    control, session, _ = fake_session("B")
    geometry = replace(GEOMETRY, arm="right", rows=6, columns=4)

    def read():
        now = feedback_clock.monotonic()
        # The frame freezes near the overall deadline. Do not start another 1 s wait.
        session._dcss.m_Out[1].m_TrajState = final_trajectory if now >= 1.6 else 1
        return dual_sample(12345 if now >= 1.6 else int(now * 1000))

    session.read_state_buffer.side_effect = read
    with pytest.raises(ValueError, match="试管架起点未停稳") as failure:
        control.prepare(geometry, CAL, 0, 5)
    assert feedback_clock.monotonic() == pytest.approx(2, abs=0.01)
    for detail in (
        "右臂", "第 1 孔", "2 秒", f"{streak}/3", "12345",
        f"m_TrajState={final_trajectory}", "low_speed_flag=1",
    ):
        assert detail in str(failure.value)
        assert detail in caplog.text
    assert not session.kinematics.calls
    assert not session.robot_backend.method_calls


def test_preflight_detects_feedback_loss_while_waiting_for_standstill(feedback_clock):
    from src.devices.runtime.arm_models import ArmFeedbackTimeout

    control, session, _ = fake_session()
    session.read_state_buffer.side_effect = lambda: (
        sample(41, ENTRY, False) if session.read_state_buffer.call_count == 1 else sample(42, ENTRY)
    )
    with pytest.raises(ArmFeedbackTimeout, match="42"):
        control.prepare(GEOMETRY, CAL, 4, 5)
    assert 1 <= feedback_clock.monotonic() < 1.1
    assert not session.kinematics.calls
    assert not session.robot_backend.method_calls


def test_preflight_aborts_immediately_on_alarm_while_settling(feedback_clock):
    control, session, _ = fake_session()
    alarm = sample(3, ENTRY)
    alarm["states"][0].update(cur_state=100, err_code=13)
    session.read_state_buffer.side_effect = [sample(1, ENTRY, False), sample(2, ENTRY), alarm]
    with pytest.raises(RuntimeError, match="急停"):
        control.prepare(GEOMETRY, CAL, 4, 5)
    assert feedback_clock.monotonic() < 0.1
    assert not session.kinematics.calls
    assert not session.robot_backend.method_calls


def test_cancelling_during_preflight_exits_before_planning_and_keeps_reservation(
    teaching_device, feedback_clock, tmp_path,
):
    from src.execution.control import ExecutionControl
    from src.execution.handler_api import ActionCancelledError, ActionExecutionContext
    from src.execution.handlers.rack import RackHandler
    from src.persistence.tube_racks import TubeRacks

    robot, _, session = teaching_device
    runtime = Mock()
    runtime.get_if_ready.return_value = runtime.require.return_value = robot
    runtime.snapshot.return_value.capabilities = TIANJI_PROVIDER.capabilities
    racks = TubeRacks(tmp_path, lambda: (), simulation=False)
    racks.station = Mock(return_value=(GEOMETRY, CAL))
    racks.initialize("test", GEOMETRY, {8})
    handler = RackHandler(runtime, racks, 5)
    context = ActionExecutionContext("rack", ExecutionControl(), 5, Mock())
    args = {"rack": "test", "direction": "取管", "hole": 9}

    def moving():
        if feedback_clock.monotonic() >= 0.05:
            context.control.cancel()
        return sample(session.read_state_buffer.call_count, ENTRY, False)

    session.read_state_buffer.side_effect = moving
    try:
        assert handler({**args, "stage": "预留"}, context).successful
        with pytest.raises(ActionCancelledError):
            handler({**args, "stage": "到孔上方"}, context)
    finally:
        handler.end_run()
    assert feedback_clock.monotonic() < 0.1
    assert not session.kinematics.calls
    assert not session.robot_backend.method_calls
    assert racks.status("test") == ("000000001", 8)


def test_driver_stop_interrupts_preflight_even_if_feedback_is_frozen(
    teaching_device, feedback_clock,
):
    from src.devices.runtime.models import StopMode

    robot, _, session = teaching_device

    def frozen():
        if session.read_state_buffer.call_count == 2:
            robot.stop(StopMode.QUICK)
        return sample(42, ENTRY, False)

    session.read_state_buffer.side_effect = frozen
    with pytest.raises(RuntimeError, match="停止|取消"):
        robot.prepare_rack_motion(GEOMETRY, CAL, 0, 5)
    assert feedback_clock.monotonic() < 0.1
    assert not session.kinematics.calls
    assert not session.robot_backend.method_calls


def test_stationary_feedback_accepts_wraparound_without_joint_motion():
    control, session, _ = fake_session()
    session.read_state_buffer.side_effect = [sample(i, ENTRY) for i in (999999, 999999, 0)]
    control.check_feedback()
    assert session.read_state_buffer.call_count == 3
    session.robot_backend.set_vel_acc.assert_not_called()


def test_rack_corner_pairs_world_pose_and_joints_from_one_new_stationary_frame(feedback_clock):
    control, session, _ = fake_session()
    control.planner.base[:3, 3] = [100.0, -200.0, 600.0]
    measured = (5.0, 3.0, 25.0, 0.0, 0.0, 0.0, 42.123456)
    session.read_state_buffer.side_effect = [sample(8, ENTRY), sample(9, measured)]
    pose, joints = control.read_corner()
    assert pose == pytest.approx([0.105, -0.197, 0.625, 0, 0, 0])
    assert joints == measured
    session.read_state_buffer.side_effect = [sample(10, ENTRY), sample(11, ENTRY, False)]
    with pytest.raises(ValueError, match="停稳"):
        control.read_corner()
    session.read_state_buffer.side_effect = None
    session.read_state_buffer.return_value = sample(12, ENTRY)
    with pytest.raises(TimeoutError):
        control.read_corner()
    assert not session.kinematics.calls
    session.robot_backend.set_pln_cart.assert_not_called()


@pytest.mark.parametrize(("mode", "error", "button", "reason"), [
    (100, 13, 0, "急停"),
    (1, 2, 0, "报警"),
    (3, 0, 1, "末端按钮"),
    (0, 0, 0, "下使能"),
])
def test_right_rack_corner_reports_the_specific_controller_blocker(
    feedback_clock, caplog, mode, error, button, reason,
):
    control, session, _ = fake_session("B")
    blocked = dual_sample(35)
    blocked["states"][1].update(cur_state=mode, err_code=error)
    blocked["outputs"][1]["tip_di"] = [button]
    session.read_state_buffer.side_effect = [dual_sample(34), blocked]
    with pytest.raises(RuntimeError) as failure:
        control.read_corner()
    for detail in ("右臂", reason, f"cur_state={mode}", f"err_code={error}", f"tip_di={button}"):
        assert detail in str(failure.value)
        assert detail in caplog.text
    if mode == 0:
        assert "位置模式" in str(failure.value)
    assert "35" in caplog.text
    assert not session.robot_backend.method_calls


def test_ready_robot_rejects_mismatched_teaching_before_reserving(tmp_path):
    from src.execution.control import ExecutionControl
    from src.execution.handler_api import ActionExecutionContext
    from src.execution.handlers.rack import RackHandler
    from src.persistence.tube_racks import TubeRacks

    control, session, _ = fake_session()
    session.read_state_buffer.side_effect = [sample(11, ENTRY), sample(12, ENTRY)]
    robot = Mock(check_rack_feedback=lambda arm: control.check_feedback(),
                 read_rack_corner=control.read_corner, prepare_rack_motion=control.prepare,
                 check_rack_calibration=control.planner.check_calibration)
    runtime = Mock()
    runtime.get_if_ready.return_value = robot
    runtime.snapshot.return_value.capabilities = TIANJI_PROVIDER.capabilities
    racks = TubeRacks(tmp_path, lambda: (), simulation=False)
    racks.station = Mock(return_value=(GEOMETRY, replace(CAL, world_y_offset_mm=0)))
    racks.initialize("test", GEOMETRY, {8})
    handler = RackHandler(runtime, racks, 5)
    context = ActionExecutionContext("rack", ExecutionControl(), 5, Mock())
    try:
        result = handler({"rack": "test", "direction": "取管", "stage": "预留"}, context)
        assert not result.successful and "A1" in result.message
        assert racks.status("test") == ("000000001", None)
        assert not session.kinematics.calls
    finally:
        handler.end_run()


def test_feedback_loss_after_reservation_leaves_the_hole_pending(tmp_path, feedback_clock):
    from src.execution.control import ExecutionControl
    from src.execution.handler_api import ActionExecutionContext
    from src.execution.handlers.rack import RackHandler
    from src.persistence.tube_racks import TubeRacks

    control, session, _ = fake_session()
    session.read_state_buffer.side_effect = [sample(11, ENTRY), sample(12, ENTRY)]
    robot = Mock()
    robot.check_rack_feedback = lambda arm: control.check_feedback()
    robot.prepare_rack_motion = control.prepare
    runtime = Mock()
    runtime.get_if_ready.return_value = runtime.require.return_value = robot
    runtime.snapshot.return_value.capabilities = TIANJI_PROVIDER.capabilities
    racks = TubeRacks(tmp_path, lambda: (), simulation=False)
    racks.station = Mock(return_value=(GEOMETRY, CAL))
    racks.initialize("test", GEOMETRY, {8})
    handler = RackHandler(runtime, racks, 5)
    context = ActionExecutionContext("rack", ExecutionControl(), 5, Mock())
    args = {"rack": "test", "direction": "取管", "hole": 9}
    try:
        assert handler({**args, "stage": "预留"}, context).successful
        session.read_state_buffer.side_effect = None
        session.read_state_buffer.return_value = sample(12, ENTRY)
        result = handler({**args, "stage": "到孔上方"}, context)
        assert result.error_category == "timeout"
        assert result.raw_error_code == "arm_feedback_timeout"
        session.robot_backend.set_pln_cart.assert_not_called()
    finally:
        handler.end_run()
    assert racks.status("test") == ("000000001", 8)


def test_frames_freezing_at_speed_ack_do_not_authorize_dispatch(feedback_clock, caplog):
    control, session, _ = fake_session()
    segment = planner(Kinematics()).plan(GEOMETRY, CAL, 4, ENTRY, 5).lower
    session.read_state_buffer.side_effect = lambda: sample(
        min(session.read_state_buffer.call_count, 4), segment.start_deg
    )
    with pytest.raises(TimeoutError, match="下发前"):
        control.execute(segment, lambda: False, CAL.controller_acceleration_percent)
    session.robot_backend.set_vel_acc.assert_called_once()
    session.robot_backend.set_pln_cart.assert_not_called()
    assert "速度设置已确认" in caplog.text and "速度设置失败" not in caplog.text
    assert session.kinematics.released == [901]


@pytest.mark.parametrize("failed", ["clear_set", "set_vel_acc", "send_cmd_wait_response"])
def test_native_speed_failure_identifies_stage_and_right_arm_feedback(failed, feedback_clock, caplog):
    control, session, _ = fake_session("B")
    segment = replace(planner(Kinematics()).plan(GEOMETRY, CAL, 4, ENTRY, 5).lower, velocity_percent=25)

    def read(frame):
        raw = dual_sample(frame)
        raw["outputs"][1]["fb_joint_pos"] = list(segment.start_deg)
        raw["inputs"] = [{"joint_vel_ratio": 99}, {
            "joint_vel_ratio": 10, "joint_acc_ratio": 4, "in_frame_serial": 12, "rt_in_switch": 0,
        }]
        return raw

    session.read_state_buffer.side_effect = [read(i) for i in range(3)]
    cached = read(1)
    cached["states"][1]["err_code"] = 42

    def subscription():
        assert not session._lock.locked()
        return cached

    session.get_sub_data_raw.side_effect = subscription
    backend = session.robot_backend
    stages = ["clear_set", "set_vel_acc", "send_cmd_wait_response"]
    for stage in stages:
        getattr(backend, stage).return_value = stage != failed
    with pytest.raises(RuntimeError, match="天机控制器未确认速度设置，未下发轨迹"):
        control.execute(segment, lambda: False, 3)
    message = next(line for line in caplog.messages if "速度设置失败" in line)
    for detail in (
        "右臂 KeepJA 下探", "速度 25%", "控制器加速度 3%", "等待上限 50 ms",
        f"失败步骤={failed}", f"{failed}=False", "耗时", "设置前帧号 2",
        "cur_state=1", "err_code=0", "m_TrajState=0", "low_speed_flag=1",
        "joint_vel_ratio=10", "joint_acc_ratio=4", "in_frame_serial=12", "rt_in_switch=0",
        "订阅缓存帧号 1", "err_code=42",
    ):
        assert detail in message
    assert "joint_vel_ratio=99" not in message
    for stage in stages[stages.index(failed) + 1:]:
        assert f"{stage}=未调用" in message
    assert [call[0] for call in backend.method_calls] == stages[:stages.index(failed) + 1]
    assert session.read_state_buffer.call_count == 3
    session.stop_planned_motion.assert_not_called()
    control.client.quick_stop.assert_not_called()
    assert session.kinematics.released == [901]


@pytest.mark.parametrize("rc", [-1, 0, 12, OSError("SDK send failed")])
def test_native_speed_raw_response_is_logged_without_resending(rc, feedback_clock, caplog):
    sdk = pytest.importorskip("tj_robot_proj.native.backend.robot_backend")
    control, session, _ = fake_session()
    segment = planner(Kinematics()).plan(GEOMETRY, CAL, 4, ENTRY, 5).lower
    frames = [sample(i, segment.start_deg) for i in range(5)]
    frames[3]["inputs"] = [{"joint_vel_ratio": 5, "joint_acc_ratio": 3}]
    session.read_state_buffer.side_effect = frames + [sample(i, segment.end_deg) for i in (5, 6)]
    session.get_sub_data_raw.side_effect = RuntimeError("no cache")
    # Use the installed 0.2 wrapper class with no native library or device.
    backend = session.robot_backend = sdk.RobotBackend.__new__(sdk.RobotBackend)
    backend.clear_set = Mock(return_value=True)
    backend.set_vel_acc = Mock(return_value=True)
    backend.set_pln_cart = Mock(return_value=True)
    backend._lib = MagicMock(spec=ctypes.CDLL)

    def respond(timeout):
        assert session._lock.locked()
        assert isinstance(timeout, ctypes.c_long) and timeout.value == 50
        if isinstance(rc, Exception):
            raise rc
        return rc

    send = backend._lib.__getitem__.return_value
    send.side_effect = respond
    backend._lib.OnSetSendWaitResponse = Mock(side_effect=respond)
    with caplog.at_level("INFO", logger="src.devices.robots.tianji.rack_execution"):
        if isinstance(rc, Exception):
            with pytest.raises(OSError, match="SDK send failed"):
                control.execute(segment, lambda: False, 3)
            assert "send_cmd_wait_response=异常" in caplog.text
            assert "OSError" in caplog.text
        elif rc <= 0:
            with pytest.raises(RuntimeError, match="未确认速度设置"):
                control.execute(segment, lambda: False, 3)
            assert "send_cmd_wait_response=False" in caplog.text
        else:
            control.execute(segment, lambda: False, 3)
            assert "send_cmd_wait_response=True" in caplog.text
            assert "确认后帧号 3" in caplog.text and "joint_vel_ratio=5" in caplog.text
            session.get_sub_data_raw.assert_not_called()
    if isinstance(rc, int):
        assert f"rc={rc}" in caplog.text
    if isinstance(rc, Exception) or rc <= 0:
        assert "失败步骤=send_cmd_wait_response" in caplog.text
        assert "订阅缓存不可用" in caplog.text
        backend.set_pln_cart.assert_not_called()
    else:
        backend.set_pln_cart.assert_called_once_with("A", 901)
    backend._lib.__getitem__.assert_called_once_with("OnSetSendWaitResponse")
    assert send.restype is ctypes.c_long
    send.assert_called_once()
    backend._lib.OnSetSendWaitResponse.assert_not_called()
    assert session.kinematics.released == [901]


@pytest.mark.parametrize("change", ["no-version", "new-version", "custom-wrapper", "no-symbol"])
def test_native_speed_uses_sdk_wrapper_when_raw_result_unavailable(change, monkeypatch, caplog):
    package = pytest.importorskip("tj_robot_proj")
    sdk = pytest.importorskip("tj_robot_proj.native.backend.robot_backend")
    control, session, _ = fake_session()
    segment = planner(Kinematics()).plan(GEOMETRY, CAL, 4, ENTRY, 5).lower
    session.read_state_buffer.side_effect = [sample(i, segment.start_deg) for i in range(3)]
    backend = session.robot_backend = sdk.RobotBackend.__new__(sdk.RobotBackend)
    backend.clear_set = Mock(return_value=True)
    backend.set_vel_acc = Mock(return_value=True)
    backend.set_pln_cart = Mock()
    backend._lib = MagicMock(spec=ctypes.CDLL)
    wrapper_call = backend._lib.OnSetSendWaitResponse = Mock(return_value=0)
    if change == "no-version":
        monkeypatch.delattr(package, "__version__")
    elif change == "new-version":
        monkeypatch.setattr(package, "__version__", "0.3.0")
    elif change == "custom-wrapper":
        wrapper_call = backend.send_cmd_wait_response = Mock(return_value=False)
    else:
        backend._lib.__getitem__.side_effect = AttributeError("symbol missing")
    with pytest.raises(RuntimeError, match="未确认速度设置"):
        control.execute(segment, lambda: False, 3)
    assert "send_cmd_wait_response=False" in caplog.text and "rc=不可用" in caplog.text
    wrapper_call.assert_called_once()
    backend._lib.__getitem__.return_value.assert_not_called()
    backend.set_pln_cart.assert_not_called()


def zero_speed_response(monkeypatch, arm="B"):
    from src.devices.robots.tianji import rack_speed

    control, session, cancel = fake_session(arm)
    segment = replace(planner(Kinematics()).plan(GEOMETRY, CAL, 4, ENTRY, 5).lower, velocity_percent=25)
    send = Mock(return_value=0)
    monkeypatch.setattr(rack_speed, "_native_wait", lambda backend, wrapper: send)

    def frame(serial, velocity=25, acceleration=3, *, end=False):
        raw = dual_sample(serial)
        raw["outputs"][control.index]["fb_joint_pos"] = list(
            segment.end_deg if end else segment.start_deg
        )
        # The other arm already has the target. RT_IN can stay at 9 with real-time input off.
        raw["inputs"] = [
            dict(joint_vel_ratio=25, joint_acc_ratio=3, rt_in_switch=0, in_frame_serial=9)
            for _ in range(2)
        ]
        raw["inputs"][control.index].update(joint_vel_ratio=velocity, joint_acc_ratio=acceleration)
        return raw

    return control, session, cancel, segment, send, frame


@pytest.mark.parametrize(("arm", "initial"), [("A", 999_995), ("B", 10)])
def test_zero_response_requires_two_new_matching_frames_then_dispatches_under_lock(
    arm, initial, monkeypatch, feedback_clock, caplog,
):
    control, session, _, segment, send, frame = zero_speed_response(monkeypatch, arm)
    serial = [(initial + i) % 1_000_000 for i in range(8)]
    session.read_state_buffer.side_effect = [
        frame(serial[0], 5, 100), frame(serial[1], 5, 100), frame(serial[2], 5, 100),
        frame(serial[2], 5, 100), frame(serial[3], 25, 100), frame(serial[4]), frame(serial[5]),
        frame(serial[6], end=True), frame(serial[7], end=True),
    ]

    def dispatch(key, ptr):
        assert session._lock.locked()
        assert session.read_state_buffer.call_count == 7
        return True

    session.robot_backend.set_pln_cart.side_effect = dispatch
    with caplog.at_level("INFO", logger="src.devices.robots.tianji.rack_execution"):
        control.execute(segment, lambda: False, 3)
    assert "rc=0" in caplog.text and "速度回显确认 2/2" in caplog.text
    assert f"起始帧号 {serial[5]}" in caplog.text and "速度设置失败" not in caplog.text
    send.assert_called_once()
    session.robot_backend.set_vel_acc.assert_called_once_with(arm, 25, 3)
    session.robot_backend.set_pln_cart.assert_called_once_with(arm, 901)
    session.get_sub_data_raw.assert_not_called()
    assert session.kinematics.released == [901]


@pytest.mark.parametrize(("arm", "echoes"), [
    ("B", [2, 2]), ("A", [3, 2, 2]), ("B", [2, 3, 3]),
])
def test_speed_echo_25_3_requires_two_identical_readings_and_keeps_command(
    arm, echoes, monkeypatch, feedback_clock, caplog,
):
    control, session, _, segment, send, frame = zero_speed_response(monkeypatch, arm)

    def read():
        n = session.read_state_buffer.call_count
        if n <= 4:
            return frame(min(73537 + n, 73540), 5, 100)
        acc = echoes[min(n - 5, len(echoes) - 1)]
        return frame(73540 + 10 * (n - 4), 25, acc, end=session.robot_backend.set_pln_cart.called)

    session.read_state_buffer.side_effect = read
    with caplog.at_level("INFO", logger="src.devices.robots.tianji.rack_execution"):
        control.execute(segment, lambda: False, 3)
    sent = next(line for line in caplog.messages if "已下发" in line)
    assert f"起始帧号 {73540 + 10 * len(echoes)}" in sent
    assert "速度回显确认 2/2" in sent and "rc=0" in sent
    assert ("兼容回显 25%/2%" in sent) == (echoes[-1] == 2)
    send.assert_called_once()
    session.robot_backend.set_vel_acc.assert_called_once_with(arm, 25, 3)
    session.robot_backend.set_pln_cart.assert_called_once_with(arm, 901)
    assert session.kinematics.released == [901]


@pytest.mark.parametrize(("command", "before", "echoes"), [
    ((25, 3), (5, 100), [(25, 2), (25, 3)]),
    ((25, 3), (5, 100), [(24, 2)]),
    ((25, 3), (5, 100), [(24, 3)]),
    ((25, 3), (5, 100), [(25, 1)]),
    ((25, 3), (25, 2), [(25, 2)]),
    ((25, 4), (5, 100), [(25, 2)]),
    ((24, 3), (5, 100), [(24, 2)]),
    ((24, 3), (5, 100), [(25, 2)]),
])
def test_compatible_speed_echo_rejects_unstable_stale_or_unrelated_pairs(
    command, before, echoes, monkeypatch, feedback_clock, caplog,
):
    control, session, _, segment, send, frame = zero_speed_response(monkeypatch)
    segment = replace(segment, velocity_percent=command[0])

    def read():
        n = session.read_state_buffer.call_count
        pair = before if n <= 4 else echoes[(n - 5) % len(echoes)]
        return frame(n, *pair)

    session.read_state_buffer.side_effect = read
    with pytest.raises(RuntimeError, match="未确认速度设置"):
        control.execute(segment, lambda: False, command[1])
    assert "速度设置失败" in caplog.text
    assert "速度回显确认 2/2" not in caplog.text
    send.assert_called_once()
    session.robot_backend.set_vel_acc.assert_called_once_with("B", *command)
    session.robot_backend.set_pln_cart.assert_not_called()
    assert session.kinematics.released == [901]


@pytest.mark.parametrize("fault", [
    "already-matched", "missing", "wrong-arm", "only-speed", "only-acceleration",
    "one-match", "repeated", "backwards", "reset", "switched", "expired", "slow-read",
])
def test_zero_response_never_uses_stale_incomplete_or_late_speed_echo(
    fault, monkeypatch, feedback_clock, caplog,
):
    control, session, _, segment, send, frame = zero_speed_response(monkeypatch)
    if fault == "expired":
        def delayed(timeout):
            feedback_clock.sleep(0.051)
            return 0
        send.side_effect = delayed

    def read():
        n = session.read_state_buffer.call_count
        if fault == "reset":
            return frame(800_000 + n, 5, 100) if n <= 4 else frame(1_000 + n)
        if n <= 4:
            return frame(n) if fault == "already-matched" else frame(n, 5, 100)
        if fault == "slow-read":
            feedback_clock.sleep(0.051)
        if fault == "wrong-arm":
            return frame(n, 5, 100)
        if fault == "only-speed":
            return frame(n, 25, 100)
        if fault == "only-acceleration":
            return frame(n, 5, 3)
        if fault == "one-match" and n > 5:
            return frame(n, 5, 100)
        if fault == "repeated":
            return frame(5)
        if fault == "backwards":
            return frame(5 if n == 5 else 4)
        raw = frame(n)
        if fault == "missing":
            del raw["inputs"][1]["joint_acc_ratio"]
        if fault == "switched":
            raw["inputs"][1]["rt_in_switch"] = 1
        return raw

    session.read_state_buffer.side_effect = read
    session.get_sub_data_raw.return_value = frame(88)
    with pytest.raises(RuntimeError, match="未确认速度设置"):
        control.execute(segment, lambda: False, 3)
    assert "速度设置失败" in caplog.text and "rc=0" in caplog.text
    send.assert_called_once()
    session.robot_backend.set_pln_cart.assert_not_called()
    session.stop_planned_motion.assert_not_called()
    assert session.kinematics.released == [901]
    assert feedback_clock.monotonic() < 0.1


def test_zero_response_does_not_block_on_peer_sdk_lock(monkeypatch, feedback_clock):
    control, session, _, segment, send, frame = zero_speed_response(monkeypatch)
    session.read_state_buffer.side_effect = [frame(n, 5, 100) for n in range(4)]
    advance = feedback_clock.sleep.side_effect
    original = session._lock
    busy = Mock()
    busy.acquire.return_value = False

    def hold_after_send(seconds):
        advance(seconds)
        if send.called:
            assert not original.locked()
            session._lock = busy

    feedback_clock.sleep.side_effect = hold_after_send
    with pytest.raises(RuntimeError, match="速度回显确认超时"):
        control.execute(segment, lambda: False, 3)
    busy.acquire.assert_called_with(blocking=False)
    assert feedback_clock.monotonic() < 0.07
    send.assert_called_once()
    session.robot_backend.set_pln_cart.assert_not_called()
    assert session.kinematics.released == [901]


def test_speed_echo_error_distinguishes_wrong_limits_from_no_new_frames(
    monkeypatch, feedback_clock, caplog,
):
    control, session, _, segment, send, frame = zero_speed_response(monkeypatch)

    def read():
        n = session.read_state_buffer.call_count
        return frame(n, 5, 100) if n <= 4 else frame(n, 25, 4)

    session.read_state_buffer.side_effect = read
    with pytest.raises(RuntimeError, match="请求速度 25%、加速度 3%，末次回显速度 25%、加速度 4%"):
        control.execute(segment, lambda: False, 3)
    assert "复核新帧 4" in caplog.text
    assert "速度回显确认 0/2" in caplog.text
    send.assert_called_once()
    session.robot_backend.set_pln_cart.assert_not_called()
    assert session.kinematics.released == [901]


@pytest.mark.parametrize(("fault", "error", "reason"), [
    ("cancel", RuntimeError, "取消"), ("alarm", RuntimeError, "报警"),
    ("button", RuntimeError, "按钮"), ("drift", ValueError, "偏离"), ("moving", ValueError, "未停稳"),
])
def test_zero_response_still_checks_stop_and_start_on_final_frame(
    fault, error, reason, monkeypatch, feedback_clock,
):
    control, session, cancel, segment, send, frame = zero_speed_response(monkeypatch)

    def read():
        n = session.read_state_buffer.call_count
        raw = frame(n, 5, 100) if n <= 4 else frame(n)
        if n == 6:
            if fault == "cancel":
                cancel.set()
            elif fault == "alarm":
                raw["states"][1]["err_code"] = 42
            elif fault == "button":
                raw["outputs"][1]["tip_di"] = [1]
            elif fault == "drift":
                raw["outputs"][1]["fb_joint_pos"][2] += 1
            else:
                raw["outputs"][1]["low_speed_flag"] = [0]
        return raw

    session.read_state_buffer.side_effect = read
    with pytest.raises(error, match=reason):
        control.execute(segment, lambda: False, 3)
    send.assert_called_once()
    session.robot_backend.set_pln_cart.assert_not_called()
    assert session.kinematics.released == [901]


def test_native_send_uses_frozen_samples_and_checks_measured_endpoint(caplog):
    control, session, _ = fake_session()
    segment = planner(Kinematics()).plan(GEOMETRY, CAL, 4, ENTRY, 5).lower
    session.read_state_buffer.side_effect = (
        [sample(i, segment.start_deg) for i in range(5)]
        + [sample(5, segment.points_deg[100], False)]
        + [sample(i, segment.end_deg) for i in range(6, 10)]
    )
    with caplog.at_level("INFO", logger="src.devices.robots.tianji.rack_execution"):
        control.execute(segment, lambda: False, CAL.controller_acceleration_percent)
    sent = next(line for line in caplog.messages if "已下发" in line)
    assert "左臂" in sent and "下探" in sent and "201 点" in sent and "帧号 4" in sent
    assert "预计 4.000 秒" in sent and "等待上限 9.000 秒" in sent
    assert "下发耗时" in sent
    assert "clear_set=True" in sent and "set_vel_acc=True" in sent
    assert "send_cmd_wait_response=True" in sent and "rc=不可用" in sent
    session.robot_backend.send_cmd_wait_response.assert_called_once_with(50)
    done = next(line for line in caplog.messages if "已停稳" in line)
    assert "左臂" in done and "帧号 7" in done and "等待耗时" in done
    assert session.read_state_buffer.call_count == 8
    session.kinematics.create_point_set_from_data.assert_called_once_with(
        [list(q) for q in segment.points_deg]
    )
    session.robot_backend.set_pln_cart.assert_called_once_with("A", 901)
    session.robot_backend.set_vel_acc.assert_called_once_with("A", 5, 3)
    assert session.kinematics.released == [901]
    session.send_linear_command.assert_not_called()
    session.stop_planned_motion.assert_not_called()


def test_changed_start_or_stop_never_sends():
    control, session, cancel = fake_session()
    segment = planner(Kinematics()).plan(GEOMETRY, CAL, 4, ENTRY, 5).lower
    session.read_state_buffer.side_effect = [sample(i, ENTRY) for i in range(5)]
    with pytest.raises(ValueError, match="起点"):
        control.execute(segment, lambda: False, CAL.controller_acceleration_percent)
    cancel.set()
    with pytest.raises(RuntimeError):
        control.execute(segment, lambda: True, CAL.controller_acceleration_percent)
    session.robot_backend.set_pln_cart.assert_not_called()


def test_dispatch_rejects_movement_after_preflight_without_waiting_for_settling(feedback_clock):
    control, session, _ = fake_session()
    segment = planner(Kinematics()).plan(GEOMETRY, CAL, 4, ENTRY, 5).lower
    session.read_state_buffer.side_effect = [
        sample(frame, segment.start_deg, stopped=frame > 1) for frame in range(1, 6)
    ]
    with pytest.raises(ValueError, match="起点未停稳"):
        control.execute(segment, lambda: False, CAL.controller_acceleration_percent)
    assert not session.robot_backend.method_calls


def test_bad_live_deviation_stops_and_releases_native_handle():
    control, session, _ = fake_session()
    segment = planner(Kinematics()).plan(GEOMETRY, CAL, 4, ENTRY, 5).lower
    session.read_state_buffer.side_effect = [sample(i, segment.start_deg) for i in range(5)] + [
        sample(5, ENTRY, False)
    ]
    with pytest.raises(RuntimeError, match="侧偏"):
        control.execute(segment, lambda: False, CAL.controller_acceleration_percent)
    session.stop_planned_motion.assert_called_once_with("A")
    assert session.kinematics.released == [901]


def test_uncertain_submission_stops_even_when_the_native_call_raises(caplog):
    control, session, _ = fake_session()
    segment = planner(Kinematics()).plan(GEOMETRY, CAL, 4, ENTRY, 5).lower
    session.read_state_buffer.side_effect = [sample(i, segment.start_deg) for i in range(5)]
    session.robot_backend.set_pln_cart.side_effect = RuntimeError("submission failed")
    with pytest.raises(RuntimeError, match="submission failed"):
        control.execute(segment, lambda: False, CAL.controller_acceleration_percent)
    assert "左臂 KeepJA 下探 下发异常" in caplog.text and "帧号 4" in caplog.text
    assert "速度设置已确认" in caplog.text
    session.stop_planned_motion.assert_called_once_with("A")
    control.client.quick_stop.assert_called_once_with(control.arm)
    assert session.kinematics.released == [901]


def test_keepja_timeout_logs_last_valid_progress_after_stopping(feedback_clock, caplog):
    control, session, _ = fake_session("B")
    segment = planner(Kinematics()).plan(GEOMETRY, CAL, 4, ENTRY, 5).lower
    midway = segment.points_deg[100]

    def read():
        count = session.read_state_buffer.call_count
        q = segment.start_deg if count <= 5 else midway
        session._dcss.m_Out[1].m_TrajState = 3 if count == 6 else 0
        right = sample(count, q, stopped=count != 6)
        right["outputs"][0].update(fb_joint_cmd=[1.5] * 7, fb_joint_vel=[0.0] * 7)
        return {
            key: left + right[key]
            for key, left in sample(1000, ENTRY).items()
        }

    def stop(_arm):
        assert "最后有效反馈" not in caplog.text
        feedback_clock.sleep(1.0)

    session.read_state_buffer.side_effect = read
    control.client.quick_stop.side_effect = stop
    with caplog.at_level("INFO", logger="src.devices.robots.tianji.rack_execution"):
        with pytest.raises(RuntimeError, match="下探 超时，未确认七轴到位并停稳"):
            control.execute(segment, lambda: False, CAL.controller_acceleration_percent)
    progress = [line for line in caplog.messages if "执行进度" in line]
    assert 8 <= len(progress) <= 19
    assert all("右臂" in line and "距终点 30.0000 mm" in line for line in progress)
    transition = [line for line in caplog.messages if "转为停稳但未到位" in line]
    assert len(transition) == 1 and "帧号 7，" in transition[0]
    failure = next(line for line in caplog.messages if "最后有效反馈" in line)
    for detail in (
        "右臂", "下探", "等待耗时 9.0", "停止处理 1.000 秒",
        f"帧号 {session.read_state_buffer.call_count}", "m_TrajState=0", "low_speed_flag=1",
        "连续到位 0/2", "距终点 30.0000 mm", "终点姿态误差 0.0000°",
        "最大关节误差 J3=30.0000°", "估计最近轨迹点 101/201", "实测关节角", "目标关节角",
        "fb_joint_cmd=(1.5,", "fb_joint_vel=(0.0,",
    ):
        assert detail in failure
    session.stop_planned_motion.assert_called_once_with("B")
    control.client.quick_stop.assert_called_once_with(control.arm)
    assert session.kinematics.released == [901]


def test_silent_feedback_after_dispatch_stops_and_does_not_accept_the_old_frame(feedback_clock, caplog):
    control, session, _ = fake_session()
    segment = planner(Kinematics()).plan(GEOMETRY, CAL, 4, ENTRY, 5).lower

    def read():
        count = session.read_state_buffer.call_count
        return sample(min(5, count), segment.start_deg if count <= 5 else segment.end_deg)

    session.read_state_buffer.side_effect = read
    with pytest.raises(TimeoutError, match="未刷新"):
        control.execute(segment, lambda: False, CAL.controller_acceleration_percent)
    assert "下发后未收到新帧" in caplog.text and "帧号 5" in caplog.text
    assert "估计最近轨迹点" not in caplog.text
    session.robot_backend.set_pln_cart.assert_called_once_with("A", 901)
    session.stop_planned_motion.assert_called_once_with("A")
    control.client.quick_stop.assert_called_once_with(control.arm)
    assert session.kinematics.released == [901]


def rack_driver(sdk):
    from src.devices.robots.tianji.driver import TianjiRobotDriver

    sdk.read_state.return_value = {"pose": [0.0] * 6, "joints": list(ENTRY)}
    return TianjiRobotDriver(
        "127.0.0.1",
        subscription_interval_seconds=0.01,
        left_base_transform=np.eye(4),
        right_base_transform=np.eye(4),
        left_tool_transform=np.eye(4),
        right_tool_transform=np.eye(4),
        joint_limits_rad=((-3.14, 3.14),) * 7,
        sdk_runtime=sdk,
    )


@pytest.mark.parametrize("simulation", [True, False])
@pytest.mark.parametrize(("direction", "end_z"), [("取管", 120.0), ("放管", 70.0)])
def test_handler_only_adds_extra_height_to_pick_lift(
    tmp_path, feedback_clock, simulation, direction, end_z,
):
    from src.devices.robots.tianji.adapter import TianjiRobotAdapter
    from src.devices.runtime.arm_models import ArmId, MotionOptions
    from src.devices.runtime.fakes import SimulatedRobotSystem
    from src.execution.control import ExecutionControl
    from src.execution.handler_api import ActionExecutionContext
    from src.execution.handlers.rack import RackHandler
    from src.persistence.tube_racks import TubeRacks

    geometry = replace(GEOMETRY, pick_extra_lift_mm=50.0)
    racks = TubeRacks(tmp_path, lambda: (), simulation=simulation)
    racks.station = Mock(return_value=(geometry, CAL))
    racks.initialize("rack", geometry, {8} if direction == "取管" else set())
    if simulation:
        robot = SimulatedRobotSystem()
    else:
        control, session, _ = fake_session()
        session.read_state_buffer.side_effect = lambda: sample(
            session.read_state_buffer.call_count, ENTRY,
        )
        control.execute = Mock()
        sdk = Mock()
        sdk.rack_executor.return_value = control
        robot = TianjiRobotAdapter(rack_driver(sdk), default_motion=MotionOptions())
    runtime = Mock()
    runtime.require.return_value = runtime.get_if_ready.return_value = robot
    runtime.snapshot.return_value.capabilities = TIANJI_PROVIDER.capabilities
    handler = RackHandler(runtime, racks, 5)
    context = ActionExecutionContext("rack", ExecutionControl(), 5, Mock())
    args = {"rack": "rack", "direction": direction, "hole": 9}
    try:
        assert handler({**args, "stage": "预留"}, context).successful
        for stage, z in [("到孔上方", 70.0), ("下探", 10.0), ("抬升", end_z)]:
            result = handler({**args, "stage": stage}, context)
            assert result.successful, result.message
            if simulation:
                xyz = np.array(robot.read_arm_state(ArmId.LEFT).pose.to_list()[:3]) * 1000
            else:
                xyz = control.execute.call_args.args[0].points_deg[-1][:3]
            np.testing.assert_allclose(xyz, (80.0, 30.0, z))
        assert handler({**args, "stage": "完成"}, context).successful
    finally:
        handler.end_run()
        robot.close()


def test_driver_dispatches_only_prechecked_points_and_invalidates_after_stop():
    from src.devices.robots.tianji.adapter import TianjiRobotAdapter
    from src.devices.runtime.arm_models import MotionOptions

    sdk = Mock()
    control = sdk.rack_executor.return_value
    plan = planner(Kinematics()).plan(GEOMETRY, CAL, 8, ENTRY, 5)
    control.prepare.return_value = plan
    driver = rack_driver(sdk)
    robot = TianjiRobotAdapter(driver, default_motion=MotionOptions())
    try:
        from src.devices.runtime.arm_models import ArmId

        robot.check_rack_feedback(ArmId.RIGHT)
        sdk.rack_executor.assert_called_once_with("B")
        control.check_feedback.assert_called_once_with()
        sdk.rack_executor.reset_mock()
        control.read_corner.return_value = ([0.1] * 6, ENTRY)
        sample = robot.read_rack_corner(ArmId.RIGHT)
        assert sample.arm == ArmId.RIGHT and sample.pose.to_list() == [0.1] * 6
        assert sample.joints.positions_deg == ENTRY
        sdk.rack_executor.assert_called_once_with("B")
        sdk.rack_executor.reset_mock()
        robot.check_rack_calibration(GEOMETRY, CAL)
        sdk.rack_executor.assert_called_once_with("A")
        control.planner.check_calibration.assert_called_once_with(GEOMETRY, CAL)
        control.execute.assert_not_called()
        sdk.rack_executor.reset_mock()
        run = robot.prepare_rack_motion(GEOMETRY, CAL, 8, 5)
        sdk.rack_executor.assert_called_once_with("A")
        run("到孔上方", None, lambda: None, lambda: False)
        assert [c.args[0] for c in control.execute.call_args_list] == list(plan.approach)
        assert all(c.args[2] == 3 for c in control.execute.call_args_list)
        driver.quick_stop("A")
        with pytest.raises(RuntimeError, match="失效"):
            run("下探", None, lambda: None, lambda: False)
        assert control.execute.call_count == len(plan.approach)
        sdk.move_linear.assert_not_called()
    finally:
        driver.close()
