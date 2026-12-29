"""Saved task arguments and inventory commands, always using a temporary profile."""

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event
from unittest.mock import patch

import pytest
import websockets

from src.application import create_application_services
from src.application.saved_tasks import TaskServiceError
from src.configuration.settings import ApplicationSettings
from src.devices import MotionMode
from src.devices.runtime.fakes import SimulatedRobotSystem
from src.domain.holes import AUTO_SHAKER_HOLE, REMOTE_SHAKER_HOLE
from src.domain.models import ActionDefinition, ActionType, ParallelBlock, ParallelBranch
from src.domain.outputs import NodeOutput
from src.domain.workflow import (
    WorkflowActionNode,
    WorkflowDocument,
    WorkflowLoopNode,
    WorkflowSequence,
)
from src.robot_server.contracts import ServerRequest, TaskApi
from src.robot_server.security import ServerAccessController
from src.robot_server.tcp import RobotTcpServer
from src.robot_server.ws_server import RobotWebSocketServer
from src.vision.models import VisionPipelineResult


def save_task(app, name, *definitions):
    profile = app.composition.robot_profile_id
    nodes = tuple(
        WorkflowActionNode(
            f"node{i}", f"item{i}", ActionDefinition(f"def{i}", f"step{i}", kind, args, profile)
        )
        for i, (kind, args) in enumerate(definitions)
    )
    document = WorkflowDocument(name, name, 0, profile, WorkflowSequence(nodes), allow_remote=True)
    app.composition.save_workflow(name, document, origin="test")


def rack_steps(station, direction):
    for stage in ("预留", "到孔上方", "下探", "抬升", "完成"):
        yield (
            ActionType.MOVE,
            {
                "目标": "阵列孔位",
                "rack": station,
                "direction": direction,
                "stage": stage,
                "hole": 1,
            },
        )


@pytest.fixture
def app(tmp_path, request):
    defaults = ApplicationSettings.defaults()
    settings = replace(
        defaults,
        server=replace(defaults.server, max_concurrent_tasks=getattr(request, "param", 1)),
        data=replace(defaults.data, robot_data_dir=str(tmp_path)),
        vision=replace(defaults.vision, vision_debug_save_dir=str(tmp_path / "debug")),
    )
    app = create_application_services(settings, simulation=True)
    profile = app.composition.robot_profile_id
    folder = app.racks.directory
    folder.mkdir(parents=True, exist_ok=True)
    catalog = ""
    for name, arm, label, rows, cols in (
        ("left", "left", "左", 12, 8),
        ("right", "right", "右", 6, 4),
    ):
        corners = []
        for i, (x, y) in enumerate([(0, 0), (0.1, 0), (0, 0.2), (0.1, 0.2)]):
            key = f"{name}{i}"
            corners.append(key)
            app.composition.create_action(
                ActionDefinition(
                    key,
                    key,
                    ActionType.MOVE,
                    {
                        "目标": "机械臂",
                        "模式": "move_l",
                        "臂": label,
                        "点位": [x, y, 0, 0, 0, 0],
                    },
                    profile,
                ),
                origin="test",
            )
        catalog += f"""[specs.{name}]
rows={rows}
columns={cols}
[stations.{name}]
arm="{arm}"
label="{label}侧试管架"
spec="{name}"
clearance_mm=35
corner_actions={json.dumps(corners)}
"""
    (folder / "stations.toml").write_text(catalog, encoding="utf-8")
    shakers = folder.parent / "shakers"
    shakers.mkdir(exist_ok=True)
    (shakers / "stations.toml").write_text(
        """[stations.shake]
arm="left"
label="振荡仪 1"
safe_action="left0"
[stations.shake.holes.hole_1]
pick_action="left1"
place_action="left2"
[stations.shake.holes.hole_2]
pick_action="left2"
place_action="left3"
[stations.shake.holes.slot3]
coordinate="B1"
pick_action="left3"
place_action="left1"
[stations.shake.holes.B2]
pick_action="left2"
place_action="left1"
[stations.shake.holes.slot4]
coordinate="A4"
label="外圈"
pick_action="left2"
place_action="left3"
""",
        encoding="utf-8",
    )
    app.devices.shutdown_all()
    app = create_application_services(settings, simulation=True)
    app.devices.initialize("robot-system")
    save_task(app, "pick", *rack_steps("left", "取管"))
    save_task(app, "place", *rack_steps("right", "放管"))
    save_task(app, "transfer", *rack_steps("left", "取管"), *rack_steps("right", "放管"))
    try:
        yield app
    finally:
        if app.execution.snapshot().active:
            app.execution.cancel()
            app.execution.wait(3)
        app.devices.shutdown_all()


def controller(app):
    access = ServerAccessController("", security_enabled=False, control_lease_seconds=30)
    access.register("client", "test", control_cleanup=False)
    api = TaskApi(app.saved_tasks, access)

    def send(command, identity, **args):
        return api.dispatch(ServerRequest("client", identity, command, args, "tcp"))

    send("control.acquire", "lease")
    return send


def test_one_remote_run_can_bind_two_parallel_saved_subworkflows(app):
    block = ParallelBlock("fork", [
        ParallelBranch("a", [app.workflow_editing.instantiate("pick")], name="左取"),
        ParallelBranch("b", [app.workflow_editing.instantiate("place")], name="右放"),
    ])
    doc = WorkflowDocument.from_entries(
        workflow_id="dual", name="dual", revision=0, entries=[block],
        robot_profile_id=app.composition.robot_profile_id, allow_remote=True,
    )
    app.composition.save_workflow("dual", doc, origin="test")
    send = controller(app)
    send("rack.init", "i1", rack="left", occupied="full", confirmed=True)
    send("rack.init", "i2", rack="right", occupied="empty", confirmed=True)
    request = {"task": "dual", "holes": {"left": "L8", "right": "F4"}}
    accepted = send("task.run", "same", **request)
    result = app.execution.wait(5)
    assert result.run_id == accepted["run_id"]
    assert result.state.value == "succeeded", result.error
    assert app.racks.status("left") == ("1" * 95 + "0", None)
    assert app.racks.status("right") == ("0" * 23 + "1", None)
    assert send("task.run", "same", **request)["duplicate"] is True
    saved = app.composition.load_workflow("dual").to_entries()[0]
    assert [branch.name for branch in saved.branches] == ["左取", "右放"]
    assert all(
        step.definition.parameters["hole"] == 1
        for branch in saved.branches for step in branch.items[0].items
    )


