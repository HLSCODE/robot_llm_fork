"""Concurrent saved-task contracts. No real controllers or deployment data."""

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
from threading import Barrier, Event

import pytest

from src.application import create_application_services
from src.application.saved_tasks import TaskRequestContext, TaskServiceError
from src.configuration.settings import ApplicationSettings
from src.devices import DeviceCapability, ResourceBusyError, StopMode
from src.devices.runtime.fakes import SimulatedRobotSystem
from src.devices.runtime.ids import ROBOT_SYSTEM
from src.domain.models import (
    ActionDefinition,
    ActionType,
    LoopBlock,
    SequenceItem,
    SubworkflowBlock,
)
from src.domain.outputs import NodeOutput
from src.domain.workflow import WorkflowDocument
from src.execution import (
    ActionHandlerResult,
    ExecutionAlreadyRunningError,
    ExecutionEventType,
    ExecutionState,
)
from src.robot_server.contracts import ServerRequest, TaskApi
from src.robot_server.security import ServerAccessController
from src.robot_server.tcp import RobotTcpServer
from src.robot_server.ws_server import RobotWebSocketServer


def save(app, name, *entries):
    profile = app.composition.robot_profile_id
    document = WorkflowDocument.from_entries(
        workflow_id=name,
        name=name,
        revision=0,
        entries=entries,
        robot_profile_id=profile,
        allow_remote=True,
    )
    app.composition.save_workflow(name, document, origin="test")


def action(name, kind, params):
    return SequenceItem(name, ActionDefinition(name, name, kind, params, "tianji-tianji-dual"))


def move(name, arm):
    return action(
        name,
        ActionType.MOVE,
        {
            "目标": "机械臂",
            "臂": arm,
            "模式": "move_l",
            "点位": [0.0] * 6,
        },
    )


def wait_step(name="wait"):
    return action(name, ActionType.WAIT, {"wait_seconds": 30})


@pytest.fixture
def app(tmp_path):
    defaults = ApplicationSettings.defaults()
    settings = replace(
        defaults,
        data=replace(defaults.data, robot_data_dir=str(tmp_path)),
        vision=replace(
            defaults.vision, vision_relocalization_stations_file=str(tmp_path / "stations.json")
        ),
        robot=replace(defaults.robot, provider="tianji"),
        server=replace(defaults.server, max_concurrent_tasks=2),
    )
    services = create_application_services(settings, simulation=True)
    services.devices.initialize(ROBOT_SYSTEM)
    save(services, "left", move("pick", "左"))
    save(services, "right", move("place", "右"))
    save(services, "delay", wait_step())
    try:
        yield services
    finally:
        if services.execution.snapshot().active:
            services.execution.cancel()
            services.execution.wait(3)
        services.devices.shutdown_all()


def run(app, task, request_id, **kwargs):
    return app.saved_tasks.run_task(task, TaskRequestContext("owner", request_id, "tcp"), **kwargs)


async def wait_running(send, command, *run_ids):
    async with asyncio.timeout(3):
        for run_id in run_ids:
            for attempt in range(10):
                frame = await send(command, f"wait-{run_id}-{attempt}", run_id=run_id)
                if frame["status"] != "accepted":
                    assert frame["status"] == "running"
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail(f"Run {run_id} did not start")


def test_arms_overlap_and_hold_the_controller_until_both_exit(app, monkeypatch):
    entered = {arm: Event() for arm in ("left", "right")}
    release = {arm: Event() for arm in entered}
    finished = Event()

    def move_pose(_robot, arm, *args, **kwargs):
        entered[arm.value].set()
        assert release[arm.value].wait(5)

    def observe(event):
        if event.event_type is ExecutionEventType.SUCCEEDED:
            finished.set()

    monkeypatch.setattr(SimulatedRobotSystem, "move_to_pose", move_pose)
    try:
        first = run(app, "left", "one", listener=observe)
        assert entered["left"].wait(3)
        with pytest.raises(TaskServiceError, match="arm:left") as error:
            run(app, "left", "conflict")
        assert error.value.code == "busy"
        second = run(app, "right", "two")
        assert entered["right"].wait(3)
        assert first["run_id"] != second["run_id"]
        assert app.execution.snapshot().active_run_ids == (first["run_id"], second["run_id"])
        assert run(app, "left", "one")["duplicate"] is True
        with pytest.raises(TaskServiceError, match="上限") as capacity:
            run(app, "delay", "three")
        assert capacity.value.code == "busy"
        with pytest.raises(ExecutionAlreadyRunningError):
            app.execution.start_entries([wait_step()], origin="gui")
        release["left"].set()
        assert finished.wait(3)
        assert app.saved_tasks.get_run(first["run_id"], "owner")["status"] == "succeeded"
        assert app.execution.snapshot().run_id == second["run_id"]
        assert app.resources.owner_of(ROBOT_SYSTEM) == "execution:" + second["run_id"]
        with pytest.raises(ResourceBusyError):
            app.resources.acquire("teaching", [ROBOT_SYSTEM])
    finally:
        for gate in release.values():
            gate.set()
    assert app.execution.wait(3).state is ExecutionState.SUCCEEDED
    assert app.resources.snapshot() == {}
    # Rejected requests didn't consume their idempotency key.
    assert not run(app, "left", "conflict")["duplicate"]
    assert app.execution.wait(3).state is ExecutionState.SUCCEEDED


