"""Offline inventory commissioning; never opens a hardware connection."""

import argparse
import sqlite3

from ..configuration.config_loader import load_application_settings
from ..configuration.data_paths import ApplicationDataPaths
from ..persistence.storage import JsonCompositionRepository
from ..persistence.tube_racks import TubeRacks


def main() -> int:
    parser = argparse.ArgumentParser(description="核对试管架库存（孔编号从 1 开始，按行排列）")
    parser.add_argument("command", choices=["preview", "status", "init", "reset"])
    parser.add_argument("station")
    parser.add_argument("--simulation", action="store_true", help="仅操作仿真库存")
    parser.add_argument("--occupied", help="已核实的占用孔：empty、full 或逗号分隔的孔号")
    parser.add_argument("--confirmed", action="store_true", help="确认已核实全部孔位并覆盖库存")
    args = parser.parse_args()
    try:
        settings = load_application_settings()
        paths = ApplicationDataPaths.from_settings(settings.data, settings.robot_profile_id())
        repo = JsonCompositionRepository(
            robot_profile_id=paths.robot_profile_id, actions_directory=paths.actions_directory
        )
        racks = TubeRacks(
            paths.profile_root / "racks", repo.load_actions, simulation=args.simulation
        )
        if args.command == "preview":
            geometry = racks.geometry(args.station)
            print(f"{args.station}: {geometry.arm}, {geometry.rows} 行 × {geometry.columns} 列（四角示教）")
            for index in dict.fromkeys(
                (
                    0,
                    geometry.columns - 1,
                    (geometry.rows - 1) * geometry.columns,
                    geometry.rows * geometry.columns - 1,
                )
            ):
                print(f"第 {index + 1} 孔，操作位（m/rad）: {geometry.pose(index, above=False)}")
            return 0
        if args.command != "status":
            if not args.occupied or (args.command == "reset" and not args.confirmed):
                parser.error("必须显式提供 --occupied；重置库存还需 --confirmed")
            geometry = racks.geometry(args.station)
            if args.occupied == "full":
                occupied = set(range(geometry.rows * geometry.columns))
            elif args.occupied == "empty":
                occupied = set()
            else:
                occupied = {int(s) - 1 for s in args.occupied.split(",")}
            racks.initialize(args.station, geometry, occupied, replace=args.command == "reset")
        slots, pending = racks.status(args.station)
        print(
            f"{args.station}（{'仿真' if args.simulation else '真机'}），库存: {slots}（1=有管，0=空孔）"
        )
        if pending is not None:
            print(f"第 {pending + 1} 孔预留中；若执行已中断，请核对实物，不要依据旧库存重跑")
    except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
        parser.exit(1, f"{exc}\n")
    return 0