@pytest.mark.parametrize("app", [2], indirect=True)
def test_two_remote_runs_hold_disjoint_rack_reservations_under_one_inventory_guard(app):
    send = controller(app)
    send("rack.init", "init-l", rack="left", occupied="full")
    send("rack.init", "init-r", rack="right", occupied="empty")
    arrived = {side: Event() for side in ("left", "right")}
    release = Event()

    def hold(_robot, arm, *args, **kwargs):
        arrived[arm.value].set()
        assert release.wait(6)

    with patch.object(SimulatedRobotSystem, "move_to_pose", hold):
        try:
            a = send("task.run", "pick-l", task="pick", hole="L8")
            assert arrived["left"].wait(3)
            b = send("task.run", "place-r", task="place", hole="F4")
            assert arrived["right"].wait(3)
            with pytest.raises(ValueError, match="being used"), app.racks.inventory_lease():
                pytest.fail("manual reconciliation acquired a running inventory")
        finally:
            release.set()
        assert not app.execution.wait(5).active
    for result in (a, b):
        assert send("run.status", "query", run_id=result["run_id"])["status"] == "succeeded"
    assert app.racks.status("left") == ("1" * 95 + "0", None)
    assert app.racks.status("right") == ("0" * 23 + "1", None)


def test_coordinate_binding_covers_both_stations_without_changing_saved_actions(app):
    send = controller(app)
    send("rack.init", "i1", rack="left", occupied="full", confirmed=True)
    send("rack.init", "i2", rack="right", occupied="empty", confirmed=True)
    result = send("task.run", "pick-place", task="transfer", holes={"left": "l8", "right": "F4"})
    assert app.execution.wait(5).state.value == "succeeded"
    assert app.racks.status("left") == ("1" * 95 + "0", None)
    assert app.racks.status("right") == ("0" * 23 + "1", None)
    assert all(
        n.definition.parameters["hole"] == 1
        for n in app.composition.load_workflow("transfer").root.children
    )
    replay = send("task.run", "pick-place", task="transfer", holes={"right": "F4", "left": "L8"})
    assert replay["duplicate"] and replay["run_id"] == result["run_id"]
    with pytest.raises(TaskServiceError) as conflict:
        send("task.run", "pick-place", task="transfer", holes={"left": "A1", "right": "F4"})
    assert conflict.value.code == "request_conflict"
    with pytest.raises(TaskServiceError):
        send("task.run", "pick-place", task="transfer")


@pytest.mark.parametrize(
    "task,args",
    [("pick", {"hole": value}) for value in ("A0", "A01", "1A", "M1", "A9", "", 96, None, True)]
    + [
        ("place", {"hole": "G1"}),
        ("place", {"hole": "A5"}),
        ("transfer", {"hole": "A1"}),
        ("pick", {"holes": {"absent": "A1"}}),
        ("pick", {"holes": {}}),
        ("pick", {"hole": "A1", "holes": {"left": "A1"}}),
        ("pick", {"on_not_detected": "sufficient"}),
    ],
)
def test_bad_targets_fail_before_starting_any_steps(app, task, args):
    with pytest.raises(TaskServiceError) as error:
        controller(app)("task.run", "invalid", task=task, **args)
    assert error.value.code == "invalid_request"
    assert not app.execution.snapshot().run_id
    assert not app.racks.database.exists()


def test_selected_destination_is_checked_before_picking_source(app):
    send = controller(app)
    send("rack.init", "stock1", rack="left", occupied=["A2"])
    send("rack.init", "stock2", rack="right", occupied=["B1"])
    with pytest.raises(TaskServiceError) as unavailable:
        send("task.run", "move", task="transfer", holes={"left": "A2", "right": "B1"})
    assert unavailable.value.code == "not_ready"
    assert not app.execution.snapshot().run_id
    assert send("rack.status", "source", rack="left")["occupied"] == ["A2"]
    with pytest.raises(TaskServiceError) as empty:
        send("task.run", "empty", task="pick", hole="A1")
    assert empty.value.code == "not_ready"
    assert not app.execution.snapshot().run_id


def test_repeat_place_and_pick_uses_same_coordinate_with_each_stock_change(app):
    send = controller(app)
    send("rack.init", "left-empty", rack="left", occupied="empty")
    send("rack.init", "right-stock", rack="right", occupied=["B1"])
    save_task(app, "reverse", *rack_steps("right", "取管"), *rack_steps("left", "放管"))
    send("task.run", "reverse", task="reverse", holes={"right": "B1", "left": "B2"})
    assert app.execution.wait(5).state.value == "succeeded"
    assert send("rack.status", "left-before-loop", rack="left")["occupied"] == ["B2"]
    assert send("rack.status", "right-after-pick", rack="right")["occupied"] == []
    save_task(app, "reuse", *rack_steps("left", "取管"), *rack_steps("left", "放管"))
    doc = app.composition.load_workflow("reuse")
    loop = WorkflowLoopNode("loop", "loop", 2, doc.root)
    app.composition.save_workflow(
        "repeat",
        replace(doc, name="repeat", workflow_id="repeat", root=WorkflowSequence((loop,))),
        origin="test",
    )
    send("task.run", "repeat", task="repeat", hole="B2")
    assert app.execution.wait(5).state.value == "succeeded"
    assert send("rack.status", "left-after-loop", rack="left")["occupied"] == ["B2"]