def test_exclusive_manual_lease_rejects_without_spending_a_request_id(app):
    with app.resources.acquire("teaching", [ROBOT_SYSTEM]):
        with pytest.raises(TaskServiceError) as error:
            run(app, "left", "retry")
        assert error.value.code == "busy"
        assert not app.execution.snapshot().active
    assert not run(app, "left", "retry")["duplicate"]
    assert app.execution.wait(3).state is ExecutionState.SUCCEEDED


def test_controller_without_dual_motion_remains_exclusive(app, monkeypatch):
    runtime = app.execution._manager._engine._device_runtime
    find = runtime.find_by_capability
    monkeypatch.setattr(
        runtime,
        "find_by_capability",
        lambda cap: () if cap is DeviceCapability.PARALLEL_ARM_MOTION else find(cap),
    )
    save(app, "reserve-left", wait_step(), move("later-left", "左"))
    first = run(app, "reserve-left", "one")
    with pytest.raises(TaskServiceError, match=ROBOT_SYSTEM) as error:
        run(app, "right", "two")
    assert error.value.code == "busy"
    app.saved_tasks.cancel_run(first["run_id"], "owner")
    assert app.execution.wait(3).state is ExecutionState.CANCELLED


@pytest.mark.parametrize("fail_first", [False, True])
def test_simultaneous_runs_have_independent_callbacks_outputs_and_failure(
    app, monkeypatch, fail_first
):
    both_started = Barrier(2, timeout=4)
    first_finished = Event()
    events = {"a": [], "b": []}

    def measure(_kind, _params, context):
        both_started.wait()
        if context.action_name == "a" and fail_first:
            return ActionHandlerResult.succeeded()  # required output is missing
        if context.action_name == "b":
            assert first_finished.wait(4)
        return ActionHandlerResult.succeeded(outputs={"value": context.action_name})

    def observe(event):
        events["a"].append(event)
        if event.event_type in (ExecutionEventType.FAILED, ExecutionEventType.SUCCEEDED):
            first_finished.set()

    monkeypatch.setattr(app.execution._manager._engine._handler_registry, "execute", measure)
    for name in events:
        save(app, name, replace(wait_step(name), output=NodeOutput("measurement", "/value")))
    a = run(app, "a", "one", listener=observe)["run_id"]
    b = run(app, "b", "two", listener=events["b"].append)["run_id"]
    assert not app.execution.wait(6).active
    for name, uid in (("a", a), ("b", b)):
        assert {event.run_id for event in events[name]} == {uid}
        receipt = app.saved_tasks.get_run(uid, "owner")
        if name == "a" and fail_first:
            assert receipt["status"] == "failed"
            assert receipt["result"]["code"] == "invalid_output"
            assert not receipt["result"]["outputs_complete"]
        else:
            assert receipt["status"] == "succeeded"
            assert receipt["result"]["outputs"] == {"measurement": name}
            assert receipt["result"]["outputs_complete"]


def test_nested_future_claim_conflicts_before_motion(app):
    save(
        app,
        "later",
        wait_step(),
        LoopBlock("loop", [SubworkflowBlock("child", "child", [move("later-left", "左")])], 2),
    )
    first = run(app, "later", "one")
    with pytest.raises(TaskServiceError, match="arm:left") as error:
        run(app, "left", "two")
    assert error.value.code == "busy"
    assert app.saved_tasks.cancel_run(first["run_id"], "owner")["status"] == "cancel_requested"
    assert app.execution.wait(3).state is ExecutionState.CANCELLED


