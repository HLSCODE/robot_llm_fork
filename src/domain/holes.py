"""Shared A1 labelling for the inventory view and remote station selections."""

from collections.abc import Callable, Mapping
import re


# A saved task may deliberately have no default physical shaker hole.
REMOTE_SHAKER_HOLE = "@remote"
AUTO_SHAKER_HOLE = "@auto"


def require_bound_shaker_hole(parameters: Mapping[str, object]) -> None:
    if str(parameters.get("hole_id", "")).strip() == REMOTE_SHAKER_HOLE:
        station = parameters.get("station_id", "")
        raise ValueError(
            f"振荡仪 {station} 的孔位由远程调用指定。请通过 hole 或 holes 传入孔位，"
            "或在动作中选择固定孔位或自动选孔。"
        )


def row_name(row: int) -> str:
    name = ""
    while row >= 0:
        row, remainder = divmod(row, 26)
        name = chr(ord("A") + remainder) + name
        row -= 1
    return name


def normalize_coordinate(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]{1,2}[1-9][0-9]{0,2}", value):
        raise ValueError("孔位必须是 A1、A2 这样的行列坐标")
    return value.upper()


def hole_number(coordinate: object, rows: int, columns: int) -> int:
    """One-based row-major number, independent of the automatic snake order."""
    coordinate = normalize_coordinate(coordinate)
    row = 0
    for i, char in enumerate(coordinate):
        if char.isdigit():
            break
        row = row * 26 + ord(char) - ord("A") + 1
    column = int(coordinate[i:])
    if row > rows or column > columns:
        raise ValueError(f"孔位 {coordinate} 超出工位范围 A1–{row_name(rows - 1)}{columns}")
    return (row - 1) * columns + column


def coordinate_at(index: int, columns: int) -> str:
    row, col = divmod(index, columns)
    return f"{row_name(row)}{col + 1}"


def occupied_indexes(occupied: object, rows: int, columns: int) -> set[int]:
    """Convert a complete stock description to zero-based occupied slots."""
    return _stock_indexes(
        occupied, rows * columns, lambda value: hole_number(value, rows, columns) - 1
    )


def taught_occupied_indexes(occupied: object, by_coordinate: Mapping[str, int]) -> set[int]:
    """Resolve only the shaker's taught coordinates, preserving its configured order."""

    def resolve(value: object) -> int:
        coordinate = normalize_coordinate(value)
        try:
            return by_coordinate[coordinate]
        except KeyError as exc:
            raise ValueError(f"振荡仪孔位 {coordinate} 未示教") from exc

    return _stock_indexes(occupied, len(by_coordinate), resolve)


def _stock_indexes(occupied: object, size: int, resolve: Callable[[object], int]) -> set[int]:
    if occupied == "full":
        return set(range(size))
    if occupied == "empty":
        return set()
    if not isinstance(occupied, list):
        raise ValueError("occupied 必须是 full、empty 或完整的有管孔位坐标数组")
    indexes = {resolve(value) for value in occupied}
    if len(indexes) != len(occupied):
        raise ValueError("有管孔位不能重复")
    return indexes