def test_station_discovery_needs_neither_stock_nor_rack_teaching(app):
    send = controller(app)
    with patch.object(app.racks, "actions", side_effect=AssertionError("unexpected teaching read")):
        stations = send("station.list", "catalog")["stations"]
    assert stations == [
        {
            "id": "left",
            "type": "rack",
            "label": "左侧试管架",
            "arm": "left",
            "capacity": 96,
            "rows": 12,
            "columns": 8,
        },
        {
            "id": "right",
            "type": "rack",
            "label": "右侧试管架",
            "arm": "right",
            "capacity": 24,
            "rows": 6,
            "columns": 4,
        },
        {
            "id": "shake",
            "type": "shaker",
            "label": "振荡仪 1",
            "arm": "left",
            "capacity": 5,
            "coordinates": ["A1", "A2", "B1", "B2", "A4"],
        },
    ]
    for kind, name in (("rack", "left"), ("shaker", "shake")):
        stock = send(f"{kind}.status", kind, **{kind: name})
        assert not stock["initialized"]
        assert stock["next_pick"] is None and stock["next_place"] is None
        assert "occupied" not in stock and "occupied_count" not in stock
    assert not app.racks.database.exists()
    assert not app.shaker_inventory.database.exists()


@pytest.mark.parametrize("rows", ["-1", "101", "2.5"])
def test_station_discovery_rejects_invalid_capacity_without_touching_inventory(app, rows):
    catalog = app.racks.directory / "stations.toml"
    catalog.write_text(
        catalog.read_text(encoding="utf-8").replace("rows=12", f"rows={rows}"), encoding="utf-8"
    )
    with pytest.raises(TaskServiceError) as invalid:
        controller(app)("station.list", "bad-spec")
    assert invalid.value.code == "not_ready"
    assert not app.racks.database.exists()


@pytest.mark.parametrize(("rack", "ninth"), [("left", "B8"), ("right", "C1")])
def test_rack_next_holes_follow_actual_snake_order_and_refill_first_gap(app, rack, ninth):
    send = controller(app)
    occupied = (
        [f"A{i}" for i in range(1, 9)]
        if rack == "left"
        else [f"{row}{i}" for row in "AB" for i in range(1, 5)]
    )
    send("rack.init", "eight", rack=rack, occupied=occupied)
    stock = send("rack.status", "before", rack=rack)
    assert (stock["next_pick"], stock["next_place"]) == ("A1", ninth)
    index, token = app.racks.reserve(rack, app.racks.geometry(rack), False)
    pending = send("rack.status", "pending", rack=rack)
    assert pending["pending"] == "A1"
    assert pending["next_pick"] is None and pending["next_place"] is None
    app.racks.finish(rack, index, token, False)
    stock = send("rack.status", "after", rack=rack)
    assert (stock["next_pick"], stock["next_place"]) == ("A2", "A1")


def test_inventory_overwrite_is_explicit_locked_and_idempotent(app):
    send = controller(app)
    assert not send("rack.status", "s", rack="left")["initialized"]
    full = send("rack.init", "first", rack="left", occupied="full", confirmed=True)
    assert full["occupied_count"] == 96 and full["simulation"]
    send("task.run", "p", task="pick", hole="B2")
    assert app.execution.wait(5).state.value == "succeeded"
    assert app.racks.status("left")[0][9] == "0"
    assert send("rack.init", "first", rack="left", occupied="full", confirmed=True)["duplicate"]
    assert send("rack.status", "s2", rack="left")["occupied_count"] == 95
    with pytest.raises(TaskServiceError) as conflict:
        send("rack.init", "first", rack="left", occupied="empty", confirmed=True)
    assert conflict.value.code == "request_conflict"
    for invalid in (
        {"occupied": "empty"},
        {"occupied": "full", "confirmed": 1},
        {"occupied": "invalid", "confirmed": True},
        {"occupied": ["a1", "A1"], "confirmed": True},
        {"occupied": ["L9"], "confirmed": True},
    ):
        with pytest.raises(TaskServiceError):
            send("rack.init", "invalid", rack="left", **invalid)
    with app.racks.inventory_lease(), pytest.raises(TaskServiceError) as busy:
        send("rack.init", "locked", rack="left", occupied="full", confirmed=True)
    assert busy.value.code == "busy"
    send("rack.init", "reset", rack="left", occupied="empty", confirmed=True)
    assert app.racks.status("left") == ("0" * 96, None)
    send("rack.init", "restock", rack="left", occupied="full", confirmed=True)
    app.racks.reserve("left", app.racks.geometry("left"), False, requested_index=96)
    assert send("rack.status", "s3", rack="left")["pending"] == "L8"
    with pytest.raises(TaskServiceError) as pending:
        send("rack.init", "pending", rack="left", occupied="empty", confirmed=True)
    assert pending.value.code == "inventory_pending"
    with pytest.raises(TaskServiceError) as reserved:
        send("task.run", "reserved", task="pick", hole="A1")
    assert reserved.value.code == "inventory_pending"
    assert app.racks.status("left") == ("1" * 96, 95)


@pytest.mark.parametrize("saved_hole", ["hole_1", REMOTE_SHAKER_HOLE])
@pytest.mark.parametrize(
    "operation,stages",
    [
        ("pick", ("open", "safe_in", "pick", "grip", "lift", "safe_out")),
        ("place", ("safe_in", "place", "release", "safe_out")),
    ],
)
def test_shaker_hole_binds_every_stage_and_checks_teaching_before_start(
    app, operation, stages, saved_hole
):
    from src.domain.execution_plan import iter_execution_steps

    save_task(
        app,
        "shake",
        *[
            (
                ActionType.SHAKER_TRANSFER,
                {
                    "station_id": "shake",
                    "operation": operation,
                    "stage": stage,
                    "hole_id": saved_hole,
                    "arm": "left",
                },
            )
            for stage in stages
        ],
    )
    send = controller(app)
    with patch.object(app.execution, "start", wraps=app.execution.start) as start:
        for pos, expected in [("A2", "hole_2"), ("b1", "slot3"), ("B2", "B2")]:
            send("task.run", pos, task="shake", hole=pos)
            snapshot = app.execution.wait(5)
            assert snapshot.state.value == "succeeded", snapshot.error
            plan = start.call_args.args[0]
            assert [
                item.definition.parameters["hole_id"] for _, item in iter_execution_steps(plan)
            ] == [expected] * len(stages)
        with pytest.raises(TaskServiceError):
            send("task.run", "unknown", task="shake", hole="C1")
        assert start.call_count == 3
        if saved_hole == REMOTE_SHAKER_HOLE:
            with pytest.raises(TaskServiceError, match="由远程调用指定"):
                send("task.run", "no-hole", task="shake")
            assert start.call_count == 3
        else:
            send("task.run", "fixed-hole", task="shake")
            assert app.execution.wait(5).state.value == "succeeded"
            assert all(
                item.definition.parameters["hole_id"] == saved_hole
                for _, item in iter_execution_steps(start.call_args.args[0])
            )


