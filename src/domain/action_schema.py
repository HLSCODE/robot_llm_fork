"""Canonical action parameter schema shared by UI, APIs, and planners."""

from __future__ import annotations

from copy import deepcopy
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
import math
from typing import Any, TypedDict

from .models import ActionType


class CurrentPoseSourceSchema(TypedDict, total=False):
    """Describe which arm supplies a field's live 6D pose.

    ``arm_field`` references a sibling select field. ``arm`` is the canonical
    fixed arm, or the fallback when that sibling field has no value yet.
    """

    arm_field: str
    arm: str


class ActionFieldSchema(TypedDict, total=False):
    type: str
    options: list[Any]
    options_source: str
    options_source_field: str
    default: Any
    min: float
    max: float
    unit: str
    label: str
    required: bool
    readonly: bool
    hidden: bool
    placeholder: str
    current_pose: CurrentPoseSourceSchema


class ActionVariantSchema(TypedDict):
    description: str
    fields: dict[str, ActionFieldSchema]


class ActionTypeSchema(TypedDict, total=False):
    label: str
    description: str
    fields: dict[str, ActionFieldSchema]
    variants: dict[str, ActionVariantSchema]
    variant_key: str
    variant_label: str
    note: str


class ActionParameterIssueCode(str, Enum):
    MISSING_FIELD = "missing_field"
    UNKNOWN_FIELD = "unknown_field"
    UNKNOWN_VARIANT = "unknown_variant"
    INVALID_TYPE = "invalid_type"
    INVALID_OPTION = "invalid_option"
    OUT_OF_RANGE = "out_of_range"


@dataclass(frozen=True, slots=True)
class ActionParameterIssue:
    code: ActionParameterIssueCode
    field: str
    message: str


@dataclass(frozen=True, slots=True)
class ActionParameterValidation:
    """Normalized parameters and every schema violation found."""

    parameters: dict[str, Any]
    issues: tuple[ActionParameterIssue, ...] = ()

    @property
    def is_valid(self) -> bool:
        return not self.issues

    @property
    def message(self) -> str:
        return "；".join(issue.message for issue in self.issues)


_MISSING = object()
ARM_SPEED_PERCENT = "velocity_percent"


def _field(
    field_type: str,
    label: str,
    *,
    options: list[Any] | None = None,
    options_source: str = "",
    options_source_field: str = "",
    default: Any = _MISSING,
    minimum: float | None = None,
    maximum: float | None = None,
    unit: str = "",
    required: bool = False,
    readonly: bool = False,
    hidden: bool = False,
    placeholder: str = "",
    current_pose: CurrentPoseSourceSchema | None = None,
) -> ActionFieldSchema:
    schema: ActionFieldSchema = {
        "type": field_type,
        "label": label,
    }
    if options is not None:
        schema["options"] = options
    if options_source:
        schema["options_source"] = options_source
    if options_source_field:
        schema["options_source_field"] = options_source_field
    if default is not _MISSING:
        schema["default"] = default
    if minimum is not None:
        schema["min"] = minimum
    if maximum is not None:
        schema["max"] = maximum
    if unit:
        schema["unit"] = unit
    if required:
        schema["required"] = True
    if readonly:
        schema["readonly"] = True
    if hidden:
        schema["hidden"] = True
    if placeholder:
        schema["placeholder"] = placeholder
    if current_pose is not None:
        schema["current_pose"] = current_pose
    return schema


_ARM_SPEED_FIELD = _field(
    "integer", "速度比例", minimum=1, maximum=100, unit="%",
    placeholder="使用全局默认速度",
)

_SHAKER_TARGET_FIELDS: dict[str, ActionFieldSchema] = {
    "station_id": _field(
        "select", "振荡仪工位", required=True, options_source="shaker_stations",
    ),
    "hole_id": _field(
        "select", "孔位", required=True, options_source="shaker_holes",
        options_source_field="station_id",
    ),
    "arm": _field(
        "select", "机械臂", required=True, readonly=True, default="left",
        options=[{"value": "left", "label": "左臂"}, {"value": "right", "label": "右臂"}],
    ),
    "tool_id": _field(
        "select", "夹爪实例", options_source="tools:gripper", options_source_field="arm",
    ),
    ARM_SPEED_PERCENT: _ARM_SPEED_FIELD,
}


def arm_speed_override(parameters: Mapping[str, Any]) -> int | None:
    """Return the validated per-command speed, or inherit the provider default."""
    if ARM_SPEED_PERCENT not in parameters:
        return None
    value = parameters[ARM_SPEED_PERCENT]
    issue = _validate_field_value(ARM_SPEED_PERCENT, value, _ARM_SPEED_FIELD)
    if issue is not None:
        raise ValueError(issue.message)
    return int(value)


def _variant(
    description: str,
    fields: dict[str, ActionFieldSchema],
) -> ActionVariantSchema:
    return {
        "description": description,
        "fields": fields,
    }


MENISCUS_SIMULATION = "simulate_detection"
MENISCUS_SIMULATION_RESULT = "simulation_result"
MENISCUS_SIMULATION_RESULTS = {
    "random": "随机返回",
    "refill": "固定返回：需要补液",
    "sufficient": "固定返回：不需要补液",
}
MENISCUS_MISSING_POLICIES = {
    "unknown": "不作判断（返回空值）",
    "refill": "需要补液",
    "sufficient": "液量充足（不需要补液）",
}


def simulates_meniscus(parameters: Mapping[str, object]) -> bool:
    """Only an explicit boolean opt-in can bypass the camera."""
    return parameters.get(MENISCUS_SIMULATION) is True


