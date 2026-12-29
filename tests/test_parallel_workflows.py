"""Offline contracts for dual-arm workflow validation and execution."""

from dataclasses import replace
from threading import Barrier, Event
from unittest.mock import patch

import pytest

from src.application import create_application_services
from src.application.workflow_compiler import WorkflowCompilationError
from src.configuration.end_effectors import (
    EndEffectorConnection, EndEffectorMount, EndEffectorSettings, EndEffectorTool,
)
from src.configuration.settings import ApplicationSettings, CameraProfile
from src.devices.runtime.arm_models import RobotOperationError
from src.devices.runtime.factory import create_device_runtime
from src.devices.runtime.fakes import SimulatedRobotSystem
from src.devices.runtime.ids import ROBOT_SYSTEM
from src.devices.runtime.models import DeviceCapability
from src.domain.execution_context import ExecutionContext, VisionRelocalizationState
from src.domain.execution_plan import ExecutionPlan
from src.domain.models import (
    ActionDefinition, ActionType, LoopBlock, ParallelBlock, ParallelBranch,
    SequenceItem, SubworkflowBlock,
)
from src.domain.parallel_resources import ParallelResourceValidator
from src.domain.workflow import WorkflowDocument
from src.execution import (
    ExecutionAlreadyRunningError, ExecutionEventType, ExecutionState, ParallelResourceConflictError,
)


@pytest.fixture
def services(tmp_path):
    defaults = ApplicationSettings.defaults()
    settings = replace(
        defaults,
        data=replace(defaults.data, robot_data_dir=str(tmp_path / "data")),
        vision=replace(
            defaults.vision,
            vision_relocalization_stations_file=str(tmp_path / "stations.json"),
        ),
        robot=replace(defaults.robot, provider="tianji"),
    )
    services = create_application_services(settings, simulation=True)
    yield services
    if services.execution.snapshot().active:
        services.execution.cancel()
        services.execution.wait(3)


def action(name, kind, params):
    return SequenceItem(name, ActionDefinition(
        name, name, kind, params, robot_profile_id="tianji-tianji-dual"
    ))


def move(name, arm):
    return action(name, ActionType.MOVE, {
        "目标": "机械臂", "臂": arm, "模式": "move_l", "点位": [0.0] * 6,
    })


def fork(*children, uid="parallel"):
    return ParallelBlock(
        uid, [ParallelBranch(f"{uid}-{i}", [child]) for i, child in enumerate(children)]
    )


def document(*entries):
    return WorkflowDocument.from_entries(
        workflow_id="wf", name="wf", revision=0, entries=entries,
        robot_profile_id="tianji-tianji-dual",
    )


def test_nested_collision_blocks_save_compile_submit_but_not_draft(services):
    task = fork(
        SubworkflowBlock("sub", "取管", [LoopBlock("loop", [move("靠近", "左")], 3)]),
        move("返回", "左"),
    )
    original = document(move("初始", "右"))
    services.composition.save_workflow("wf", original, origin="test")
    invalid = document(task)
    services.composition.save_workflow_draft(invalid)
    assert services.composition.load_workflow_draft().to_entries()[0].uuid == task.uuid
    with pytest.raises(ValueError, match="左机械臂.*取管.*靠近.*返回"):
        services.composition.save_workflow("wf", invalid, origin="test")
    assert services.composition.load_workflow("wf").revision == 1
    with pytest.raises(ValueError, match="左机械臂"):
        services.composition.save_task("copy", [task], origin="websocket")
    with pytest.raises(WorkflowCompilationError, match="左机械臂"):
        services.workflow_compiler.compile(invalid)
    with pytest.raises(ParallelResourceConflictError, match="左机械臂"):
        services.execution.start(ExecutionPlan.from_entries([task]), origin="test")
    assert not services.execution.snapshot().active