def shaker_steps(operation="place", hole=AUTO_SHAKER_HOLE):
    stages = (
        ("safe_in", "place", "release", "safe_out")
        if operation == "place"
        else ("open", "safe_in", "pick", "grip", "lift", "safe_out")
    )
    for stage in stages:
        yield (
            ActionType.SHAKER_TRANSFER,
            {
                "station_id": "shake",
                "arm": "left",
                "operation": operation,
                "stage": stage,
                "hole_id": hole,
            },
        )


def save_shaker_task(app, name, operation="place", *, count=1, hole=AUTO_SHAKER_HOLE):
    save_task(app, name, *shaker_steps(operation, hole))
    doc = app.composition.load_workflow(name)
    last = replace(
        doc.root.children[-1],
        output=NodeOutput("hole", "/coordinate", "all" if count > 1 else "single"),
    )
    body = WorkflowSequence((*doc.root.children[:-1], last))
    if count > 1:
        body = WorkflowSequence((WorkflowLoopNode("loop", "loop", count, body),))
    app.composition.save_workflow(name, replace(doc, root=body), origin="test")


def test_shaker_inventory_tracks_real_selection_and_retries_without_overwriting(app):
    send = controller(app)
    save_shaker_task(app, "auto")
    payload = {"shaker": "shake", "occupied": ["a4", "A1", "a2"]}
    reply = send("shaker.init", "partial", **payload)
    assert reply["simulation"] and not reply["duplicate"] and reply["occupied_count"] == 3
    before = send("shaker.status", "before", shaker="shake")
    assert before["coordinates"] == ["A1", "A2", "B1", "B2", "A4"]
    assert before["occupied"] == ["A1", "A2", "A4"]
    assert (before["next_pick"], before["next_place"]) == ("A1", "B1")
    send("task.run", "place-one", task="auto")
    result = app.execution.wait(5)
    assert result.state.value == "succeeded", result.error
    assert result.outputs["hole"] == before["next_place"]
    assert send("shaker.init", "partial", **payload)["duplicate"]
    after = send("shaker.status", "after", shaker="shake")
    assert after["occupied"] == ["A1", "A2", "B1", "A4"]
    assert after["next_place"] == "B2" and after["pending"] is None

    with pytest.raises(TaskServiceError) as conflict:
        send("shaker.init", "partial", shaker="shake", occupied="empty")
    assert conflict.value.code == "request_conflict"
    with pytest.raises(TaskServiceError) as unconfirmed:
        send("shaker.init", "new", shaker="shake", occupied="empty")
    assert unconfirmed.value.code == "confirmation_required"
    for occupied, pick, place in (("full", "A1", None), ("empty", None, "A1")):
        send("shaker.init", occupied, shaker="shake", occupied=occupied, confirmed=True)
        status = send("shaker.status", "read-" + occupied, shaker="shake")
        assert (status["next_pick"], status["next_place"]) == (pick, place)
    assert not app.racks.database.exists()


def test_shaker_refuses_unverified_stock_and_never_clears_a_pending_transfer(app):
    send = controller(app)
    inventory = app.shaker_inventory
    for invalid in (
        {"shaker": "unknown", "occupied": "empty"},
        {"shaker": "shake", "occupied": ["A3"]},
        {"shaker": "shake", "occupied": ["hole_2"]},
        {"shaker": "shake", "occupied": ["a2", "A2"]},
        {"shaker": "shake", "occupied": [1]},
        {"shaker": "shake", "occupied": "empty", "confirmed": 1},
        {"shaker": "shake"},
    ):
        with pytest.raises(TaskServiceError) as error:
            send("shaker.init", "invalid", **invalid)
        assert error.value.code == "invalid_request"
    assert not inventory.database.exists()

    def reset():
        send("shaker.init", "reset", shaker="shake", occupied="empty", confirmed=True)

    with inventory.inventory_lease(), pytest.raises(TaskServiceError) as locked:
        reset()
    assert locked.value.code == "busy"
    with patch.object(app.execution, "snapshot") as snapshot:
        snapshot.return_value.active = True
        with pytest.raises(TaskServiceError) as running:
            reset()
        assert running.value.code == "busy"
    send("shaker.init", "first", shaker="shake", occupied=["B1"])
    inventory.reserve("shake", inventory.geometry("shake"), False)
    status = send("shaker.status", "pending", shaker="shake")
    assert status["pending"] == "B1" and status["occupied"] == ["B1"]
    assert status["next_pick"] is None and status["next_place"] is None
    with pytest.raises(TaskServiceError) as pending:
        reset()
    assert pending.value.code == "inventory_pending"
    assert inventory.status("shake") == ("00100", 2)


@pytest.mark.parametrize("coordinate", ["", "A1"])
def test_shaker_inventory_never_guesses_missing_or_ambiguous_coordinates(app, coordinate):
    inventory = app.shaker_inventory
    layout = inventory.geometry("shake")
    invalid = replace(
        layout, holes=(*layout.holes[:-1], replace(layout.holes[-1], coordinate=coordinate))
    )
    send = controller(app)
    with patch.object(inventory, "geometry", return_value=invalid):
        for action, params in (("status", {}), ("init", {"occupied": "full"})):
            with pytest.raises(TaskServiceError) as error:
                send(f"shaker.{action}", "bad-map", shaker="shake", **params)
            assert error.value.code == "not_ready"
    assert not inventory.database.exists()