_ACTION_SCHEMAS: dict[str, ActionTypeSchema] = {
    ActionType.MOVE.value: {
        "label": "移动类",
        "description": "机械臂移动 / 升降平台移动",
        "variant_key": "目标",
        "variants": {
            "机械臂": _variant(
                "控制机械臂移动到指定点位",
                {
                    "目标": _field(
                        "select",
                        "目标",
                        options=["机械臂"],
                        default="机械臂",
                    ),
                    "臂": _field(
                        "select",
                        "臂",
                        options=["左", "右"],
                        default="左",
                    ),
                    "模式": _field(
                        "select",
                        "运动模式",
                        options=[
                            {
                                "value": "move_joints",
                                "label": "七关节目标运动 (move_j)",
                            },
                            {
                                "value": "move_j",
                                "label": "关节运动 (move_j)",
                            },
                            {
                                "value": "move_l",
                                "label": "直线运动 (move_l)",
                            },
                        ],
                        default="move_j",
                    ),
                    "点位": _field(
                        "pose",
                        "点位",
                        required=True,
                        placeholder=("例如: [-0.048, -0.269, -0.101, 3.109, -0.094, -1.592]"),
                        current_pose={"arm_field": "臂", "arm": "left"},
                    ),
                    "user_frame": _field("select", "点位参考系", options_source="user_frames", options_source_field="臂"),
                    "补偿": _field(
                        "compensation",
                        "补偿方式",
                        default={"mode": "none"},
                    ),
                    ARM_SPEED_PERCENT: _ARM_SPEED_FIELD,
                },
            ),
            "阵列孔位": _variant(
                "按工位配置和实际库存选孔；抓放夹爪仍由独立动作控制",
                {
                    "目标": _field("select", "目标", options=["阵列孔位"], default="阵列孔位"),
                    "rack": _field("select", "试管架工位", options_source="tube_racks", required=True),
                    "direction": _field("select", "取放方向", options=["放管", "取管"], required=True),
                    "hole": _field(
                        "integer",
                        "指定孔位（可选）",
                        minimum=1,
                        maximum=10000,
                        placeholder="留空按库存自动选择",
                    ),
                    "stage": _field("select", "孔位步骤",
                                    options=["预留", "到孔上方", "下探", "抬升", "完成"], required=True),
                    ARM_SPEED_PERCENT: _ARM_SPEED_FIELD,
                },
            ),
            "机械臂相对": _variant(
                "在基座坐标系中执行有界笛卡尔相对移动",
                {
                    "目标": _field(
                        "select",
                        "目标",
                        options=["机械臂相对"],
                        default="机械臂相对",
                    ),
                    "臂": _field(
                        "select",
                        "臂",
                        options=["左", "右"],
                        required=True,
                    ),
                    "坐标系": _field(
                        "select",
                        "坐标系",
                        options=["base"],
                        default="base",
                    ),
                    "模式": _field(
                        "select",
                        "运动模式",
                        options=[{"value": "move_l", "label": "直线运动 (move_l)"}],
                        default="move_l",
                    ),
                    "x_mm": _field(
                        "number", "X 偏移", default=0.0, minimum=-100, maximum=100, unit="mm"
                    ),
                    "y_mm": _field(
                        "number", "Y 偏移", default=0.0, minimum=-100, maximum=100, unit="mm"
                    ),
                    "z_mm": _field(
                        "number", "Z 偏移", default=0.0, minimum=-100, maximum=100, unit="mm"
                    ),
                    ARM_SPEED_PERCENT: _ARM_SPEED_FIELD,
                },
            ),
            "身体": _variant(
                "控制升降平台移动到指定位置",
                {
                    "目标": _field(
                        "select",
                        "目标",
                        options=["身体"],
                        default="身体",
                    ),
                    "位置": _field(
                        "number",
                        "目标位置",
                        default=0,
                        minimum=0,
                        maximum=500000,
                        unit="脉冲",
                    ),
                },
            ),
        },
    },
    ActionType.BASE_MOVE.value: {
        "label": "底盘移动",
        "description": "按位置或相对距离移动底盘",
        "variant_key": "move_mode",
        "variants": {
            "position": _variant(
                "移动到底盘地图位置",
                {
                    "move_mode": _field(
                        "select",
                        "移动方式",
                        options=["position"],
                        default="position",
                    ),
                    "id": _field(
                        "number",
                        "目标位置 ID",
                        default=0,
                        minimum=-100,
                        maximum=100,
                    ),
                    "cid": _field(
                        "number",
                        "目标位置 CID",
                        default=0,
                        minimum=0,
                        maximum=100,
                    ),
                },
            ),
            "distance": _variant(
                "按相对距离和角度移动",
                {
                    "move_mode": _field(
                        "select",
                        "移动方式",
                        options=["distance"],
                        default="distance",
                    ),
                    "x": _field(
                        "number",
                        "X 距离",
                        default=0.0,
                        minimum=-1000,
                        maximum=1000,
                        unit="cm",
                    ),
                    "y": _field(
                        "number",
                        "Y 距离",
                        default=0.0,
                        minimum=-1000,
                        maximum=1000,
                        unit="cm",
                    ),
                    "angle": _field(
                        "number",
                        "角度",
                        default=0.0,
                        minimum=-360,
                        maximum=360,
                        unit="deg",
                    ),
                },
            ),
        },
    },
    ActionType.MANIPULATE.value: {
        "label": "执行类",
        "description": "快换手、继电器、夹爪、吸液枪、颈部等执行器操作",
        "variant_key": "执行器",
        "variants": {
            "快换手": _variant(
                "控制快换手开关",
                {
                    "执行器": _field(
                        "select",
                        "执行器",
                        options=["快换手"],
                        default="快换手",
                    ),
                    "操作": _field(
                        "select",
                        "操作",
                        options=["开", "关"],
                        default="开",
                    ),
                },
            ),
            "继电器": _variant(
                "控制继电器开关",
                {
                    "执行器": _field(
                        "select",
                        "执行器",
                        options=["继电器"],
                        default="继电器",
                    ),
                    "编号": _field(
                        "select",
                        "编号",
                        options=[1, 2],
                        default=1,
                    ),
                    "操作": _field(
                        "select",
                        "操作",
                        options=["开", "关"],
                        default="开",
                    ),
                },
            ),
            "夹爪": _variant(
                "夹爪控制",
                {
                    "执行器": _field(
                        "select",
                        "执行器",
                        options=["夹爪"],
                        default="夹爪",
                    ),
                    "操作": _field(
                        "select",
                        "操作",
                        options=["开", "关"],
                        default="开",
                    ),
                },
            ),
            "吸液枪": _variant(
                "控制吸液枪吸液/吐液",
                {
                    "执行器": _field(
                        "select",
                        "执行器",
                        options=["吸液枪"],
                        default="吸液枪",
                    ),
                    "操作": _field(
                        "select",
                        "操作",
                        options=["吸", "吐", "退枪头"],
                        default="吸",
                    ),
                    "容量": _field(
                        "number",
                        "容量",
                        default=500,
                        minimum=1,
                        maximum=10000,
                        unit="ul",
                    ),
                    "吸液速度": _field(
                        "number",
                        "吸液速度",
                        default=1200,
                        minimum=1,
                        maximum=9999,
                        unit="ul/s",
                    ),
                    "吐液速度": _field(
                        "number",
                        "吐液速度",
                        default=800,
                        minimum=1,
                        maximum=9999,
                        unit="ul/s",
                    ),
                    "吐液容量模式": _field(
                        "select",
                        "吐液容量",
                        options=["指定容量", "全吐"],
                        default="指定容量",
                    ),
                    "全吐": _field(
                        "boolean",
                        "是否全吐",
                        default=False,
                    ),
                },
            ),
            "颈部": _variant(
                "控制颈部水平和垂直舵机",
                {
                    "执行器": _field(
                        "select",
                        "执行器",
                        options=["颈部"],
                        default="颈部",
                    ),
                    "操作": _field(
                        "select",
                        "操作",
                        options=["水平移动", "垂直移动", "双轴移动", "复位"],
                        default="复位",
                    ),
                    "水平PWM": _field(
                        "number",
                        "水平PWM",
                        default=1600,
                        minimum=500,
                        maximum=2500,
                    ),
                    "垂直PWM": _field(
                        "number",
                        "垂直PWM",
                        default=1600,
                        minimum=500,
                        maximum=2500,
                    ),
                    "时长ms": _field(
                        "number",
                        "运动时长",
                        default=1000,
                        minimum=0,
                        maximum=9999,
                        unit="ms",
                    ),
                },
            ),
            "右臂转圈注液": _variant(
                "Robot2 以给定位姿的 x/y 为圆心画圆，同时控制吸液枪吐液",
                {
                    "执行器": _field(
                        "select",
                        "执行器",
                        options=["右臂转圈注液"],
                        default="右臂转圈注液",
                    ),
                    "位姿": _field(
                        "text",
                        "圆心位姿",
                        required=True,
                        placeholder=("例如: [-0.058,-0.412,-0.154,-2.934,0.428,-2.722]"),
                        current_pose={"arm": "right"},
                    ),
                    "半径R": _field(
                        "number",
                        "半径R",
                        default=10,
                        minimum=0.1,
                        maximum=500,
                        unit="mm",
                    ),
                    "吐液速度": _field(
                        "number",
                        "吐液速度",
                        default=800,
                        minimum=1,
                        maximum=9999,
                        unit="ul/s",
                    ),
                    "吐液量": _field(
                        "number",
                        "吐液量",
                        default=500,
                        minimum=1,
                        maximum=10000,
                        unit="ul",
                    ),
                    "圈数": _field(
                        "number",
                        "圈数",
                        default=1,
                        minimum=0.1,
                        maximum=20,
                    ),
                    "分段数": _field(
                        "number",
                        "每圈分段",
                        default=72,
                        minimum=8,
                        maximum=360,
                    ),
                    "过渡半径": _field(
                        "number",
                        "过渡半径",
                        default=20,
                        minimum=0,
                        maximum=100,
                    ),
                    "运动速度": _field(
                        "number",
                        "运动速度",
                        default=10,
                        minimum=1,
                        maximum=100,
                    ),
                    "连续运动": _field(
                        "boolean",
                        "连续运动",
                        default=True,
                    ),
                    "顺时针": _field(
                        "boolean",
                        "顺时针",
                        default=False,
                    ),
                },
            ),
            "加粉装置": _variant(
                "手动控制加粉装置夹爪、升降和旋转",
                {
                    "执行器": _field(
                        "select",
                        "执行器",
                        options=["加粉装置"],
                        default="加粉装置",
                    ),
                    "操作": _field(
                        "select",
                        "操作",
                        options=[
                            "使能",
                            "夹爪移动到",
                            "夹爪闭合",
                            "夹爪张开",
                            "针下降",
                            "针上升",
                            "针正转",
                            "针反转",
                            "针停止",
                            "针旋转停止",
                        ],
                        default="使能",
                    ),
                    "步数": _field(
                        "number",
                        "步数",
                        default=5000,
                        minimum=-500000,
                        maximum=500000,
                        unit="步",
                    ),
                    "开度": _field(
                        "number",
                        "夹爪开度",
                        default=50,
                        minimum=0,
                        maximum=100,
                        unit="%",
                    ),
                },
            ),
            "智能加粉": _variant(
                "读取天平并闭环控制加粉装置，直到达到目标加粉量",
                {
                    "执行器": _field(
                        "select",
                        "执行器",
                        options=["智能加粉"],
                        default="智能加粉",
                    ),
                    "操作": _field(
                        "select",
                        "操作",
                        options=["加粉到目标重量"],
                        default="加粉到目标重量",
                    ),
                    "目标重量mg": _field(
                        "number",
                        "目标重量",
                        default=100,
                        minimum=0.1,
                        maximum=100000,
                        unit="mg",
                    ),
                    "容差mg": _field(
                        "number",
                        "容差",
                        default=5,
                        minimum=0.1,
                        maximum=10000,
                        unit="mg",
                    ),
                    "最大轮次": _field(
                        "number",
                        "最大轮次",
                        default=20,
                        minimum=1,
                        maximum=200,
                    ),
                    "稳定等待秒数": _field(
                        "number",
                        "稳定等待",
                        default=2,
                        minimum=0,
                        maximum=60,
                        unit="s",
                    ),
                    "安全位置步数": _field(
                        "number",
                        "安全位置",
                        default=0,
                        minimum=-500000,
                        maximum=500000,
                        unit="步",
                    ),
                    "加粉位置步数": _field(
                        "number",
                        "加粉位置",
                        default=50000,
                        minimum=-500000,
                        maximum=500000,
                        unit="步",
                    ),
                    "旋转原点步数": _field(
                        "number",
                        "旋转原点",
                        default=0,
                        minimum=-500000,
                        maximum=500000,
                        unit="步",
                    ),
                    "大步步数": _field(
                        "number",
                        "大步",
                        default=20000,
                        minimum=1,
                        maximum=500000,
                        unit="步",
                    ),
                    "中步步数": _field(
                        "number",
                        "中步",
                        default=8000,
                        minimum=1,
                        maximum=500000,
                        unit="步",
                    ),
                    "小步步数": _field(
                        "number",
                        "小步",
                        default=2000,
                        minimum=1,
                        maximum=500000,
                        unit="步",
                    ),
                    "微步步数": _field(
                        "number",
                        "微步",
                        default=500,
                        minimum=1,
                        maximum=500000,
                        unit="步",
                    ),
                    "大步阈值mg": _field(
                        "number",
                        "大步阈值",
                        default=25,
                        minimum=0.1,
                        maximum=100000,
                        unit="mg",
                    ),
                    "中步阈值mg": _field(
                        "number",
                        "中步阈值",
                        default=10,
                        minimum=0.1,
                        maximum=100000,
                        unit="mg",
                    ),
                    "小步阈值mg": _field(
                        "number",
                        "小步阈值",
                        default=3,
                        minimum=0.1,
                        maximum=100000,
                        unit="mg",
                    ),
                },
            ),
        },
    },
    ActionType.INSPECT.value: {
        "label": "检测类",
        "description": "传感器读取与阈值判定",
        "fields": {
            "Sensor_ID": _field(
                "text",
                "传感器 ID",
                required=True,
            ),
            "Threshold": _field(
                "number",
                "判定阈值",
                default=0,
                minimum=-9999,
                maximum=9999,
            ),
            "Timeout": _field(
                "number",
                "超时时间",
                default=5,
                minimum=0.1,
                maximum=60,
                unit="s",
            ),
        },
    },
    ActionType.WAIT.value: {
        "label": "等待类",
        "description": "等待指定秒数",
        "fields": {
            "wait_seconds": _field(
                "number",
                "等待时间",
                default=1.0,
                minimum=0.1,
                maximum=3600,
                unit="s",
            ),
        },
    },
    ActionType.CHANGE_GUN.value: {
        "label": "换枪类",
        "description": "取/放工具头",
        "fields": {
            "Gun_Position": _field(
                "select",
                "枪位",
                options=[1, 2],
                default=1,
            ),
            "Operation": _field(
                "select",
                "取/放",
                options=["取", "放"],
                default="取",
            ),
        },
    },
    ActionType.VISION_CAPTURE.value: {
        "label": "视觉类",
        "description": "视觉识别 + 自动抓取",
        "fields": {
            "目标机械臂": _field(
                "select",
                "目标机械臂",
                options=[
                    {"value": "robot1", "label": "左臂 (Robot1)"},
                    {"value": "robot2", "label": "右臂 (Robot2)"},
                ],
                default="robot1",
            ),
            "工作流": _field(
                "select",
                "工作流",
                options=[
                    {"value": "bottle", "label": "瓶子抓取 (bottle)"},
                    {"value": "vertical", "label": "竖直抓取 (vertical)"},
                ],
                default="bottle",
            ),
            "置信度": _field(
                "number",
                "置信度",
                default=0.7,
                minimum=0,
                maximum=1,
            ),
            "调试图片": _field(
                "boolean",
                "调试图片",
                default=True,
            ),
            "移动速度": _field(
                "number",
                "移动速度",
                default=15,
                minimum=1,
                maximum=100,
                unit="mm/s",
            ),
            "夹爪长度": _field(
                "number",
                "夹爪长度",
                default=150.0,
                minimum=0,
                unit="mm",
            ),
        },
    },
    ActionType.VISION_MENISCUS.value: {
        "label": "离心管液面检测",
        "description": (
            "测量液面到管尖的高度。文字结果在低于阈值时为「需要补液」，"
            "达到或超过阈值时为「不需要补液」，未检出时为空。默认将右臂画面逆时针旋转 90°。"
        ),
        "fields": {
            MENISCUS_SIMULATION: _field("boolean", "模拟检测", default=False),
            MENISCUS_SIMULATION_RESULT: _field(
                "select",
                "模拟返回",
                options=[
                    {"value": key, "label": label}
                    for key, label in MENISCUS_SIMULATION_RESULTS.items()
                ],
                default="random",
            ),
            "camera_name": _field(
                "select", "检测相机", options_source="all_cameras", required=True
            ),
            "upright": _field("boolean", "画面中管尖已朝下", default=False),
            "on_not_detected": _field(
                "select",
                "未检出时的布尔值",
                options=[
                    {"value": key, "label": label}
                    for key, label in MENISCUS_MISSING_POLICIES.items()
                ],
                default="unknown",
            ),
        },
    },
    ActionType.VISION_RELOCALIZE.value: {
        "label": "视觉重定位",
        "description": "移动到拍照位，识别 Tag，并更新本次任务的工位定位状态",
        "variant_key": "action_mode",
        "variant_label": "动作模式",
        "variants": {
            "run": _variant(
                "运行时重定位",
                {
                    "action_mode": _field(
                        "select",
                        "动作模式",
                        options=[{"value": "run", "label": "运行时重定位"}],
                        default="run",
                    ),
                    "arm": _field(
                        "select",
                        "机械臂",
                        options=[
                            {"value": "left", "label": "左臂"},
                            {"value": "right", "label": "右臂"},
                        ],
                        default="left",
                    ),
                    "station_id": _field(
                        "select",
                        "示教工位",
                        options_source="vision_stations",
                        options_source_field="arm",
                        required=True,
                    ),
                    "station_name": _field(
                        "text",
                        "工位名称",
                        hidden=True,
                    ),
                    "move_mode": _field(
                        "select",
                        "移动模式",
                        options=[
                            {"value": "move_j", "label": "关节运动 (move_j)"},
                            {"value": "move_l", "label": "直线运动 (move_l)"},
                        ],
                        default="move_j",
                    ),
                },
            ),
            "teach": _variant(
                "采集/更新示教基准",
                {
                    "action_mode": _field(
                        "select",
                        "动作模式",
                        options=[{"value": "teach", "label": "采集/更新示教基准"}],
                        default="teach",
                    ),
                    "arm": _field(
                        "select",
                        "机械臂",
                        options=[
                            {"value": "left", "label": "左臂"},
                            {"value": "right", "label": "右臂"},
                        ],
                        default="left",
                    ),
                    "station_name": _field(
                        "text",
                        "工位名称",
                        required=True,
                    ),
                    "station_id": _field(
                        "text",
                        "工位 ID",
                        hidden=True,
                    ),
                    "photo_pose": _field(
                        "text",
                        "拍照位姿",
                        placeholder=(
                            "例如: [-0.048, -0.269, -0.101, 3.109, -0.094, -1.592]"
                        ),
                        current_pose={"arm_field": "arm", "arm": "left"},
                    ),
                    "camera_name": _field(
                        "select",
                        "相机名称",
                        options_source="cameras",
                        options_source_field="arm",
                    ),
                    "marker_width": _field(
                        "number",
                        "Marker 宽度",
                        default=0.158,
                        minimum=0.000001,
                    ),
                    "marker_height": _field(
                        "number",
                        "Marker 高度",
                        default=0.158,
                        minimum=0.000001,
                    ),
                    "move_mode": _field(
                        "select",
                        "移动模式",
                        options=[
                            {"value": "move_j", "label": "关节运动 (move_j)"},
                            {"value": "move_l", "label": "直线运动 (move_l)"},
                        ],
                        default="move_j",
                    ),
                },
            ),
        },
    },
    ActionType.CENTRIFUGE_TRANSFER.value: {
        "label": "离心机转移",
        "description": "只负责离心机内部取管或放管；来源和目标由其他动作负责",
        "variant_key": "route",
        "variant_label": "转移流程",
        "variants": {
            "centrifuge_place": _variant(
                "机械臂已夹持试管，将其插入离心机转子并退出",
                {
                    "route": _field(
                        "select", "转移流程",
                        options=[
                            {"value": "centrifuge_place", "label": "放入离心机"},
                            {"value": "centrifuge_pick", "label": "从离心机取出"},
                        ], default="centrifuge_place",
                    ),
                    "stage": _field(
                        "select", "执行阶段", required=True,
                        options=[
                            {"value": "centrifuge_via", "label": "离心机中转位"},
                            {"value": "centrifuge_front", "label": "离心机孔口位"},
                            {"value": "centrifuge_bottom", "label": "离心机完全插入位"},
                            {"value": "release", "label": "释放试管"},
                            {"value": "centrifuge_front_exit", "label": "退出离心机孔口"},
                            {"value": "centrifuge_via_exit", "label": "返回离心机中转位"},
                        ],
                    ),
                    "arm": _field("select", "机械臂", options=[
                        {"value": "left", "label": "左臂"},
                        {"value": "right", "label": "右臂"},
                    ], default="left", required=True),
                    "tool_id": _field(
                        "select", "夹爪实例", options_source="tools:gripper",
                        options_source_field="arm",
                    ),
                    ARM_SPEED_PERCENT: _ARM_SPEED_FIELD,
                },
            ),
            "centrifuge_pick": _variant(
                "从离心机转子夹取试管并退出；目标位置由后续动作负责",
                {
                    "route": _field(
                        "select", "转移流程",
                        options=[
                            {"value": "centrifuge_place", "label": "放入离心机"},
                            {"value": "centrifuge_pick", "label": "从离心机取出"},
                        ], default="centrifuge_pick",
                    ),
                    "stage": _field(
                        "select", "执行阶段", required=True,
                        options=[
                            {"value": "open", "label": "张开空爪"},
                            {"value": "centrifuge_via", "label": "离心机中转位"},
                            {"value": "centrifuge_lift", "label": "离心机提起位"},
                            {"value": "centrifuge_pick", "label": "离心机抓取位"},
                            {"value": "grip", "label": "夹取试管"},
                            {"value": "centrifuge_lift_exit", "label": "提起试管"},
                            {"value": "centrifuge_via_exit", "label": "返回离心机中转位"},
                        ],
                    ),
                    "arm": _field("select", "机械臂", options=[
                        {"value": "left", "label": "左臂"},
                        {"value": "right", "label": "右臂"},
                    ], default="right", required=True),
                    "tool_id": _field(
                        "select", "夹爪实例", options_source="tools:gripper",
                        options_source_field="arm",
                    ),
                    ARM_SPEED_PERCENT: _ARM_SPEED_FIELD,
                },
            ),
        },
    },
    ActionType.SHAKER_TRANSFER.value: {
        "label": "振荡仪取放",
        "description": "按放入点或夹取点自动计算孔位上方点，沿基坐标系 Z 轴直线进出",
        "variant_key": "operation",
        "variant_label": "操作",
        "variants": {
            "place": _variant(
                "机械臂已夹持试管，垂直放入并释放，退出时先上升再回安全位",
                {
                    "operation": _field(
                        "select", "操作", options=[
                            {"value": "place", "label": "放入试管"},
                            {"value": "pick", "label": "夹取试管"},
                        ], default="place",
                    ),
                    "stage": _field(
                        "select", "执行阶段", required=True,
                        options=[
                            {"value": "safe_in", "label": "进入安全位"},
                            {"value": "place", "label": "经孔位上方下降到放入点"},
                            {"value": "release", "label": "释放试管"},
                            {"value": "safe_out", "label": "退出到安全位"},
                        ], default="safe_in",
                    ),
                    **_SHAKER_TARGET_FIELDS,
                },
            ),
            "pick": _variant(
                "打开夹爪，垂直下降到夹取点夹持，提起并退到安全位",
                {
                    "operation": _field(
                        "select", "操作", options=[
                            {"value": "place", "label": "放入试管"},
                            {"value": "pick", "label": "夹取试管"},
                        ], default="pick",
                    ),
                    "stage": _field(
                        "select", "执行阶段", required=True,
                        options=[
                            {"value": "open", "label": "打开夹爪"},
                            {"value": "safe_in", "label": "进入安全位"},
                            {"value": "pick", "label": "经孔位上方下降到夹取点"},
                            {"value": "grip", "label": "夹持试管"},
                            {"value": "lift", "label": "固定高度提起"},
                            {"value": "safe_out", "label": "退出到安全位"},
                        ], default="open",
                    ),
                    **_SHAKER_TARGET_FIELDS,
                },
            ),
        },
    },
    ActionType.TRAJECTORY.value: {
        "label": "轨迹类",
        "description": "执行已录制的机械臂轨迹文件",
        "fields": {
            "robot": _field(
                "select",
                "机械臂",
                options=["robot1", "robot2"],
                default="robot1",
            ),
            "file_path": _field(
                "text",
                "轨迹文件",
                required=True,
            ),
        },
    },
}


