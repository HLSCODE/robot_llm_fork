"""Saved task arguments and inventory commands, always using a temporary profile."""

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from unittest.mock import patch

import pytest

from src.application import create_application_services
from src.application.saved_tasks import TaskServiceError
from src.configuration.settings import ApplicationSettings
from src.domain.models import ActionDefinition, ActionType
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
def app(tmp_path):
    defaults = ApplicationSettings.defaults()
    settings = replace(
        defaults,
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


@pytest.mark.parametrize(
    "operation,stages",
    [
        ("pick", ("open", "safe_in", "pick", "grip", "lift", "safe_out")),
        ("place", ("safe_in", "place", "release", "safe_out")),
    ],
)
def test_shaker_hole_binds_every_stage_and_checks_teaching_before_start(app, operation, stages):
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
                    "hole_id": "hole_1",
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


def test_tcp_round_trip_lease_init_pick_status_and_placement(app):
    save_measurement(app)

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
            assert not (
                await send("rack.init", "noctrl", rack="left", occupied="full", confirmed=True)
            )["ok"]
            assert not app.racks.database.exists()
            assert (await send("control.acquire", "owner"))["ok"]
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