def test_stop_all_covers_both_runs_and_rejects_submission_during_cleanup(app):
    ids = {run(app, "delay", key)["run_id"] for key in ("a", "b")}
    errors = []

    def try_submit():
        try:
            run(app, "delay", "while-stopping")
        except TaskServiceError as exc:
            errors.append(exc.code)

    app.safety.register_control_session("test", try_submit)
    report = app.safety.stop(StopMode.EMERGENCY)
    assert errors == ["busy"]
    assert not report.execution_after.active
    assert set(report.to_dict()["execution"]["requested_run_ids"]) == ids
    assert all(app.saved_tasks.get_run(uid, "owner")["status"] == "cancelled" for uid in ids)


def test_incomplete_global_stop_blocks_new_work_until_the_sdk_returns(app, monkeypatch):
    entered, release = Event(), Event()

    def blocking_move(_robot, *args, **kwargs):
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(SimulatedRobotSystem, "move_to_pose", blocking_move)
    try:
        left = run(app, "left", "one")["run_id"]
        assert entered.wait(3)
        report = app.safety.stop(StopMode.QUICK, wait_timeout_seconds=0.05)
        assert not report.complete
        assert report.to_dict()["execution"]["remaining_run_ids"] == [left]
        with pytest.raises(TaskServiceError) as rejected:
            run(app, "right", "two")
        assert rejected.value.code == "busy"
        assert app.resources.owner_of(ROBOT_SYSTEM) == f"execution:{left}"
    finally:
        release.set()
    assert app.execution.wait(3).state is ExecutionState.CANCELLED
    assert not run(app, "right", "two")["duplicate"]
    assert app.execution.wait(3).state is ExecutionState.SUCCEEDED


def test_tcp_one_connection_controls_two_runs_and_receives_both_final_events(app):
    async def scenario():
        access = ServerAccessController("", security_enabled=False, control_lease_seconds=30)
        server = RobotTcpServer(
            TaskApi(app.saved_tasks, access, execution=app.execution, safety=app.safety),
            replace(ApplicationSettings.defaults().server, tcp_port=0, max_concurrent_tasks=2),
            authentication_configured=False,
        )
        await server.start()
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", int(server.endpoint.rsplit(":", 1)[1])
        )
        events = []

        async def receive():
            return json.loads(await asyncio.wait_for(reader.readline(), 4))

        async def send(command, key, **params):
            request = dict(version=1, request_id=key, command=command, **params)
            writer.write(json.dumps(request).encode() + b"\n")
            await writer.drain()
            while True:
                frame = await receive()
                if "event" in frame:
                    events.append(frame)
                    continue
                assert frame["request_id"] == key
                return frame

        try:
            assert (await send("control.acquire", "control"))["ok"]
            a = (await send("task.run", "one", task="delay"))["run_id"]
            b = (await send("task.run", "two", task="delay"))["run_id"]
            await wait_running(send, "run.status", a, b)
            assert (await send("task.run", "one", task="delay"))["duplicate"]
            assert (await send("execution.pause", "ambiguous"))["error"][
                "code"
            ] == "invalid_execution_state"
            assert (await send("execution.pause", "pause", run_id=a))["run_id"] == a
            assert (await send("run.status", "status1", run_id=a))["status"] == "paused"
            assert (await send("run.status", "status2", run_id=b))["status"] == "running"
            assert (await send("execution.resume", "resume", run_id=a))["run_id"] == a
            assert (await send("run.cancel", "cancel2", run_id=b))["ok"]
            assert (await send("run.status", "still", run_id=a))["status"] == "running"
            assert (await send("run.cancel", "cancel1", run_id=a))["ok"]
            while sum(e["event"] == "run.finished" for e in events) < 2:
                events.append(await receive())
            assert {
                (e["run_id"], e["execution_request_id"], e["status"])
                for e in events
                if e["event"] == "run.finished"
            } == {
                (a, "one", "cancelled"),
                (b, "two", "cancelled"),
            }
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()
        assert not server._watchers

    asyncio.run(scenario())