for _executor, _kind in (("夹爪", "gripper"), ("吸液枪", "pipette"), ("快换手", "tool_changer"), ("右臂转圈注液", "pipette")):
    _fields = _ACTION_SCHEMAS[ActionType.MANIPULATE.value]["variants"][_executor]["fields"]
    _fields["arm"] = _field("select", "机械臂", required=True, options=[
        {"value": "left", "label": "左臂"}, {"value": "right", "label": "右臂"},
    ])
    if _executor == "右臂转圈注液":
        _fields["arm"]["options"] = [{"value": "right", "label": "右臂"}]
    _fields["tool_id"] = _field("select", "工具实例", options_source=f"tools:{_kind}", options_source_field="arm")
_gripper_fields = _ACTION_SCHEMAS[ActionType.MANIPULATE.value]["variants"]["夹爪"]["fields"]
_gripper_fields["操作"]["options"] = ["开", "关", "定位", "初始化", "绝对旋转", "相对旋转", "停止旋转"]
_gripper_fields["旋转角度"] = _field("number", "旋转角度", minimum=-32768, maximum=32767, default=0.0, unit="°")
_gripper_fields["闭合度"] = _field("number", "闭合度（0=全开）", minimum=0, maximum=100, default=0.0, unit="%")
_ACTION_SCHEMAS[ActionType.MANIPULATE.value]["variants"]["吸液枪"]["fields"]["操作"]["options"] = ["吸", "吐", "退枪头", "初始化"]
_ACTION_SCHEMAS[ActionType.VISION_CAPTURE.value]["fields"]["tool_id"] = _field("select", "夹爪实例", options_source="tools:gripper", options_source_field="目标机械臂")
_ACTION_SCHEMAS[ActionType.CHANGE_GUN.value]["fields"]["tool_id"] = _field("select", "放枪时使用的吸液枪", options_source="tools:pipette")
_ACTION_SCHEMAS[ActionType.CHANGE_GUN.value]["fields"]["arm"] = _field("select", "末端机械臂", options=["right"], default="right")