def test_shaker_replay_after_restart_or_coordinate_reorder_does_not_rewrite_stock(app):
    def initialize(send):
        return send("shaker.init", "stable-id", shaker="shake", occupied=["A1"], confirmed=True)

    assert not initialize(controller(app))["duplicate"]
    inventory = app.shaker_inventory
    index, token = inventory.reserve("shake", inventory.geometry("shake"), False)
    inventory.finish("shake", index, token, False)
    restarted = create_application_services(app.settings, simulation=True)
    try:
        send = controller(restarted)
        assert initialize(send)["duplicate"]
        assert send("shaker.status", "read", shaker="shake")["occupied"] == []
        store = restarted.shaker_inventory
        layout = store.geometry("shake")
        # Same occupied indexes, but slots 2 and 3 now mean different taught holes.
        reordered = replace(layout, holes=(layout.holes[0], *reversed(layout.holes[1:])))
        with patch.object(store, "geometry", return_value=reordered):
            with pytest.raises(TaskServiceError) as stale:
                send("shaker.status", "changed", shaker="shake")
            assert stale.value.code == "not_ready"
            with pytest.raises(TaskServiceError) as replay:
                initialize(send)
            assert replay.value.code == "request_conflict"
        assert store.status("shake") == ("00000", None)
    finally:
        restarted.devices.shutdown_all()


def test_auto_shaker_order_overrides_and_retry_do_not_change_saved_mode(app):
    send = controller(app)
    stock = app.shaker_inventory
    save_shaker_task(app, "place-auto")
    save_shaker_task(app, "pick-auto", "pick")
    for i, args in enumerate(({}, {"hole": "A2"})):
        with pytest.raises(TaskServiceError, match="尚未初始化") as error:
            send("task.run", f"no-stock-{i}", task="place-auto", **args)
        assert error.value.code == "not_ready"
    assert not stock.database.exists()
    stock.initialize("shake", stock.geometry("shake"), set())

    def run(name, key, **args):
        reply = send("task.run", key, task=name, **args)
        result = app.execution.wait(5)
        assert result.state.value == "succeeded", result.error
        assert result.outputs_complete
        return reply["run_id"], result.outputs["hole"]

    first_run, selected = run("place-auto", "first")
    assert selected == "A1"
    replay = send("task.run", "first", task="place-auto")
    assert replay["duplicate"] and replay["run_id"] == first_run
    assert stock.status("shake") == ("10000", None)
    assert run("place-auto", "override", hole="A4")[1] == "A4"
    assert run("place-auto", "next")[1] == "A2"
    assert stock.status("shake") == ("11001", None)
    with pytest.raises(TaskServiceError, match="已有管"):
        send("task.run", "no-overwrite", task="place-auto", holes={"shake": "A4"})
    assert run("pick-auto", "pick")[1] == "A1"
    assert run("pick-auto", "pick2")[1] == "A2"
    assert run("pick-auto", "pick3")[1] == "A4"
    with pytest.raises(TaskServiceError, match="已空"):
        send("task.run", "empty", task="pick-auto")
    assert stock.status("shake") == ("00000", None)
    assert all(
        n.definition.parameters["hole_id"] == AUTO_SHAKER_HOLE
        for n in app.composition.load_workflow("place-auto").root.children
    )


def test_remote_override_uses_selected_hole_for_both_vertical_paths(app):
    send = controller(app)
    stock = app.shaker_inventory
    stock.initialize("shake", stock.geometry("shake"), set())
    save_shaker_task(app, "place-auto")
    save_shaker_task(app, "pick-auto", "pick")

    # The profile omits approach_height_mm. A4 has different place and pick XYs.
    for operation, x, heights in [
        ("place", 0.1, [0.05, 0.0, 0.05]),
        ("pick", 0.0, [0.05, 0.0, 0.02, 0.05]),
    ]:
        with patch.object(
            SimulatedRobotSystem,
            "move_to_pose",
            autospec=True,
            side_effect=SimulatedRobotSystem.move_to_pose,
        ) as move:
            send("task.run", operation, task=f"{operation}-auto", holes={"shake": "A4"})
            run = app.execution.wait(5)
        assert run.state.value == "succeeded", run.error
        assert run.outputs["hole"] == "A4"
        assert all(call.args[3] is MotionMode.LINEAR for call in move.call_args_list)
        common = [0.0, 0.0, 0.0]
        assert [call.args[2].to_list()[:3] for call in move.call_args_list] == [
            common,
            *([x, 0.2, z] for z in heights),
            common,
        ]
    assert stock.status("shake") == ("00000", None)


def test_auto_shaker_simulates_all_iterations_before_moving_and_reports_real_holes(app):
    send = controller(app)
    stock = app.shaker_inventory
    stock.initialize("shake", stock.geometry("shake"), {1, 4})
    save_shaker_task(app, "too-many", count=4)
    save_shaker_task(app, "batch", count=3)
    with patch.object(app.execution, "start", wraps=app.execution.start) as start:
        with pytest.raises(TaskServiceError, match="已满"):
            send("task.run", "too-many", task="too-many")
        with pytest.raises(TaskServiceError, match="已有管"):
            send("task.run", "one-hole", task="batch", hole="A1")
        assert not start.called
    assert stock.status("shake") == ("01001", None)
    send("task.run", "batch", task="batch")
    result = app.execution.wait(5)
    assert result.state.value == "succeeded", result.error
    assert [entry["value"] for entry in result.outputs["hole"]] == ["A1", "B1", "B2"]
    assert [entry["source"]["loop_iteration"] for entry in result.outputs["hole"]] == [1, 2, 3]
    assert stock.status("shake") == ("11111", None)


def test_auto_shaker_rejects_full_destination_before_rack_pickup_and_handles_partial_map(app):
    send = controller(app)
    stock = app.shaker_inventory
    layout = stock.geometry("shake")
    save_task(app, "transfer-auto", *rack_steps("left", "取管"), *shaker_steps())
    send("rack.init", "stock", rack="left", occupied=["A3", "A4"])
    stock.initialize("shake", layout, set(range(5)))
    with pytest.raises(TaskServiceError, match="已满"):
        send("task.run", "full", task="transfer-auto", holes={"left": "A3"})
    assert send("rack.status", "before", rack="left")["occupied"] == ["A3", "A4"]
    stock.initialize("shake", layout, {0}, replace=True)
    send("task.run", "auto", task="transfer-auto", holes={"left": "A3"})
    assert app.execution.wait(5).state.value == "succeeded"
    assert stock.status("shake") == ("11000", None)
    send("task.run", "manual", task="transfer-auto", holes={"left": "A4", "shake": "A4"})
    assert app.execution.wait(5).state.value == "succeeded"
    assert stock.status("shake") == ("11001", None)
    assert send("rack.status", "after", rack="left")["occupied"] == []


