from __future__ import annotations

from functools import partial
import logging

from ..configuration.data_paths import ApplicationDataPaths
from ..configuration.runtime_paths import application_root
from ..configuration.settings import ApplicationSettings, DataCollectionSettings
from ..persistence.storage import JsonCompositionRepository
from ..persistence.trajectory_storage import TrajectoryStorage
from ..persistence.vision_station_storage import VisionStationStorage
from ..persistence.task_run_journal import TaskRunJournal
from ..devices import (
    ArmTelemetryReader,
    DepthCameraSource,
    ResourceArbiter,
    resolve_camera_provider,
)
from ..devices.runtime.factory import create_device_runtime
from ..devices.runtime.ids import CAMERA
from ..execution.engine import ActionEngine
from ..execution.manager import ExecutionManager
from ..llm import LLMRegistry
from ..localization import (
    NullExternalLocalizationProvider,
    UdpExternalLocalizationProvider,
)
from ..skill_system import SkillEngine
from .camera_access import CameraAccessService
from .balance import register_balance_reader
from ..domain.execution_context import ExecutionContext
from ..vision.service import VisionService
from ..vision.simulation import VisionPipelineFixture
from ..vision.models import vision_configuration
from .command_runtime import CommandRuntime
from .command_catalog import CommandCatalog
from .composition import CompositionService
from .data_collection import (
    DataCollectionRecorder,
    DataCollectionService,
)
from .external_localization import ExternalLocalizationService
from .safety import SafetyService
from .services import (
    ApplicationServices,
    DeviceManagementService,
    ExecutionService,
    ManualControlService,
    RobotQueryService,
    TrajectoryTeachingService,
)
from .teleoperation import TeleoperationService
from .workflow_editing import WorkflowEditingSession
from .workflow_compiler import WorkflowCompiler
from .workflow_preflight import WorkflowPreflightService
from .saved_tasks import SavedTaskService
from .shaker_choices import ShakerChoices
from ..persistence.hole_inventory import ShakerInventory
from ..persistence.tube_racks import TubeRacks
from ..persistence.user_frames import UserFrames
from ..execution.handlers.centrifuge import CentrifugePoints
from ..execution.handlers.shaker import load_shaker_stations


logger = logging.getLogger(__name__)


