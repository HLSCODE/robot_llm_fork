"""Single-flight pose sampling for the device panel, independent of teaching."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import logging
from threading import Event

from PySide6.QtCore import QObject, Qt, Signal, Slot

from ...application import RobotQueryService

logger = logging.getLogger(__name__)


def _sample_poses(query: RobotQueryService, cancelled: Event) -> dict[str, list[float]]:
    poses: dict[str, list[float]] = {}
    for name in ("robot1", "robot2"):
        if cancelled.is_set():
            break
        try:
            state = query.try_read_state(name)
            if state is not None:
                poses[name] = state.pose.to_list()
        except Exception:
            logger.debug("Failed to sample %s pose", name, exc_info=True)
    return poses


class ArmPosePoller(QObject):
    """Only the GUI thread schedules batches and accepts their results."""

    sampled = Signal(object)
    _completed = Signal(object)

    def __init__(self, query: RobotQueryService, parent: QObject) -> None:
        super().__init__(parent)
        self._query = query
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="arm-poses")
        self._batch: Event | None = None
        self._refresh_after_cancel = False
        self._closing = False
        self._completed.connect(self._deliver, Qt.ConnectionType.QueuedConnection)

    def request(self) -> None:
        if self._closing:
            return
        if self._batch is not None:
            # A short task may finish before the previous SDK read returns.
            self._refresh_after_cancel = self._batch.is_set()
            return
        self._batch = Event()
        future = self._worker.submit(_sample_poses, self._query, self._batch)
        future.add_done_callback(self._completed.emit)

    @Slot(object)
    def _deliver(self, future: Future[dict[str, list[float]]]) -> None:
        batch, self._batch = self._batch, None
        if self._closing or batch is None:
            return
        if not batch.is_set():
            self.sampled.emit(future.result())
        elif self._refresh_after_cancel:
            self._refresh_after_cancel = False
            self.request()

    def invalidate(self) -> None:
        # An SDK read already in progress cannot be cancelled. Keep its slot
        # occupied until it finishes but never publish that pre-motion sample.
        self._refresh_after_cancel = False
        if self._batch is not None:
            self._batch.set()

    def prepare_shutdown(self) -> None:
        self._closing = True
        self.invalidate()

    def shutdown(self) -> None:
        self.prepare_shutdown()
        self._worker.shutdown(wait=True, cancel_futures=True)
