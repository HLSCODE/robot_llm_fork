from dataclasses import replace
from pathlib import Path

import pytest

from src.application import create_application_services
from src.configuration.settings import ApplicationSettings
from src.configuration.data_paths import ApplicationDataPaths
from src.domain.models import ActionDefinition, ActionType, LoopBlock, SequenceItem
from src.domain.tube_rack import RackGeometry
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


def test_rack_geometry_uses_arm_base_and_preserves_rotation():
    layout = RackGeometry("left", 2, 3, 20, 10, (0, 0, 0.1, 1, 2, 3), 180, 90, 30)
    assert layout.pose(5, above=True) == pytest.approx([-0.02, 0.02, 0.13, 1, 2, 3])
    with pytest.raises(ValueError):
        layout.pose(6, above=False)
    with pytest.raises(ValueError):
        replace(layout, row_direction_deg=90)


def test_inventory_requires_confirmation_after_interruption(tmp_path):
    layout = RackGeometry("right", 2, 2, 20, 10, (0,) * 6, 90, 0, 10)
    racks = TubeRacks(tmp_path, lambda: (), simulation=True)
    racks.initialize("s", layout, {1})
    with racks.inventory_lease(), pytest.raises(ValueError, match="使用"):
        racks.initialize("s", layout, set(), replace=True)
    index, token = racks.reserve("s", layout, False)
    assert index == 1
    reopened = TubeRacks(tmp_path, lambda: (), simulation=True)
    with pytest.raises(ValueError, match="人工确认"):
        reopened.reserve("s", layout, True)
    reopened.initialize("s", layout, set(), replace=True)
    with pytest.raises(ValueError, match="失效"):
        racks.finish("s", index, token, False)
    with pytest.raises(ValueError, match="变更"):
        racks.reserve("s", replace(layout, rows=1), True)
    with pytest.raises(ValueError, match="初始化"):
        TubeRacks(tmp_path, lambda: (), simulation=False).status("s")


def test_taught_axes_can_be_reused_with_a_different_spec(tmp_path):
    actions = [
        ActionDefinition(
            name,
            name,
            ActionType.MOVE,
            {
                "目标": "机械臂",
                "臂": "左",
                "模式": "move_l",
                "点位": [x, y, 0, 0, 0, 0],
            },
        )
        for name, x, y in [("架子首孔", 0, 0), ("行方向", -0.02, 0), ("列方向", 0, 0.04)]
    ]
    racks = TubeRacks(tmp_path, lambda: actions, simulation=True)
    template = Path(__file__).resolve().parents[1] / "examples/racks/stations.toml"
    source = (
        template.read_text(encoding="utf8")
        .replace("row_direction_deg = 90", 'row_action = "行方向"')
        .replace("column_direction_deg = 0", 'column_action = "列方向"')
    )
    path = tmp_path / "stations.toml"
    path.write_text(source, encoding="utf8")
    assert racks.geometry("tube_rack").pose(11, above=False)[:3] == pytest.approx(
        [-0.030, 0.045, 0]
    )
    path.write_text(source.replace('spec = "small"', 'spec = "large"'), encoding="utf8")
    assert racks.geometry("tube_rack").pose(95, above=False)[:3] == pytest.approx(
        [-0.063, 0.099, 0]
    )


def test_single_and_loop_share_profile_inventory(tmp_path):
    defaults = ApplicationSettings.defaults()
    settings = replace(defaults, data=replace(defaults.data, robot_data_dir=str(tmp_path)))
    profile = settings.robot_profile_id()
    app = create_application_services(settings, simulation=True)
    path = ApplicationDataPaths.from_settings(settings.data, profile).profile_root / "racks"
    racks = TubeRacks(path, app.composition.list_actions, simulation=True)
    path.mkdir(parents=True)
    example = Path(__file__).resolve().parents[1] / "examples/racks/stations.toml"
    (path / "stations.toml").write_bytes(example.read_bytes())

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
        app.composition.create_action(
            ActionDefinition(
                "origin",
                "架子首孔",
                ActionType.MOVE,
                {"目标": "机械臂", "模式": "move_l", "臂": "左", "点位": [0] * 6},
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
        assert racks.status("tube_rack") == ("011" + "0" * 9, None)
        assert run(sequence("取管")[:2]).state.value == "failed"
        assert racks.status("tube_rack")[1] == 1
        assert run(sequence("取管")).state.value == "failed"
    finally:
        app.devices.shutdown_all()