def create_application_services(
    settings: ApplicationSettings,
    *,
    simulation: bool,
) -> ApplicationServices:
    robot_profile_id = settings.robot_profile_id()
    data_paths = ApplicationDataPaths.from_settings(
        settings.data,
        robot_profile_id,
    )
    station_storage = VisionStationStorage(
        application_root() / settings.vision.vision_relocalization_stations_file,
        configuration=vision_configuration(settings.vision),
    )
    station_storage.load_profiles()
    composition = CompositionService(
        JsonCompositionRepository(
            robot_profile_id=robot_profile_id,
            actions_directory=data_paths.actions_directory,
            workflows_directory=data_paths.workflows_directory,
            workflow_drafts_directory=data_paths.workflow_drafts_directory,
        )
    )
    workflow_editing = WorkflowEditingSession(composition)
    device_runtime = create_device_runtime(settings, simulation=simulation)
    resources = ResourceArbiter()
    camera_provider = None if simulation else resolve_camera_provider(settings.vision)
    llm = LLMRegistry.from_settings(
        settings.llm,
        settings.secrets,
        settings.llm_providers,
        model_routing=settings.model_routing,
    )
    camera_access = CameraAccessService(
        device_runtime,
        resources,
        configured_cameras=tuple(
            {
                "serial": profile.device_id,
                "name": profile.name,
                "label": profile.display_label,
                "required": profile.required,
                "roles": profile.roles,
            }
            for profile in settings.vision.cameras
        ),
        probe=(
            None
            if camera_provider is None
            else lambda timeout, attempts: camera_provider.probe(
                settings.vision,
                timeout,
                attempts,
            )
        ),
        probe_timeout_seconds=settings.vision.camera_probe_timeout_seconds,
        probe_max_attempts=settings.vision.camera_probe_max_attempts,
        idle_timeout_seconds=settings.vision.camera_idle_timeout_seconds,
    )
    register_balance_reader(
        device_runtime,
        camera_access,
        llm,
        settings.vision,
        simulation=simulation,
    )
    localization_provider = (
        NullExternalLocalizationProvider()
        if simulation
        else UdpExternalLocalizationProvider(settings.localization)
    )
    external_localization = ExternalLocalizationService(localization_provider)
    execution_context = ExecutionContext()
    vision_fixture = VisionPipelineFixture() if simulation else None
    vision = VisionService(
        settings.vision,
        execution_context,
        capture_pipeline=vision_fixture.capture if vision_fixture else None,
        meniscus_pipeline=vision_fixture.measure_meniscus if vision_fixture else None,
        relocalization_pipeline=(vision_fixture.relocalize if vision_fixture else None),
        station_storage=station_storage,
    )
    frames = UserFrames.for_profile(data_paths.profile_root, simulation)
    racks = TubeRacks(data_paths.profile_root / "racks", composition.list_actions, simulation=simulation, frames=frames)
    centrifuge_points = {}
    centrifuge_file = data_paths.profile_root / "centrifuge" / "points.toml"
    for arm in ("left", "right"):
        try:
            centrifuge_points[arm] = CentrifugePoints.from_file(
                centrifuge_file,
                composition.list_actions(),
                arm=arm,
            )
        except (OSError, TypeError, ValueError) as exc:
            # Point files are optional profile data.  A missing or stale file
            # must not prevent the application from starting; the action will
            # report the exact missing point when a centrifuge stage runs.
            logger.warning("Unable to load centrifuge points for %s: %s", arm, exc)
            centrifuge_points[arm] = CentrifugePoints({})
    shaker_stations = {}
    shaker_load_error = ""
    shaker_file = data_paths.profile_root / "shakers" / "stations.toml"
    try:
        shaker_stations = load_shaker_stations(
            shaker_file,
            composition.list_actions(),
        )
    except (OSError, TypeError, ValueError) as exc:
        shaker_load_error = str(exc)
        logger.warning("Unable to load shaker stations: %s", exc)
    shaker_inventory = ShakerInventory(
        shaker_file.parent,
        {key: station.inventory_layout() for key, station in shaker_stations.items()},
        simulation=simulation,
    )
    engine = ActionEngine(
        device_runtime,
        settings.execution,
        settings.devices,
        settings.vision,
        external_localization.latest,
        execution_context,
        vision,
        camera_runtime=None if simulation else camera_access,
        tube_racks=racks,
        user_frames=frames,
        rack_velocity=settings.robot.move_velocity,
        robot_profile_id=robot_profile_id,
        centrifuge_points=centrifuge_points,
        shaker_stations=shaker_stations,
        shaker_inventory=shaker_inventory,
    )
    manager = ExecutionManager(
        engine=engine,
        resource_arbiter=resources,
        execution_resources=engine.required_resources,
    )
    execution = ExecutionService(
        manager,
        robot_profile_id=robot_profile_id,
    )
    skill_engine = SkillEngine(robot_profile_id=robot_profile_id)
    if data_paths.skills_directory.is_dir():
        skill_engine.load_skills(str(data_paths.skills_directory))
    workflow_compiler = WorkflowCompiler(
        expected_robot_profile_id=robot_profile_id,
    )
    command_catalog = CommandCatalog(
        composition,
        skill_engine,
        settings.runtime,
    )
    commands = CommandRuntime(
        execution=execution,
        skill_engine=skill_engine,
        composition=composition,
        workflow_compiler=workflow_compiler,
        catalog=command_catalog,
        robot_profile_id=robot_profile_id,
        preview_ttl_s=settings.runtime.command_preview_ttl_seconds,
    )
    manual_control = ManualControlService(device_runtime, resources)
    teleoperation = TeleoperationService(device_runtime, resources)
    robot_query = RobotQueryService(device_runtime)
    trajectory_teaching = TrajectoryTeachingService(
        device_runtime,
        resources,
        TrajectoryStorage(data_paths.trajectories_directory),
    )
    safety = SafetyService(
        execution,
        device_runtime,
        teleoperation,
        trajectory_teaching,
        wait_timeout_seconds=settings.execution.safety_stop_wait_timeout_seconds,
    )
    devices = DeviceManagementService(
        device_runtime,
        resources,
        safety,
        availability_providers={
            CAMERA: lambda: camera_access.status().available,
        },
    )
    workflow_preflight = WorkflowPreflightService(
        execution, devices, shaker_inventory=shaker_inventory
    )
    saved_tasks = SavedTaskService(
        composition,
        workflow_compiler,
        workflow_preflight,
        execution,
        TaskRunJournal(
            data_paths.profile_root / "runtime" / "task-runs.sqlite3",
            max_records=settings.server.task_history_max_records,
            retention_seconds=settings.server.task_history_retention_seconds,
        ),
        allowlist=settings.server.task_allowlist,
        racks=racks,
        shakers=shaker_stations,
        shaker_inventory=shaker_inventory,
        inventory_history_limit=settings.server.task_history_max_records,
        inventory_retention_seconds=settings.server.task_history_retention_seconds,
    )
    data_collection = DataCollectionService(
        camera_access=camera_access,
        devices=devices,
        robot_query=robot_query,
        teleoperation=teleoperation,
        recorder_factory=partial(
            _create_data_collection_recorder,
            settings=settings.data_collection,
        ),
    )
    safety.register_control_session(
        "manual teaching",
        manual_control.teaching.close,
    )
    safety.register_control_session(
        "data collection",
        data_collection.close,
    )
    return ApplicationServices(
        racks=racks,
        shaker_choices=ShakerChoices(shaker_stations, shaker_load_error),
        shaker_inventory=shaker_inventory,
        user_frames=frames,
        camera_access=camera_access,
        vision=vision,
        external_localization=external_localization,
        composition=composition,
        workflow_editing=workflow_editing,
        data_collection=data_collection,
        execution=execution,
        workflow_compiler=workflow_compiler,
        workflow_preflight=workflow_preflight,
        saved_tasks=saved_tasks,
        devices=devices,
        manual_control=manual_control,
        teleoperation=teleoperation,
        robot_query=robot_query,
        trajectory_teaching=trajectory_teaching,
        safety=safety,
        commands=commands,
        llm=llm,
        resources=resources,
        simulation=simulation,
        settings=settings,
    )


def _create_data_collection_recorder(
    robot_state_reader: ArmTelemetryReader,
    camera_source: DepthCameraSource,
    *,
    settings: DataCollectionSettings,
) -> DataCollectionRecorder:
    """Load optional data-collection infrastructure only when requested."""

    from ..data_collection.config import DataCollectionConfig
    from ..data_collection.recorder import DemonstrationRecorder

    return DemonstrationRecorder(
        robot_telemetry_reader=robot_state_reader,
        camera_source=camera_source,
        config=DataCollectionConfig.from_settings(settings),
    )