@pytest.mark.parametrize("other, expected_code", [("right", 0), ("left", 1)])
def test_example_client_waits_for_accepted_runs_even_on_conflict(
    app, monkeypatch, other, expected_code
):
    release = Event()

    def move_pose(_robot, arm, *args, **kwargs):
        if arm.value == "left":
            assert release.wait(8)

    monkeypatch.setattr(SimulatedRobotSystem, "move_to_pose", move_pose)

    async def scenario():
        access = ServerAccessController("", security_enabled=False, control_lease_seconds=30)
        server = RobotTcpServer(
            TaskApi(app.saved_tasks, access),
            replace(app.settings.server, tcp_host="127.0.0.1", tcp_port=0),
            authentication_configured=False,
        )
        await server.start()
        script = Path(__file__).resolve().parents[1] / "examples/network/tcp-task-client.py"
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(script),
            "--port",
            server.endpoint.rsplit(":", 1)[1],
            "--parallel",
            "left",
            other,
            env={
                **os.environ,
                "SERVER_AUTH_TOKEN": "",
                "WEBSOCKET_AUTH_TOKEN": "",
                "PYTHONIOENCODING": "utf-8",
            },
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            frames = []
            while line := await asyncio.wait_for(process.stdout.readline(), 6):
                frame = json.loads(line)
                frames.append(frame)
                if not frame.get("ok", True) or frame.get("event") == "run.finished":
                    release.set()
            assert await process.wait() == expected_code, await process.stderr.read()
            accepted = {f["run_id"] for f in frames if f.get("ok") and f.get("run_id")}
            assert len(accepted) == 2 - expected_code
            assert {f["run_id"] for f in frames if f.get("event") == "run.finished"} == accepted
            if expected_code:
                assert [f["error"]["code"] for f in frames if "error" in f] == ["busy"]
        finally:
            release.set()
            await server.stop()
            if process.returncode is None:
                await asyncio.wait_for(process.wait(), 6)

    asyncio.run(scenario())


@pytest.mark.parametrize("first_transport", ["tcp", "websocket"])
def test_websocket_controls_one_saved_run_and_leaves_the_other_running(app, first_transport):
    class Socket:
        def __init__(self):
            self.messages = []

        async def send(self, frame):
            self.messages.append(json.loads(frame))

    async def scenario():
        access = ServerAccessController("key", security_enabled=True, control_lease_seconds=30)
        server = RobotWebSocketServer(
            app,
            security_enabled=True,
            auth_token="key",
            access_controller=access,
        )
        socket = Socket()
        client_id = server._register_client(socket, "local")
        access.authenticate(client_id, "key")

        async def send(action, request_id, **params):
            await server._dispatch(
                socket,
                {
                    "api_version": "2.0",
                    "action": action,
                    "request_id": request_id,
                    **params,
                },
            )
            return next(
                msg for msg in reversed(socket.messages) if msg.get("request_id") == request_id
            )

        if first_transport == "tcp":
            access.register("tcp", "local", control_cleanup=False)
            access.authenticate("tcp", "key")
            access.acquire_control("tcp")
            api = TaskApi(app.saved_tasks, access)
            a = api.dispatch(ServerRequest("tcp", "one", "task.run", {"task": "delay"}, "tcp"))[
                "run_id"
            ]
            assert (await send("run_status", "observe", run_id=a))["execution_request_id"] == "one"
            assert (await send("stop", "denied", run_id=a))["code"] == "control_required"
            assert (await send("acquire_control", "other"))["code"] == "control_busy"
            assert access.release_control("tcp")
            access.acquire_control(client_id)
            original = await send("execute_task", "one", name="delay")
            assert original["duplicate"] and original["run_id"] == a
        else:
            access.acquire_control(client_id)
            a = (await send("execute_task", "one", name="delay"))["run_id"]
        b = (await send("execute_task", "two", name="delay"))["run_id"]
        assert a != b
        await wait_running(send, "run_status", a, b)
        assert (await send("execute_task", "three", name="delay"))["code"] == "busy"
        with pytest.raises(TaskServiceError) as denied:
            app.saved_tasks.cancel_run(a, "another-user")
        assert denied.value.code == "run_not_found"
        assert (await send("stop", "missing"))["code"] == "invalid_execution_state"
        assert (await send("pause", "missing-pause"))["code"] == "invalid_execution_state"
        assert (await send("pause", "p", run_id=b))["status"] == "pause_requested"
        assert (await send("resume", "missing-resume"))["code"] == "invalid_execution_state"
        assert (await send("run_status", "q1", run_id=b))["status"] == "paused"
        assert (await send("run_status", "q2", run_id=a))["status"] == "running"
        assert (await send("stop", "s1", run_id=a))["run_id"] == a
        assert (await send("resume", "r", run_id=b))["status"] == "resume_requested"
        assert (await send("stop", "s2", run_id=b))["run_id"] == b
        assert not (await asyncio.to_thread(app.execution.wait, 3)).active
        assert (await send("run_status", "final", run_id=a))["status"] == "cancelled"
        access.clear()

    asyncio.run(scenario())