def get_action_schema() -> dict[str, ActionTypeSchema]:
    """Return a caller-owned copy of the canonical presentation schema."""
    return deepcopy(_ACTION_SCHEMAS)


def get_action_fields(
    action_type: ActionType,
    parameters: dict[str, Any],
) -> tuple[dict[str, ActionFieldSchema] | None, ActionParameterIssue | None]:
    schema = _ACTION_SCHEMAS[action_type.value]
    variants = schema.get("variants")
    if variants is None:
        fields = deepcopy(schema.get("fields", {}))
        if action_type is ActionType.VISION_MENISCUS and simulates_meniscus(parameters):
            fields["camera_name"]["required"] = False
        return fields, None

    variant_key = schema["variant_key"]
    variant_name = parameters.get(variant_key)
    if variant_name is None:
        variant_name = _infer_variant(variants, parameters)
    if not isinstance(variant_name, str) or variant_name not in variants:
        return None, ActionParameterIssue(
            code=ActionParameterIssueCode.UNKNOWN_VARIANT,
            field=variant_key,
            message=(f"{action_type.value} 参数 {variant_key} 必须是 {', '.join(variants)} 之一"),
        )
    fields = deepcopy(variants[variant_name]["fields"])
    if (action_type is ActionType.MOVE and variant_name == "机械臂"
            and parameters.get("模式") == "move_joints"):
        fields.pop("点位")
        fields.pop("user_frame")
        fields.pop("补偿")
        fields["关节角"] = _field(
            "joints", "七关节角", unit="°", required=True,
            placeholder="[J1, J2, J3, J4, J5, J6, J7]，单位：度",
            current_pose={"arm_field": "臂", "arm": "left"},
        )
    return fields, None


