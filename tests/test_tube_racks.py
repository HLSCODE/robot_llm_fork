from dataclasses import replace

import pytest

from src.application import create_application_services
from src.configuration.settings import ApplicationSettings
from src.configuration.data_paths import ApplicationDataPaths
from src.domain.models import ActionDefinition, ActionType, LoopBlock, SequenceItem
from src.domain.tube_rack import FourCornerRackGeometry
from src.persistence.tube_racks import TubeRacks


def test_station_choices_use_optional_display_names_without_inventory_or_teaching(tmp_path):
    racks = TubeRacks(tmp_path, lambda: (), simulation=True)
    assert racks.station_choices() == []
    catalog = tmp_path / "stations.toml"
    catalog.write_text(
        '[stations.left_rack]\narm="left"\nlabel="接收架"\n'
        '[stations.right_rack]\narm="right"\nlabel="接收架"\n'
        '[stations.spare]\narm="right"\n', encoding="utf8")
    assert racks.station_choices() == [
        ("left_rack", "接收架（左臂）"), ("right_rack", "接收架（右臂）"), ("spare", "spare（右臂）")]
    catalog.write_text(catalog.read_text(encoding="utf8") + 'label="接收架"\n', encoding="utf8")
    assert racks.station_choices()[1:] == [
        ("right_rack", "接收架（右臂） · right_rack"), ("spare", "接收架（右臂） · spare")]
    assert not racks.database.exists()