@pytest.mark.parametrize("target,args", [("hole_1", {}), (REMOTE_SHAKER_HOLE, {"hole": "A1"})])
def test_fixed_and_remote_modes_obey_stock_after_initialization(app, target, args):
    send = controller(app)
    stock = app.shaker_inventory
    save_shaker_task(app, "place-one", hole=target)
    save_shaker_task(app, "pick-one", "pick", hole=target)
    stock.initialize("shake", stock.geometry("shake"), set())
    send("task.run", "first", task="place-one", **args)
    assert app.execution.wait(5).state.value == "succeeded"
    with pytest.raises(TaskServiceError, match="已有管"):
        send("task.run", "again", task="place-one", **args)
    assert stock.status("shake") == ("10000", None)
    send("task.run", "remove", task="pick-one", **args)
    assert app.execution.wait(5).state.value == "succeeded"
    with pytest.raises(TaskServiceError, match="为空"):
        send("task.run", "double-pick", task="pick-one", **args)
    assert stock.status("shake") == ("00000", None)


def test_local_shaker_execution_rechecks_inventory_under_lease_before_source_pickup(app):
    stock = app.shaker_inventory
    layout = stock.geometry("shake")
    stock.initialize("shake", layout, set())
    app.racks.initialize("left", app.racks.geometry("left"), {0})
    save_task(app, "local", *rack_steps("left", "取管"), *shaker_steps())
    compiled = app.workflow_compiler.compile(app.composition.load_workflow("local"))
    assert app.workflow_preflight.check(compiled).ready
    with stock.inventory_lease():
        app.execution.start(compiled.plan, origin="gui")
        assert app.execution.wait(5).state.value == "failed"
    assert app.racks.status("left") == ("1" + "0" * 95, None)
    stock.reserve("shake", layout, True)
    check = app.workflow_preflight.check(compiled)
    assert not check.ready and "预留" in check.issues[0].message
    with pytest.raises(TaskServiceError, match="预留") as pending:
        controller(app)("task.run", "blocked", task="local")
    assert pending.value.code == "inventory_pending"
    app.execution.start(compiled.plan, origin="gui")
    assert app.execution.wait(5).state.value == "failed"
    assert app.racks.status("left") == ("1" + "0" * 95, None)
    stock.save_reviewed("shake", layout, stock.snapshot("shake"), set())
    app.execution.start(compiled.plan, origin="gui")
    assert app.execution.wait(5).state.value == "succeeded"
    assert app.racks.status("left") == ("0" * 96, None)
    assert stock.status("shake") == ("10000", None)


def test_incomplete_or_mixed_mode_shaker_route_rejected_before_reservation(app):
    send = controller(app)
    stock = app.shaker_inventory
    stock.initialize("shake", stock.geometry("shake"), set())
    stages = list(shaker_steps())
    save_task(app, "short", *stages[:-1])
    save_task(app, "mixed", stages[0], *list(shaker_steps(hole="hole_1"))[1:])
    for name in ("short", "mixed"):
        with pytest.raises(TaskServiceError, match="振荡仪"):
            send("task.run", name, task=name)
    assert not app.execution.snapshot().run_id
    assert stock.status("shake") == ("00000", None)


def test_remote_shaker_destination_is_mandatory_before_picking_from_rack(app):
    from src.domain.execution_plan import iter_execution_steps

    assert ("slot4", "A4 · 外圈") in app.shaker_choices.holes("shake")
    save_task(
        app,
        "to-shaker",
        *rack_steps("left", "取管"),
        *[
            (
                ActionType.SHAKER_TRANSFER,
                {
                    "station_id": "shake",
                    "operation": "place",
                    "stage": stage,
                    "hole_id": REMOTE_SHAKER_HOLE,
                    "arm": "left",
                },
            )
            for stage in ("safe_in", "place", "release", "safe_out")
        ],
    )
    send = controller(app)
    send("rack.init", "stock", rack="left", occupied=["A3", "B2"])
    saved = app.composition.load_workflow("to-shaker")
    compiled = app.workflow_compiler.compile(saved)
    readiness = app.workflow_preflight.check(compiled)
    assert not readiness.ready
    assert "由远程调用指定" in readiness.issues[0].message
    with pytest.raises(ValueError, match="由远程调用指定"):
        app.execution.start(compiled.plan, origin="gui")

    with patch.object(app.execution, "start", wraps=app.execution.start) as start:
        for index, args in enumerate([{}, {"holes": {"left": "A3"}}, {"holes": {"shake": "C9"}}]):
            with pytest.raises(TaskServiceError) as error:
                send("task.run", f"missing-{index}", task="to-shaker", **args)
            assert error.value.code == "invalid_request"
            assert "shake" in str(error.value)
        assert not start.called
        assert send("rack.status", "stock-before", rack="left")["occupied"] == ["A3", "B2"]
        for source, target, expected in (("A3", "A4", "slot4"), ("B2", "A2", "hole_2")):
            send("task.run", source, task="to-shaker", holes={"left": source, "shake": target})
            assert app.execution.wait(5).state.value == "succeeded"
            assert [
                item.definition.parameters["hole_id"]
                for _, item in iter_execution_steps(start.call_args.args[0])
                if item.definition.type is ActionType.SHAKER_TRANSFER
            ] == [expected] * 4
    assert send("rack.status", "stock-after", rack="left")["occupied"] == []
    assert app.composition.load_workflow("to-shaker") == saved


def test_inventory_refuses_active_execution_and_uses_explicit_partial_set(app):
    send = controller(app)
    save_task(app, "wait", (ActionType.WAIT, {"wait_seconds": 10}))
    send("rack.init", "partial", rack="left", occupied=["l8", "A2"])
    assert send("rack.status", "s", rack="left")["occupied"] == ["A2", "L8"]
    send("task.run", "wait", task="wait")
    with pytest.raises(TaskServiceError) as busy:
        send("rack.init", "busy", rack="left", occupied="empty", confirmed=True)
    assert busy.value.code == "busy"