@pytest.mark.parametrize(("entry", "message"), [
    (LoopBlock("empty", [], 2), "循环块至少需要一个子节点"),
    (LoopBlock("loop", [ParallelBlock("p", [
        ParallelBranch("a", [move("filled", "左")]), ParallelBranch("b", [], "右臂回位"),
    ])], 2), "并行分支不能为空：右臂回位"),
    (fork(move("filled", "右"), LoopBlock("empty", [], 3)), "循环块至少需要一个子节点"),
])
def test_empty_editor_slots_are_only_allowed_in_drafts(services, entry, message):
    original = document(move("initial", "左"))
    services.composition.save_workflow("wf", original, origin="test")
    draft = document(SubworkflowBlock("sub", "子任务", [entry]))
    services.composition.save_workflow_draft(draft)
    assert services.composition.load_workflow_draft().to_entries() == draft.to_entries()
    with pytest.raises(ValueError, match=message):
        services.composition.save_workflow("wf", draft, origin="test")
    assert services.composition.load_workflow("wf").to_entries() == original.to_entries()
    with pytest.raises(WorkflowCompilationError, match=message):
        services.workflow_compiler.compile(draft)


def test_only_measured_meniscus_nodes_claim_the_camera_in_parallel(services):
    kind = ActionType.VISION_MENISCUS
    mock_a = action("mock-a", kind, {"simulate_detection": True})
    mock_b = action(
        "mock-b", kind,
        {"simulate_detection": True, "simulation_result": "refill", "camera_name": "right"},
    )
    real = action("measured", kind, {"camera_name": "right"})
    plan = services.workflow_compiler.compile(document(fork(mock_a, mock_b))).plan
    assert services.execution.required_resources(plan) == ()
    assert services.execution.start(plan, origin="test").wait(3).state is ExecutionState.SUCCEEDED
    mixed = services.workflow_compiler.compile(document(fork(mock_a, real))).plan
    assert services.execution.required_resources(mixed) == ("camera",)
    with pytest.raises(WorkflowCompilationError, match="相机"):
        second = action("camera-b", kind, {"simulate_detection": False, "camera_name": "right"})
        services.workflow_compiler.compile(document(fork(real, second)))


def test_two_arms_overlap_but_join_before_next_step_and_keep_one_lease(services):
    parallel = fork(
        SubworkflowBlock("sub-a", "左", [move("left", "左")]),
        SubworkflowBlock("sub-b", "右", [move("right", "右")]),
    )
    plan = services.workflow_compiler.compile(document(parallel, move("after", "左"))).plan
    assert services.execution.required_resources(plan) == (ROBOT_SYSTEM,)
    both = Barrier(2, timeout=3)
    calls = []

    def move_pose(_robot, arm, *args, **kwargs):
        if len(calls) >= 2:
            assert sorted(calls) == ["end:left", "end:right", "start:left", "start:right"]
            calls.append("after")
            return
        calls.append(f"start:{arm.value}")
        both.wait()
        calls.append(f"end:{arm.value}")

    with patch.object(SimulatedRobotSystem, "move_to_pose", move_pose):
        result = services.execution.start(plan, origin="test").wait(5)
    assert result.state is ExecutionState.SUCCEEDED, result.error
    assert calls[-1] == "after"


def test_failure_keeps_lease_until_blocked_peer_returns_and_skips_next_motion(services):
    parallel = fork(move("left", "左"), move("right", "右"))
    parallel.branches[1].items.append(move("should-not-start", "右"))
    plan = ExecutionPlan.from_entries([parallel, move("after", "左")])
    both = Barrier(2, timeout=3)
    failed, release = Event(), Event()
    calls = []

    def move_pose(_robot, arm, *args, **kwargs):
        calls.append(arm.value)
        both.wait()
        if arm.value == "left":
            raise RobotOperationError("move_to_pose", arm, detail="rejected")
        assert release.wait(5)

    def observe(event):
        if event.event_type is ExecutionEventType.PARALLEL_BRANCH_FAILED:
            failed.set()

    with patch.object(SimulatedRobotSystem, "move_to_pose", move_pose):
        run = services.execution.start(plan, origin="test", listener=observe)
        try:
            assert failed.wait(4)
            assert services.resources.owner_of(ROBOT_SYSTEM) == f"execution:{run.run_id}"
            with pytest.raises(ExecutionAlreadyRunningError):
                services.execution.start(plan, origin="another")
        finally:
            release.set()
        result = run.wait(5)
    assert result.state is ExecutionState.FAILED
    assert sorted(calls) == ["left", "right"]
    assert services.resources.owner_of(ROBOT_SYSTEM) is None
    retry = services.execution.start_entries([move("retry", "右")], origin="test")
    assert retry.wait(5).state is ExecutionState.SUCCEEDED