def test_legacy_pitch_catalog_is_rejected(tmp_path):
    racks = TubeRacks(tmp_path, lambda: (), simulation=True)
    (tmp_path / "stations.toml").write_text(
        "[specs.old]\nrows = 3\ncolumns = 4\nrow_pitch_mm = 15\ncolumn_pitch_mm = 15\n"
        "[stations.old]\narm = \"left\"\nspec = \"old\"\norigin_action = \"origin\"\n"
        "clearance_mm = 35\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="corner_actions"):
        racks.geometry("old")


def test_inventory_requires_confirmation_after_interruption(tmp_path):
    layout = FourCornerRackGeometry(
        "right", 2, 2,
        ((0, 0, 0, 0, 0, 0), (0, 0.02, 0, 0, 0, 0),
         (0.02, 0, 0, 0, 0, 0), (0.02, 0.02, 0, 0, 0, 0)),
        10,
    )
    racks = TubeRacks(tmp_path, lambda: (), simulation=True)
    racks.initialize("s", layout, {1})
    with racks.inventory_lease(), pytest.raises(ValueError, match="being used"):
        racks.initialize("s", layout, set(), replace=True)
    index, token = racks.reserve("s", layout, False)
    assert index == 1
    reopened = TubeRacks(tmp_path, lambda: (), simulation=True)
    with pytest.raises(ValueError, match="pending physical confirmation"):
        reopened.reserve("s", layout, True)
    reopened.initialize("s", layout, set(), replace=True)
    with pytest.raises(ValueError, match="invalid or expired"):
        racks.finish("s", index, token, False)
    changed = FourCornerRackGeometry(
        "right", 2, 2,
        ((0, 0, 0, 0, 0, 0), (0, 0.03, 0, 0, 0, 0),
         (0.02, 0, 0, 0, 0, 0), (0.02, 0.03, 0, 0, 0, 0)),
        10,
    )
    with pytest.raises(ValueError, match="calibration changed"):
        racks.reserve("s", changed, True)
    with pytest.raises(ValueError, match="has not been initialized"):
        TubeRacks(tmp_path, lambda: (), simulation=False).status("s")


def test_single_and_loop_share_profile_inventory(tmp_path):
    defaults = ApplicationSettings.defaults()
    settings = replace(defaults, data=replace(defaults.data, robot_data_dir=str(tmp_path)))
    profile = settings.robot_profile_id()
    app = create_application_services(settings, simulation=True)
    path = ApplicationDataPaths.from_settings(settings.data, profile).profile_root / "racks"
    racks = TubeRacks(path, app.composition.list_actions, simulation=True)
    path.mkdir(parents=True)
    (path / "stations.toml").write_text(
        "[specs.s]\nrows = 2\ncolumns = 2\n\n"
        "[stations.tube_rack]\narm = \"left\"\nspec = \"s\"\n"
        "clearance_mm = 30\ncorner_actions = [\"rack_a1\", \"rack_a2\", \"rack_b1\", \"rack_b2\"]\n",
        encoding="utf-8",
    )

    def sequence(direction):
        return [
            SequenceItem.from_definition(
                ActionDefinition(
                    stage,
                    stage,
                    ActionType.MOVE,
                    {
                        "目标": "阵列孔位",
                        "rack": "tube_rack",
                        "direction": direction,
                        "stage": stage,
                    },
                    profile,
                )
            )
            for stage in ["预留", "到孔上方", "下探", "抬升", "完成"]
        ]

    def run(entries):
        return app.execution.start_entries(entries, origin="test").wait(5)

    try:
        for name, pose in (
            ("rack_a1", (0.00, 0.00, 0, 0, 0, 0)),
            ("rack_a2", (0.00, 0.02, 0, 0, 0, 0)),
            ("rack_b1", (0.02, 0.00, 0, 0, 0, 0)),
            ("rack_b2", (0.02, 0.02, 0, 0, 0, 0)),
        ):
            app.composition.create_action(
                ActionDefinition(
                    name,
                    name,
                    ActionType.MOVE,
                    {"目标": "机械臂", "模式": "move_l", "臂": "左", "点位": list(pose)},
                    profile,
                ),
                origin="test",
            )
        layout = racks.geometry("tube_rack")
        racks.initialize("tube_rack", layout, set())
        for entries in (
            sequence("放管"),
            [LoopBlock("batch", sequence("放管"), 2)],
            sequence("取管"),
        ):
            snapshot = run(entries)
            assert snapshot.state.value == "succeeded", snapshot.error
        assert racks.status("tube_rack") == ("0101", None)
        assert run(sequence("取管")[:2]).state.value == "failed"
        assert racks.status("tube_rack")[1] == 1
        assert run(sequence("取管")).state.value == "failed"
    finally:
        app.devices.shutdown_all()


def test_four_corner_geometry_interpolates_measured_corners_without_pitch(tmp_path):
    actions = [
        ActionDefinition(
            name,
            name,
            ActionType.MOVE,
            {"目标": "机械臂", "臂": "左", "模式": "move_l", "点位": list(pose)},
        )
        for name, pose in (
            ("A1", (0.00, 0.00, 0.100, 0, 0, 0)),
            ("A8", (0.00, 0.070, 0.101, 0, 0, 0)),
            ("L1", (0.110, 0.002, 0.102, 0, 0, 0)),
            ("L8", (0.110, 0.072, 0.103, 0, 0, 0)),
        )
    ]
    racks = TubeRacks(tmp_path, lambda: actions, simulation=True)
    (racks.directory / "stations.toml").write_text(
        "[specs.s]\nrows=12\ncolumns=8\n"
            "[stations.r]\narm='left'\nspec='s'\nclearance_mm=35\n"
        "corner_actions=['A1','A8','L1','L8']\n",
        encoding="utf8",
    )
    geometry = racks.geometry("r")
    assert isinstance(geometry, FourCornerRackGeometry)
    assert geometry.pose(0, above=False) == pytest.approx(actions[0].parameters["点位"])
    assert geometry.pose(95, above=True) == pytest.approx(
        [0.110, 0.072, 0.138, 0, 0, 0], abs=1e-9
    )
    # The middle hole follows the measured quadrilateral rather than a pitch
    # configured independently from the four teaching points.
    assert geometry.pose(43, above=False)[:3] == pytest.approx(
        [0.050, 0.0309090909, 0.1013376623], abs=1e-9
    )


def test_four_corner_actions_convert_user_frame_to_device_frame(tmp_path):
    actions: list[ActionDefinition] = []
    racks = TubeRacks(tmp_path, lambda: actions, simulation=True)
    key = racks.frames.save("left", "rack frame", [[1, 2, 3], [2, 2, 3], [1, 3, 3]])
    actions = [
        ActionDefinition(
            name,
            name,
            ActionType.MOVE,
            {
                "目标": "机械臂",
                "臂": "左",
                "模式": "move_l",
                "点位": list(pose),
                "user_frame": key,
            },
        )
        for name, pose in (
            ("a1", (0.00, 0.00, 0.00, 0, 0, 0)),
            ("a2", (0.00, 0.02, 0.00, 0, 0, 0)),
            ("b1", (0.02, 0.00, 0.00, 0, 0, 0)),
            ("b2", (0.02, 0.02, 0.00, 0, 0, 0)),
        )
    ]
    racks.actions = lambda: actions
    (racks.directory / "stations.toml").write_text(
        "[specs.s]\nrows = 2\ncolumns = 2\n"
        "[stations.r]\narm = \"left\"\nspec = \"s\"\nclearance_mm = 30\n"
        "corner_actions = [\"a1\", \"a2\", \"b1\", \"b2\"]\n",
        encoding="utf-8",
    )
    geometry = racks.geometry("r")
    assert geometry.pose(0, above=False) == pytest.approx([1, 2, 3, 0, 0, 0])
    assert geometry.pose(3, above=True) == pytest.approx([1.02, 2.02, 3.03, 0, 0, 0])


def test_reserve_can_target_a_specific_hole_and_checks_inventory_state(tmp_path):
    layout = FourCornerRackGeometry(
        "left", 2, 2,
        ((0, 0, 0, 0, 0, 0), (0, 0.02, 0, 0, 0, 0),
         (0.02, 0, 0, 0, 0, 0), (0.02, 0.02, 0, 0, 0, 0)),
        10,
    )
    racks = TubeRacks(tmp_path, lambda: (), simulation=True)
    racks.initialize("s", layout, {1})
    index, token = racks.reserve("s", layout, False, requested_index=2)
    assert index == 1
    assert token
    racks.finish("s", index, token, False)
    with pytest.raises(ValueError, match="hole 1"):
        racks.reserve("s", layout, False, requested_index=1)
    with pytest.raises(ValueError, match="hole 3"):
        racks.reserve("s", layout, False, requested_index=3)


def test_four_corner_auto_reservation_follows_tianji_snake_order(tmp_path):
    layout = FourCornerRackGeometry(
        "left",
        2,
        3,
        ((0, 0, 0, 0, 0, 0), (0, 0.02, 0, 0, 0, 0),
         (0.02, 0, 0, 0, 0, 0), (0.02, 0.02, 0, 0, 0, 0)),
        10,
    )
    racks = TubeRacks(tmp_path, lambda: (), simulation=True)
    racks.initialize("s", layout, set())
    index, token = racks.reserve("s", layout, True)
    assert index == 0
    racks.finish("s", index, token, True)
    index, token = racks.reserve("s", layout, True)
    assert index == 1
    racks.finish("s", index, token, True)
    index, _token = racks.reserve("s", layout, True)
    assert index == 2