PENDING_TARGET_FIELDS = "_pending_target_fields"


def pending_target_fields(parameters: object) -> tuple[str, ...]:
    """Read migration-only target placeholders without choosing real devices."""
    if not isinstance(parameters, dict):
        return ()
    fields = parameters.get(PENDING_TARGET_FIELDS)
    if not isinstance(fields, list) or not fields or any(
        not isinstance(value, str) or value not in ("arm", "tool_id") for value in fields
    ) or len(set(fields)) != len(fields):
        return ()
    return tuple(fields)


def validate_action_parameters(
    action_type: ActionType,
    parameters: object,
    *,
    apply_defaults: bool = True,
    reject_unknown: bool = True,
    allow_pending_targets: bool = False,
) -> ActionParameterValidation:
    """Validate and normalize one action parameter mapping."""
    if not isinstance(parameters, dict):
        return ActionParameterValidation(
            parameters={},
            issues=(
                ActionParameterIssue(
                    code=ActionParameterIssueCode.INVALID_TYPE,
                    field="",
                    message="动作参数必须是字典",
                ),
            ),
        )

    fields, variant_issue = get_action_fields(action_type, parameters)
    if variant_issue is not None or fields is None:
        return ActionParameterValidation(
            parameters={},
            issues=(variant_issue,) if variant_issue else (),
        )

    normalized: dict[str, Any] = {}
    issues: list[ActionParameterIssue] = []
    pending = pending_target_fields(parameters)
    if PENDING_TARGET_FIELDS in parameters:
        if not pending or action_type is not ActionType.MANIPULATE or parameters.get("执行器") not in (
            "夹爪", "吸液枪", "快换手", "右臂转圈注液",
        ):
            issues.append(ActionParameterIssue(
                ActionParameterIssueCode.INVALID_TYPE, PENDING_TARGET_FIELDS, "无效的迁移待配置目标标记",
            ))
            pending = ()
        elif allow_pending_targets:
            normalized[PENDING_TARGET_FIELDS] = list(pending)
        else:
            issues.extend(ActionParameterIssue(
                ActionParameterIssueCode.MISSING_FIELD, name,
                f"动作目标待配置：{name}；请编辑动作并选择机械臂和工具后再执行",
            ) for name in pending)
    for field_name, field_schema in fields.items():
        if allow_pending_targets and field_name in pending and parameters.get(field_name) in (None, ""):
            normalized[field_name] = ""
            continue
        if field_name in parameters:
            value = parameters[field_name]
        elif apply_defaults and "default" in field_schema:
            value = deepcopy(field_schema["default"])
        elif field_schema.get("required", False):
            issues.append(
                ActionParameterIssue(
                    code=ActionParameterIssueCode.MISSING_FIELD,
                    field=field_name,
                    message=f"缺少必填动作参数: {field_name}",
                )
            )
            continue
        else:
            continue

        issue = _validate_field_value(field_name, value, field_schema)
        if issue is not None:
            issues.append(issue)
            continue
        normalized[field_name] = deepcopy(value)

    if reject_unknown:
        for field_name in parameters.keys() - fields.keys() - {PENDING_TARGET_FIELDS}:
            issues.append(
                ActionParameterIssue(
                    code=ActionParameterIssueCode.UNKNOWN_FIELD,
                    field=field_name,
                    message=f"未知动作参数: {field_name}",
                )
            )

    return ActionParameterValidation(
        parameters=normalized,
        issues=tuple(issues),
    )