def test_receipts_keep_the_parameters_across_restart_and_read_old_rows(tmp_path):
    from src.persistence.task_run_journal import TaskRunJournal

    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE runs (principal TEXT,request_id TEXT,task TEXT,run_id TEXT UNIQUE,"
            "status TEXT,created REAL,updated REAL,result TEXT,PRIMARY KEY(principal,request_id))"
        )
        db.execute("INSERT INTO runs VALUES ('p','old','w','1','succeeded',0,0,'{}')")
    journal = TaskRunJournal(path)
    assert journal.find_request("p", "old")["arguments"] == {}
    journal.reserve("p", "new", "w", "2", arguments={"hole": "B1"})
    assert TaskRunJournal(path).find_request("p", "new")["arguments"] == {"hole": "B1"}


def save_measurement(app):
    profile = app.composition.robot_profile_id
    app.devices.initialize("camera")
    node = WorkflowActionNode(
        "m",
        "m",
        ActionDefinition(
            "m",
            "m",
            ActionType.VISION_MENISCUS,
            {"camera_name": "monitor2", "on_not_detected": "sufficient"},
            profile,
        ),
        NodeOutput("liquid"),
    )
    doc = WorkflowDocument("m", "m", 0, profile, WorkflowSequence((node,)), allow_remote=True)
    app.composition.save_workflow("measure", doc, origin="test")


def test_per_run_decision_is_not_persisted_and_never_replaces_a_measurement(app):
    save_measurement(app)
    send = controller(app)

    def run(ident, **args):
        send("task.run", ident, task="measure", **args)
        result = app.execution.wait(5)
        assert result.outputs_complete, result.error
        return result.outputs["liquid"]

    assert run("measured", on_not_detected="refill")["sufficient"] is True
    app.vision._meniscus_pipeline = lambda *args: VisionPipelineResult(
        True,
        1,
        1,
        {
            "detected": False,
            "reason": "meniscus_not_found",
            "height_px": None,
            "result": None,
            "refill": None,
        },
    )
    assert run("override", on_not_detected="refill")["refill"] is True
    assert run("saved")["refill"] is False
    assert run("unknown", on_not_detected="unknown")["refill"] is None
    with pytest.raises(TaskServiceError) as conflict:
        run("override", on_not_detected="sufficient")
    assert conflict.value.code == "request_conflict"


def test_websocket_and_tcp_share_inventory_permissions_stock_and_receipts(app):
    access = ServerAccessController("test-token", security_enabled=True, control_lease_seconds=30)
    server = RobotWebSocketServer(services=app, access_controller=access)
    api = TaskApi(app.saved_tasks, access)
    access.register("tcp", "test", control_cleanup=False)

    def tcp(command, ident, **params):
        return api.dispatch(ServerRequest("tcp", ident, command, params, "tcp"))

    async def exercise(socket):
        async def ws(action, ident, **params):
            message = {"api_version": "2.0", "action": action, "request_id": ident, **params}
            await socket.send(json.dumps(message))
            reply = json.loads(await asyncio.wait_for(socket.recv(), 5))
            if action == "release_control":
                # The lease broadcast precedes the command's direct acknowledgement.
                assert reply["event"] == "control_released"
                reply = json.loads(await asyncio.wait_for(socket.recv(), 5))
                assert reply["event"] == "control_release_completed" and reply["released"]
            assert reply["request_id"] == ident and reply["action"] == action
            return reply

        assert json.loads(await asyncio.wait_for(socket.recv(), 5))["event"] == "connected"
        assert (await ws("list_stations", "denied"))["code"] == "authentication_required"
        await ws("authenticate", "auth", token="test-token")
        tcp("authenticate", "auth-tcp", token="test-token")
        catalog = await ws("list_stations", "ws-catalog")
        assert catalog["event"] == "stations_list"
        assert catalog["stations"] == tcp("station.list", "tcp-catalog")["stations"]
        for kind, station in (("shaker", "shake"), ("rack", "right")):
            target = {kind: station}
            write = {**target, "occupied": ["B1"]}
            status = await ws(kind + "_status", "before-" + kind, **target)
            assert status["event"] == kind + "_status" and not status["initialized"]
            denied = await ws(kind + "_init", "denied-" + kind, **write)
            assert denied["code"] == "control_required"
            await ws("acquire_control", "acquire-" + kind)
            reply = await ws(kind + "_init", "init-" + kind, **write)
            assert reply["event"] == kind + "_initialized" and not reply["duplicate"]
            rejected = await ws(kind + "_init", "overwrite-" + kind, **write)
            assert rejected["event"] == "error" and rejected["code"] == "confirmation_required"
            await ws("release_control", "release-" + kind)
            tcp("control.acquire", "control-" + kind)
            try:
                assert tcp(kind + ".init", "init-" + kind, **write)["duplicate"]
                updated = tcp(kind + ".status", "checked-" + kind, **target)
                assert updated["occupied"] == ["B1"] and updated["next_place"] == "A1"
                mirror = await ws(kind + "_status", "after-" + kind, **target)
                assert {key: mirror[key] for key in updated} == updated
                tcp(kind + ".init", "clear-" + kind, **target, occupied=[], confirmed=True)
                empty = await ws(kind + "_status", "cleared-" + kind, **target)
                assert empty["occupied"] == [] and empty["next_pick"] is None
                assert empty["next_place"] == "A1"
            finally:
                tcp("control.release", "done-" + kind)

    async def scenario():
        # Exercise the real framing and authorization without starting AI or hardware services.
        async with websockets.serve(server._handler, "127.0.0.1", 0) as listener:
            port = listener.sockets[0].getsockname()[1]
            async with websockets.connect(f"ws://127.0.0.1:{port}") as socket:
                await exercise(socket)

    asyncio.run(scenario())