@pytest.mark.parametrize(("kind", "params"), [
    (ActionType.MANIPULATE, {"执行器": "夹爪", "arm": "left"}),
    (ActionType.MANIPULATE, {"执行器": "吸液枪", "arm": "left"}),
    (ActionType.MANIPULATE, {"执行器": "快换手", "arm": "left"}),
    (ActionType.TRAJECTORY, {"robot": "robot1"}),
    (ActionType.VISION_RELOCALIZE, {"arm": "left"}),
    (ActionType.VISION_CAPTURE, {"目标机械臂": "robot1"}),
    (ActionType.MOVE, {"目标": "机械臂相对", "臂": "左"}),
    (ActionType.MOVE, {"目标": "身体"}),
    (ActionType.BASE_MOVE, {}),
    (ActionType.CHANGE_GUN, {"arm": "right", "Operation": "取"}),
    (ActionType.CENTRIFUGE_TRANSFER, {"arm": "left"}),
    (ActionType.SHAKER_TRANSFER, {"arm": "left", "station_id": "test"}),
    (ActionType.MOVE, {"目标": "阵列孔位", "rack": "r1"}),
])
def test_collision_normalizes_every_arm_selector(kind, params):
    validator = ParallelResourceValidator(rack_arms_reader=lambda: {"r1": "left"})
    task = fork(move("第一步", "左"), action("第二步", kind, params))
    assert validator.check_entries([task])[0].resource_id == "arm:left"


def test_conflict_in_outer_block_includes_nested_branch_path():
    inner = fork(move("a", "左"), move("b", "右"), uid="inner")
    conflict, = ParallelResourceValidator().check_entries([fork(inner, move("c", "右"))])
    assert conflict.first.node_ids == ("parallel", "inner", "b")
    assert conflict.second.node_ids == ("parallel", "c")
    assert conflict.resource_id == "arm:right"


def test_no_cross_join_or_same_branch_false_positive():
    left = SubworkflowBlock("left", "left", [move("a", "左"), move("b", "左")])
    first = fork(left, move("c", "右"))
    second = fork(move("d", "右"), move("e", "左"), uid="second")
    assert not ParallelResourceValidator().check_entries([first, second])


def test_every_conflicting_action_is_highlighted_once_even_in_a_loop():
    left = SubworkflowBlock("sub", "取料", [
        move("准备", "左"),
        LoopBlock("loop", [move("靠近", "左")], 50),
    ])
    task = fork(left, move("回位", "左"))
    conflict, = ParallelResourceValidator().check_entries([task])
    assert conflict.first.node_ids == ("parallel", "sub", "准备", "loop", "靠近")
    assert "等 2 个动作" in conflict.message


@pytest.mark.parametrize(("provider", "enabled", "block", "expected"), [
    ("tianji", False, 1, False),
    ("tianji", True, 0, False),
    ("tianji", True, 1, True),
    ("realman", True, 1, False),
])
def test_parallelism_needs_provider_opt_in_and_blocking_mode(provider, enabled, block, expected):
    defaults = ApplicationSettings.defaults()
    settings = replace(
        defaults,
        robot=replace(defaults.robot, provider=provider, move_block=block),
        robot_tianji=replace(defaults.robot_tianji, parallel_arm_motion=enabled),
        vision=replace(defaults.vision, cameras=(CameraProfile("test", "opencv", "0"),)),
    )
    # Registration only: querying capabilities must never connect to the controller.
    runtime = create_device_runtime(settings, simulation=False)
    supported = runtime.find_by_capability(DeviceCapability.PARALLEL_ARM_MOTION)
    assert (ROBOT_SYSTEM in supported) is expected


def test_different_arms_cannot_bypass_shared_tool_connection():
    defaults = ApplicationSettings.defaults()
    arms = ("left", "right")
    settings = replace(
        defaults, robot=replace(defaults.robot, provider="tianji"),
        end_effectors=EndEffectorSettings(
            connections=(EndEffectorConnection("bus", "COM90"),),
            tools=tuple(
                EndEffectorTool(arm, "gripper", "zhixing", connection="bus", station=i)
                for i, arm in enumerate(arms, 1)
            ),
            mounts=tuple(EndEffectorMount(arm, "fixed", tool=arm) for arm in arms),
        ),
    )
    app = create_application_services(settings, simulation=True)
    task = fork(*(action(arm, ActionType.MANIPULATE, {
        "执行器": "夹爪", "arm": arm, "操作": "开",
    }) for arm in arms))
    with pytest.raises(ParallelResourceConflictError, match="connection:bus"):
        app.execution.start(ExecutionPlan.from_entries([task]), origin="test")
    assert not app.execution.snapshot().active