def _infer_variant(
    variants: dict[str, ActionVariantSchema],
    parameters: dict[str, Any],
) -> str | None:
    supplied_fields = set(parameters)
    candidates = [
        variant_name
        for variant_name, variant in variants.items()
        if supplied_fields <= set(variant["fields"])
    ]
    if len(candidates) == 1:
        return candidates[0]
    if not supplied_fields:
        return next(iter(variants), None)
    return None


def _validate_field_value(
    field_name: str,
    value: Any,
    schema: ActionFieldSchema,
) -> ActionParameterIssue | None:
    field_type = schema["type"]
    if schema.get("required", False) and isinstance(value, str) and not value.strip():
        return ActionParameterIssue(
            code=ActionParameterIssueCode.MISSING_FIELD,
            field=field_name,
            message=f"必填动作参数 {field_name} 不能为空",
        )
    if (
        schema.get("options_source") in {
            "all_cameras", "tube_racks", "user_frames", "shaker_stations", "shaker_holes",
        } and not isinstance(value, str)
    ) or not _matches_field_type(value, field_type):
        return ActionParameterIssue(
            code=ActionParameterIssueCode.INVALID_TYPE,
            field=field_name,
            message=f"动作参数 {field_name} 类型必须是 {field_type}",
        )

    if field_type in {"number", "integer"}:
        numeric_value = value
        if isinstance(numeric_value, float) and not math.isfinite(numeric_value):
            return ActionParameterIssue(
                code=ActionParameterIssueCode.INVALID_TYPE,
                field=field_name,
                message=f"动作参数 {field_name} 必须是有限数值",
            )
        if "min" in schema and numeric_value < schema["min"]:
            return ActionParameterIssue(
                code=ActionParameterIssueCode.OUT_OF_RANGE,
                field=field_name,
                message=f"动作参数 {field_name} 不能小于 {schema['min']}",
            )
        if "max" in schema and numeric_value > schema["max"]:
            return ActionParameterIssue(
                code=ActionParameterIssueCode.OUT_OF_RANGE,
                field=field_name,
                message=f"动作参数 {field_name} 不能大于 {schema['max']}",
            )

    if field_type == "select":
        options = schema.get("options")
        if options is not None and not any(
            _same_option(value, _option_value(option)) for option in options
        ):
            return ActionParameterIssue(
                code=ActionParameterIssueCode.INVALID_OPTION,
                field=field_name,
                message=f"动作参数 {field_name} 不在允许选项中",
            )
    if field_type == "compensation":
        return _validate_compensation(field_name, value)
    return None