def test_tcp_round_trip_lease_init_pick_status_and_placement(app):
    save_measurement(app)
    save_shaker_task(app, "shake-auto")
    inventory = app.shaker_inventory

    async def scenario():
        access = ServerAccessController("", security_enabled=False, control_lease_seconds=30)
        server = RobotTcpServer(
            TaskApi(app.saved_tasks, access),
            replace(
                app.settings.server,
                tcp_host="127.0.0.1",
                tcp_port=0,
                tcp_max_requests_per_second=50,
            ),
            authentication_configured=False,
        )
        await server.start()
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", server._server.sockets[0].getsockname()[1]
        )

        async def read():
            return json.loads(await asyncio.wait_for(reader.readline(), 5))

        async def send(command, ident, **kwargs):
            writer.write(
                (
                    json.dumps({"version": 1, "command": command, "request_id": ident, **kwargs})
                    + "\n"
                ).encode()
            )
            await writer.drain()
            return await read()

        try:
            assert len((await send("station.list", "catalog"))["stations"]) == 3
            assert not (await send("shaker.status", "before", shaker="shake"))["initialized"]
            denied = await send("shaker.init", "denied", shaker="shake", occupied="empty")
            assert denied["error"]["code"] == "control_required"
            assert not inventory.database.exists()
            assert not (
                await send("rack.init", "noctrl", rack="left", occupied="full", confirmed=True)
            )["ok"]
            assert not app.racks.database.exists()
            assert (await send("control.acquire", "owner"))["ok"]
            assert (await send("shaker.init", "s0", shaker="shake", occupied="empty"))["ok"]
            assert (await send("rack.init", "s1", rack="left", occupied="full", confirmed=True))[
                "occupied_count"
            ] == 96
            assert (await send("rack.init", "s2", rack="right", occupied="empty", confirmed=True))[
                "occupied_count"
            ] == 0
            assert not (await send("task.run", "bad", task="pick", hole="A99"))["ok"]
            for task, pos in [("pick", "L8"), ("place", "F4")]:
                response = await send("task.run", task, task=task, hole=pos)
                assert response["ok"], response
                for _ in range(30):
                    event = await read()
                    if event["event"] == "run.finished":
                        break
                assert event["status"] == "succeeded"
                receipt = await send("run.status", "q" + task, run_id=response["run_id"])
                assert receipt["arguments"] == {"hole": pos}
            assert "L8" not in (await send("rack.status", "summary", rack="left"))["occupied"]
            assert (await send("rack.status", "summary2", rack="right"))["occupied"] == ["F4"]
            for expected, args in [("A1", {}), ("A4", {"hole": "A4"}), ("A2", {})]:
                response = await send("task.run", "shake-" + expected, task="shake-auto", **args)
                assert response["ok"], response
                for _ in range(30):
                    event = await read()
                    if event["event"] == "run.finished":
                        break
                assert event["status"] == "succeeded"
                assert event["result"]["outputs"] == {"hole": expected}
                receipt = await send("run.status", "read-" + expected, run_id=response["run_id"])
                assert receipt["result"]["outputs"] == {"hole": expected}
            assert inventory.status("shake") == ("11001", None)
            shaker = await send("shaker.status", "shake-after", shaker="shake")
            assert shaker["occupied"] == ["A1", "A2", "A4"] and shaker["next_place"] == "B1"
            for height, expected in (
                (199, "不需要补液"),
                (198, "不需要补液"),
                (197, "需要补液"),
                (None, None),
            ):
                observation = VisionPipelineResult(
                    True,
                    1,
                    1,
                    {
                        "detected": height is not None,
                        "reason": "tube_not_found" if height is None else None,
                        "height_px": height,
                        "threshold_px": 198 if height is not None else None,
                    },
                )
                with patch.object(app.vision, "_meniscus_pipeline", return_value=observation):
                    accepted = await send(
                        "task.run", f"measure-{height}", task="measure", on_not_detected="refill"
                    )
                    assert accepted["ok"]
                    while (event := await read())["event"] != "run.finished":
                        pass
                assert event["status"] == "succeeded"
                decision = event["result"]["outputs"]["liquid"]
                assert decision["result"] == expected
                assert decision["height_px"] == height
                assert decision["fallback_used"] is (height is None)
                if height is None:
                    assert decision["refill"] and not decision["sufficient"]
                    assert not decision["detected"]
                queried = await send("run.status", f"q-{height}", run_id=accepted["run_id"])
                assert queried["result"] == event["result"]
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()

    asyncio.run(scenario())


def test_example_client_can_initialize_transfer_and_read_outputs(app):
    save_measurement(app)
    app.vision._meniscus_pipeline = lambda *args: VisionPipelineResult(
        True, 1, 1, {"detected": False, "reason": "meniscus_not_found", "height_px": None}
    )
    script = Path(__file__).resolve().parents[1] / "examples/network/tcp-task-client.py"
    env = {**os.environ, "SERVER_AUTH_TOKEN": "", "WEBSOCKET_AUTH_TOKEN": ""}

    async def scenario():
        access = ServerAccessController("", security_enabled=False, control_lease_seconds=30)
        server = RobotTcpServer(
            TaskApi(app.saved_tasks, access),
            replace(
                app.settings.server,
                tcp_host="127.0.0.1",
                tcp_port=0,
                tcp_max_requests_per_second=50,
            ),
            authentication_configured=False,
        )
        await server.start()
        port = str(server._server.sockets[0].getsockname()[1])

        async def client(*args):
            proc = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, str(script), "--port", port, *args],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert proc.returncode == 0, (proc.stdout, proc.stderr)
            return json.loads(proc.stdout.splitlines()[-1])

        try:
            assert len((await client("--station-list"))["stations"]) == 3
            await client("--shaker-init", "shake", "--occupied", "B1,A4")
            assert (await client("--shaker-status", "shake"))["occupied"] == ["B1", "A4"]
            assert (await client("--rack-init", "left", "--occupied", "full"))[
                "occupied_count"
            ] == 96
            await client("--rack-init", "right", "--occupied", "empty")
            await client("--rack-init", "left", "--occupied", "A1,L8", "--confirmed")
            transfer = await client("--task", "transfer", "--holes", '{"left":"L8","right":"F4"}')
            assert transfer["status"] == "succeeded"
            assert (await client("--rack-status", "right"))["occupied"] == ["F4"]
            pick = await client("--task", "pick", "--hole", "A1", "--request-id", "cli-pick")
            assert pick["execution_request_id"] == "cli-pick"
            assert pick["arguments"] == {"hole": "A1"}
            assert (await client("--rack-status", "left"))["occupied"] == []
            result = await client("--task", "measure", "--on-not-detected", "sufficient")
            assert result["result"]["outputs"]["liquid"]["sufficient"] is True
        finally:
            await server.stop()

    asyncio.run(scenario())
