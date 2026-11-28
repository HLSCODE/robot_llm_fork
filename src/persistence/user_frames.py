"""Immutable calibration revisions. Archiving never breaks existing references."""

from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from ..domain.user_frame import frame_matrix


class UserFrames:
    def __init__(self, database: Path) -> None:
        self.database = database

    @classmethod
    def for_profile(cls, root: Path, simulation: bool) -> "UserFrames":
        return cls(
            root / "user_frames" / ("simulation.sqlite3" if simulation else "frames.sqlite3")
        )

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        try:
            with closing(sqlite3.connect(self.database, timeout=0.3)) as db, db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS frames(id TEXT PRIMARY KEY, arm TEXT, "
                    "label TEXT, archived INTEGER DEFAULT 0, UNIQUE(arm,label))"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS revisions(id TEXT, rev INTEGER, points TEXT, PRIMARY KEY(id,rev))"
                )
                yield db
        except sqlite3.Error as exc:
            raise ValueError(f"用户坐标系数据库操作失败：{exc}") from exc

    def choices(self, arm: str) -> list[tuple[str, str]]:
        if not self.database.exists():
            return []
        with self._db() as db:
            return [
                (f"{uid}:{rev}", f"{label} · v{rev}")
                for uid, rev, label in db.execute(
                    "SELECT f.id,max(r.rev),f.label FROM frames f JOIN revisions r ON f.id=r.id "
                    "WHERE f.arm=? AND NOT f.archived GROUP BY f.id ORDER BY f.label",
                    (arm,),
                )
            ]

    def save(
        self, arm: str, label: str, points: Sequence[Sequence[float]], *, previous: str = ""
    ) -> str:
        frame_matrix(points)
        if not label.strip() or arm not in {"left", "right"}:
            raise ValueError("请指定名称和机械臂")
        uid = previous.partition(":")[0] if previous else uuid4().hex
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not previous:
                db.execute(
                    "INSERT INTO frames(id,arm,label) VALUES(?,?,?)", (uid, arm, label.strip())
                )
                rev = 1
            else:
                latest = db.execute(
                    "SELECT max(r.rev) FROM frames f JOIN revisions r ON r.id=f.id "
                    "WHERE f.id=? AND f.arm=? AND NOT f.archived",
                    (uid, arm),
                ).fetchone()[0]
                if previous != f"{uid}:{latest}" or latest is None:
                    raise ValueError("标定版本已变化，请重新选择")
                rev = latest + 1
            db.execute(
                "INSERT INTO revisions VALUES(?,?,?)",
                (uid, rev, json.dumps(points, allow_nan=False)),
            )
        return f"{uid}:{rev}"

    def matrix(self, key: str, arm: str) -> list[list[float]]:
        uid, _, rev = key.partition(":")
        if self.database.exists():
            with self._db() as db:
                row = db.execute(
                    "SELECT r.points FROM revisions r JOIN frames f ON f.id=r.id "
                    "WHERE f.arm=? AND f.id=? AND r.rev=?",
                    (arm, uid, rev),
                ).fetchone()
                if row:
                    return frame_matrix(json.loads(row[0]))
        raise ValueError(f"机械臂 {arm} 无可用标定版本：{key}")

    def manage(self, key: str, *, new_name: str | None = None) -> None:
        with self._db() as db:
            uid = key.partition(":")[0]
            if new_name is None:
                db.execute("UPDATE frames SET archived=1 WHERE id=?", (uid,))
            elif new_name.strip():
                db.execute("UPDATE frames SET label=? WHERE id=?", (new_name.strip(), uid))
            else:
                raise ValueError("名称不能为空")