def _validate_compensation(
    field_name: str,
    value: Any,
) -> ActionParameterIssue | None:
    if not isinstance(value, dict):
        return ActionParameterIssue(
            code=ActionParameterIssueCode.INVALID_TYPE,
            field=field_name,
            message=f"动作参数 {field_name} 必须是补偿配置对象",
        )
    mode = value.get("mode")
    if mode not in {"none", "udp", "vision"}:
        return ActionParameterIssue(
            code=ActionParameterIssueCode.INVALID_OPTION,
            field=field_name,
            message="补偿方式必须是不补偿、UDP 定位补偿或视觉重定位补偿",
        )
    expected_fields = {"mode"} if mode == "none" else {"mode", mode}
    if set(value) != expected_fields:
        return ActionParameterIssue(
            code=ActionParameterIssueCode.UNKNOWN_FIELD,
            field=field_name,
            message=f"补偿配置 {mode} 包含未知或缺失字段",
        )
    if mode == "udp":
        udp = value.get("udp")
        teach_offset = udp.get("teach_offset") if isinstance(udp, dict) else None
        if not isinstance(teach_offset, dict) or not _has_finite_numbers(
            teach_offset,
            ("x", "y", "angle"),
        ):
            return ActionParameterIssue(
                code=ActionParameterIssueCode.INVALID_TYPE,
                field=field_name,
                message="UDP 定位补偿必须包含有效的创建时定位基准",
            )
    if mode == "vision":
        vision = value.get("vision")
        station_id = vision.get("station_id") if isinstance(vision, dict) else None
        if not isinstance(station_id, str) or not station_id.strip():
            return ActionParameterIssue(
                code=ActionParameterIssueCode.MISSING_FIELD,
                field=field_name,
                message="视觉重定位补偿必须选择视觉工位",
            )
    return None