def test_nested_vision_state_is_private_until_each_join():
    context = ExecutionContext()
    context.set_vision_state(VisionRelocalizationState("s", "left", [[1.0]]))
    left, right = context.fork(), context.fork()
    with context.use_branch(left):
        context.get_vision_state("s", "left").marker_pose[0][0] = 2.0
        inner = context.fork()
        with context.use_branch(inner):
            context.set_vision_state(VisionRelocalizationState("s", "left", [[3.0]]))
        assert context.get_vision_state("s", "left").marker_pose == [[2.0]]
        context.merge(inner)
        assert context.get_vision_state("s", "left").marker_pose == [[3.0]]
    with context.use_branch(right):
        assert context.get_vision_state("s", "left").marker_pose == [[1.0]]
    assert context.get_vision_state("s", "left").marker_pose == [[1.0]]
    context.merge(left)
    context.merge(right)
    assert context.get_vision_state("s", "left").marker_pose == [[3.0]]


def test_two_racks_keep_separate_reservations_and_recheck_bindings_on_run(services):
    racks = services.racks
    racks.directory.mkdir(parents=True, exist_ok=True)
    catalog = racks.directory / "stations.toml"
    spec = "[specs.s]\nrows=2\ncolumns=2\n"
    children = []
    for station, arm in (("left", "左"), ("right", "右")):
        corners = []
        for index, (x, y) in enumerate(((0, 0), (0, 0.02), (0.02, 0), (0.02, 0.02))):
            item = move(f"{station}-{index}", arm)
            item.definition.parameters["点位"][:2] = [x, y]
            services.composition.create_action(item.definition, origin="test")
            corners.append(item.definition.name)
        spec += (
            f"[stations.{station}]\narm='{station}'\nspec='s'\n"
            f"clearance_mm=30\ncorner_actions={corners!r}\n"
        )
        steps = [action(f"{station}-{stage}", ActionType.MOVE, {
            "目标": "阵列孔位", "rack": station, "stage": stage, "direction": "放管",
        }) for stage in ("预留", "到孔上方", "下探", "抬升", "完成")]
        children.append(SubworkflowBlock(station, station, steps))
    catalog.write_text(spec, encoding="utf8")
    for station in ("left", "right"):
        racks.initialize(station, racks.geometry(station), set())
    task = document(LoopBlock("two-rounds", [fork(*children)], 2))
    services.composition.save_workflow("双架", task, origin="test")
    plan = services.workflow_compiler.compile(task).plan
    both = Barrier(2, timeout=3)
    with patch.object(SimulatedRobotSystem, "move_to_pose", side_effect=lambda *a, **kw: both.wait()):
        result = services.execution.start(plan, origin="test").wait(6)
    assert result.state is ExecutionState.SUCCEEDED, result.error
    for station in ("left", "right"):
        slots, pending = racks.status(station)
        assert slots.count("1") == 2 and pending is None
    # A changed catalog must not silently turn an already-saved job into a same-arm run.
    catalog.write_text(spec.replace("arm='right'", "arm='left'"), encoding="utf8")
    with pytest.raises(ParallelResourceConflictError, match="左机械臂"):
        services.execution.start(plan, origin="test")
    with pytest.raises(ValueError, match="左机械臂"):
        services.composition.save_workflow("双架副本", task, origin="test")


def test_branch_must_complete_its_transfer_before_join(services):
    racks = services.racks
    racks.directory.mkdir(parents=True, exist_ok=True)
    (racks.directory / "stations.toml").write_text("[stations.r]\narm='left'\n", encoding="utf8")
    reserve = action("预留", ActionType.MOVE, {
        "目标": "阵列孔位", "rack": "r", "stage": "预留", "direction": "放管",
    })
    plan = ExecutionPlan.from_entries([fork(reserve, move("other", "右"))])
    with pytest.raises(ValueError, match="试管架取放未完成"):
        services.execution.start(plan, origin="test")
    assert not racks.database.exists()
