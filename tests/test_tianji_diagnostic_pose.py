"""Offline MoveL diagnostics against precomputed SDK 0.2 FK reference poses."""

import pytest


@pytest.fixture
def describe():
    pytest.importorskip("tj_robot_proj")
    from src.devices.robots.tianji.diagnostic_pose import describe_pose

    return describe_pose


@pytest.mark.parametrize(("side", "joints", "pose"), [
    (
        1, (78.1346, 70.4961, -69.7839, -112.6731, 113.1506, -6.4886, 73.8982),
        (0.2599453067, 0.4407320112, 0.6986503535, -3.1386988105, -0.0313700514, 1.8597208480),
    ),
    (
        -1, (-91.2902, 74.3287, 84.1946, -112.5949, -100.3947, -16.093, -64.8163),
        (0.3161968770, -0.3557899134, 0.6654878446, 3.1381584376, -0.0142456028, -1.8584622234),
    ),
])
def test_world_end_pose_matches_native_model(describe, side, joints, pose):
    from tj_robot_proj import SE3, SO3

    base = [[1, 0, 0, 0], [0, 0, side, side * .1], [0, -side, 0, .6], [0, 0, 0, 1]]
    target = SE3(SO3.from_xyz_euler(*pose[3:]), pose[:3])
    text, reached = describe(base, joints, target, 1e-8)
    assert reached
    assert str(tuple(round(value, 6) for value in pose)) in text


def test_sdk_checks_each_component_of_relative_pose_log(describe):
    from tj_robot_proj import SE3

    base = SE3.identity().matrix
    # The zero pose is 870.5 mm above the base, with identity rotation.
    start = SE3.exp([0, 0, 0, 0, 0, .8705])
    target = start @ SE3.exp([0, 0, .001, .0015, .0015, 0])
    text, reached = describe(base, [0] * 7, target, .002)
    assert reached
    assert "距终点 2.1213 mm" in text and "姿态误差 0.0573°" in text
    assert not describe(base, [0] * 7, target, .0014)[1]
    rotated = start @ SE3.exp([0, 0, .003, 0, 0, 0])
    assert not describe(base, [0] * 7, rotated, .002)[1]


@pytest.mark.parametrize("joints", [[0] * 6, [0] * 8, [0] * 6 + [float("nan")]])
def test_invalid_joint_feedback_cannot_estimate_pose(describe, joints):
    from tj_robot_proj import SE3

    with pytest.raises(ValueError):
        describe(SE3.identity().matrix, joints, SE3.identity(), .002)