def _has_finite_numbers(mapping: dict[str, Any], fields: tuple[str, ...]) -> bool:
    return all(
        isinstance(mapping.get(field), (int, float))
        and not isinstance(mapping.get(field), bool)
        and math.isfinite(float(mapping[field]))
        for field in fields
    )


def _matches_field_type(value: Any, field_type: str) -> bool:
    if field_type == "joints":
        return (
            isinstance(value, list) and len(value) == 7
            and all(isinstance(item, (int, float)) and not isinstance(item, bool)
                    and math.isfinite(item) for item in value)
        )
    if field_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if field_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if field_type == "text":
        return isinstance(value, str)
    if field_type == "select":
        return isinstance(value, (str, int, float)) and not isinstance(
            value,
            bool,
        )
    if field_type == "boolean":
        return isinstance(value, bool)
    if field_type in {"object", "compensation"}:
        return isinstance(value, dict)
    if field_type == "pose":
        return (
            isinstance(value, list)
            and len(value) == 6
            and all(
                isinstance(item, (int, float)) and not isinstance(item, bool)
                for item in value
            )
        )
    return False


def _option_value(option: Any) -> Any:
    if isinstance(option, dict):
        return option.get("value")
    return option


def _same_option(value: Any, option: Any) -> bool:
    if type(value) is type(option):
        return value == option
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and isinstance(option, (int, float))
        and not isinstance(option, bool)
    ):
        return float(value) == float(option)
    return False
