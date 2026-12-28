# Robot Action Orchestrator

机器人操作编排系统，支持通过 PySide6 图形界面或 WebSocket 服务编排、执行和管理机器人动作，并集成 AI 自然语言任务规划、统一 LLM 能力层、视觉感知、双机械臂、底盘、升降平台、快换手、吸液枪和 MiniCPM Realtime 聊天等能力。

## 功能概览

- 单进程应用宿主：GUI 为主应用，WebSocket 作为可关闭的附加服务随 GUI 启停。
- 动作编排：支持动作库管理、拖拽/接口式序列编排、任务保存与加载。
- 执行控制：支持[并行子流程与双臂执行](docs/workflow-parallel.md)、[指定节点执行](docs/workflow-execution-start.md)、暂停、恢复、停止，以及逐步骤状态和日志事件。
- AI 规划：可通过自然语言匹配技能，生成可确认执行的动作序列。
- 视觉能力：支持 RealSense / OpenCV 摄像头、YOLO + SAM 目标检测分割、相机帧订阅。
- 硬件控制：覆盖 RM 机械臂、底盘移动、Modbus 升降平台、PWM 颈部舵机、快换手、继电器和 ADP 吸液枪。
- LLM 聊天：通过统一模型能力层接入 OpenAI-compatible 和 MiniCPM Realtime，并支持可执行机器人指令识别。

## 运行环境

- Python 3.12
- Windows 或 Linux
- 硬件模式需要可访问的机械臂 IP、串口设备、摄像头和模型文件
- 前端联调或无硬件开发建议使用模拟模式

依赖以 `pyproject.toml` 为唯一声明源，`uv.lock` 固定可重复安装版本。主要包括：

- `PySide6`
- `websockets`
- `openai`
- `python-dotenv`
- `opencv-python`
- `pyrealsense2`
- `ultralytics`
- `scikit-learn`
- `robotic-arm`
- `pyserial`

## 快速开始

Windows 免安装版构建：`./scripts/build_windows_portable.ps1`。
目录结构、初始化与升级说明见 [Windows 便携打包](docs/windows-portable.md)。

### 1. 安装依赖

常用 GUI + WebSocket + AI 开发环境：

```bash
uv sync --frozen --extra gui --extra server --extra ai
```

视觉和真实硬件环境再增加 `--extra vision --extra hardware`；语音识别和关键词唤醒
增加 `--extra voice --extra kws`。需要完整集成环境时：

```bash
uv sync --frozen --extra full
```

所有依赖均来自 `pyproject.toml`，`uv.lock` 固定解析结果，不再维护
`requirements.txt` 副本。

### 2. 准备配置

增量初始化 TOML 配置、全部子配置和密钥模板：

```bash
uv run robot-config-init
```

也可以运行统一的 Textual 初始化向导。它使用全屏终端布局并随窗口自动伸缩，按步骤
依次选择配置、数据初始化/迁移、依赖、ASR/KWS 模型和配置校验；执行详情默认收起，使用
`Enter`/`→` 展开、`←` 收起、`C` 复制完整步骤详情，`Ctrl+C` 安全取消：

```bash
uv run robot-init
```

无交互环境可直接传入计划。数据迁移和语音模型也提供独立入口：

```bash
uv run robot-init --non-interactive --steps configuration,data_migration,dependencies,validation --extras gui,server,ai
uv run robot-init migrate-data
uv run robot-models-init --asr --kws --check
```

该命令同时处理 `.env.example`、`config/config.example.toml` 和
`config/fragments/*.example.toml`。只创建缺失文件，已存在的本机配置会跳过且不会被修改。
`migrate-data` 负责创建空的数据目录结构，并显式迁移受支持的旧 Action、Workflow、
Robot Profile 和视觉工位数据。主程序启动只加载、校验数据，不会隐式迁移或覆盖文件。
支持逐文件 `--dry-run` 预览，以及通过 `--target-map` 明确旧末端动作目标；版本链、备份和示例见 [数据迁移说明](docs/data-migration.md)。
映射文件可省略：无法确定的目标迁移为“待配置”，启动后在界面补全；未补全动作会在执行前被拦截。

按实际环境修改 `config/config.toml`。最常用配置项：

```toml
schema_version = 4

include = [
  "fragments/application.toml",
  "fragments/services.toml",
  "fragments/server.toml",
  "fragments/ai.toml",
  "fragments/devices.toml",
  "fragments/voice.toml",
]

[runtime]
simulation_mode = false

[gui]
theme = "system" # system / light / dark

[server]
websocket_enabled = true
websocket_host = "127.0.0.1"
websocket_port = 8765

[llm]
default_provider = "dashscope"

[llm_providers.dashscope]
kind = "openai_compatible"
model = "qwen-turbo"
base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
credential_env = "DASHSCOPE_API_KEY"
output_modes = ["text"]

[model_routing.general_chat]
provider = "dashscope"
fallback_providers = []
output_mode = "text_then_tts"
speech_provider = "minicpm"
speech_fallback_providers = []

[robot]
provider = "realman"
profile_id = "" # 留空时由 provider 与型号稳定推导
```

API Key、认证 Token 等敏感信息只写入 `.env`。`config/config.toml` 与 `.env`
均为本机文件，默认不提交；系统环境变量和命令行参数可以继续覆盖配置。
入口文件也可以不使用 `include`，直接声明全部配置。使用子配置时，加载顺序为
`代码默认值 < include（从前到后）< 入口 TOML < 环境变量`，数组字段整体替换。

启动 GUI 或连接硬件前可以单独校验配置：

```bash
uv run robot-llm --check-config --simulation --disable-websocket
```

依赖单一来源、用户数据目录、schema v1、自动迁移和敏感信息规则见
[依赖、配置与用户数据治理](docs/data-config-governance.md)。

### 3. 启动应用

默认启动 GUI，并在同一进程内启动 WebSocket 附加服务：

```bash
uv run robot-llm
```

前端联调推荐模拟模式：

```bash
uv run robot-llm --simulation
```

指定端口：

```bash
uv run robot-llm --websocket-port 9000
```

本次启动禁用 WebSocket：

```bash
uv run robot-llm --disable-websocket
```

安装 wheel 后可直接使用 `robot-llm`；源码树和模块部署也支持
`python -m src`。不再维护旧启动脚本。

## 应用宿主

GUI、TCP、WebSocket 以及后续 HTTP 服务共用同一套 `ApplicationServices`、
`ExecutionManager` 和 `DeviceRuntime`。网络服务在受管理的后台 asyncio
线程中运行，不会在 Qt 主线程执行网络等待。

远程已保存任务默认串行。在 `config/fragments/server.toml` 的 `[server]` 下设置
`max_concurrent_tasks = 2` 可让两个资源互不冲突的任务独立执行，分别按 `run_id` 控制和取回结果。
详见[并发调用多个独立任务](docs/tcp-client-integration.md#并发调用多个独立任务)。

动作库、任务库和当前编排序列由共享的 `CompositionService` 管理。GUI 与
WebSocket 的修改通过 revision 事件互相同步，JSON 文件使用原子替换写入。

WebSocket 启用后监听：

```text
ws://{host}:{port}/
```

默认地址为：

```text
ws://127.0.0.1:8765/
```

出于安全考虑，认证和客户端控制租约落地前默认只监听本机。远程部署必须显式修改
监听地址，并评估当前未认证写接口的风险。

常用 action：

| 分类 | action |
|---|---|
| 状态与设备 | `status`, `init_robots`, `init_body`, `disconnect` |
| 执行控制 | `execute`, `execute_task`, `pause`, `resume`, `stop` |
| 动作库 | `list_actions`, `get_action_schema`, `create_action`, `update_action`, `delete_action` |
| 序列编排 | `get_sequence`, `add_to_sequence`, `remove_from_sequence`, `move_in_sequence`, `clear_sequence` |
| 任务管理 | `list_tasks`, `save_task`, `load_task`, `delete_task`, `get_task_detail`, `rename_task` |
| AI 规划 | `ai_chat`, `ai_confirm`, `ai_cancel`, `ai_status`, `list_skills` |
| 相机 | `camera_status`, `test_camera`, `subscribe_camera_frames`, `unsubscribe_camera_frames` |
| MiniCPM | `minicpm_status`, `chat_connect`, `chat`, `chat_disconnect` |

完整协议见 [docs/websocket-api.md](docs/websocket-api.md)。

GUI 主要包含：

- 设备状态栏
- 动作库 Tab
- AI 助手 Tab
- 序列编排区
- 姿态与基础控制面板
- 执行控制面板
- 执行日志
- [机械臂示教工作区](docs/teaching.md)：单步移动、实测位姿/关节角、示教点保存；三维区域暂保留占位。
- [固定试管架与阵列孔位](docs/tube-racks.md)：规格复用、孔位示教、单管与批量取放、中断后的库存核对。
- [离心机试管转移](docs/centrifuge-transfers.md)：按 TJ_DebugStation 示教点编排振荡仪/离心机取放流程。
- [振荡仪试管取放](docs/shaker-transfers.md)：每个孔位独立示教放入点和夹取点，按固定提拉距离完成取放。

GUI 启动时会按配置初始化硬件；没有真实硬件时，请使用
`uv run robot-llm --simulation` 做界面、接口和流程联调。

## 项目结构

```text
.
├── config/                    # TOML 模板与本机配置
├── data/                      # 动作、工作流、技能、轨迹和运行产物（默认不提交）
├── docs/                      # 架构、配置、接口和专项维护文档
│   └── references/            # 厂商原始手册与历史需求文档
├── examples/                  # 硬件、Web、UDP 独立联调示例
├── scripts/                   # 校验、构建、迁移等维护脚本
├── src/                       # 业务源码
├── tests/                     # 单元、契约、GUI 模拟与回归测试
├── pyproject.toml             # 依赖、入口命令和质量工具配置
└── uv.lock                    # 可重复安装的完整依赖锁定
```

源码采用“入口/表现层 → 应用层 → 领域与执行运行时 → 设备与持久化适配层”的结构。
完整的目录树、模块职责、关键文件、运行链路和扩展方式见
[代码结构与模块说明](docs/codebase-architecture.md)。

当前用户数据默认结构：

```text
data/
├── profiles/<robot-profile-id>/
│   ├── actions/library.json
│   ├── workflows/<name>.workflow.json
│   ├── drafts/<workflow-id>.draft.workflow.json
│   └── trajectories/<left|right>/
├── skills/<domain>/<id>.skill.json
└── vision/debug/<operation>/<run-id>/
```

可通过 `[data]` 配置项将各目录迁移到独立持久卷；正式任务文件只使用
`*.workflow.json`，旧 `.task` 文件需使用迁移工具转换。动作、工作流、草稿和轨迹
严格属于一个 Robot Profile；跨 Profile 数据会在保存、编译和执行前被拒绝。

## 动作类型

当前核心动作类型定义在 `src/domain/models.py`：

| 类型 | 含义 |
|---|---|
| `MOVE_TO_POINT` | 机械臂移动到点位 |
| `BASE_MOVE` | 底盘移动 |
| `ARM_ACTION` | 夹爪、吸液枪等执行器动作 |
| `INSPECT_AND_OUTPUT` | 检测与输出 |
| `WAIT` | 等待 |
| `CHANGE_GUN` | 取枪头 / 退枪头 |
| `VISION_CAPTURE` | 视觉采集 |
| `TRAJECTORY` | 轨迹执行 |

动作库保存在 `data/profiles/<robot-profile-id>/actions/library.json`，正式任务保存在
同一 Profile 的 `workflows/*.workflow.json`；当前编辑中的未保存改动保存在其
`drafts/` 目录。切换机械臂 Profile 不会自动复用其他机械臂的动作或工作流。

## AI 与技能

技能系统位于 `src/skill_system/`。启动时从 `SKILL_LIBRARY_DIRECTORY` 确定性递归加载
`<domain>/*.skill.json`；首次启动只创建空技能目录，不复制内置示例。每个文件只定义一个
Skill，跨文件 ID 重复会使整个目录加载失败。

AI 规划流程：

1. 客户端发送 `ai_chat`
2. 服务端匹配技能并生成动作序列预览
3. 客户端收到 `ai_preview_ready`
4. 用户确认后发送 `ai_confirm`
5. 服务端执行序列并推送执行事件

`[llm]` 只保存全局推理策略；具体模型、连接地址和能力声明位于
`[llm_providers.<id>]`。各固定任务实际引用哪个 Provider 实例、是否降级，以及语音由推理模型直接输出还是交给独立语音模型，统一由 `[model_routing.<task>]` 配置。`TaskProfile` 只保留 Prompt、版本和能力需求，不再硬编码部署 Provider。

## 相机与视觉

相机统一在 `config/config.toml` 的 `[[vision.cameras]]` 目录中声明：

- `provider = "realsense"`：使用 Intel RealSense，`device_id` 填序列号；
- `provider = "opencv"` 使用本地摄像头。`device_id` 可填数字索引，Linux 上也可填写 `/dev/v4l/by-id/` 下的完整设备路径，避免 USB 编号变化后选错相机。
- `roles` 用于声明通用图像 `vision_capture`、机器人抓取 `robot_grasp`、`balance`、`relocalization` 等用途；
- `arms` 用于把相机限制到 `left` 或 `right` 机械臂。

每个相机 profile 同时保存稳定逻辑名、显示名、设备身份和可选标定；旧的逗号分隔设备字段不再读取。完整字段见 `docs/configuration.md`。

[离心管液面检测](docs/workflow-outputs.md#离心管液面检测)从 `models/meniscus/weights/` 加载本地 SAM3，从 `models/meniscus/data/threshold.json` 读取标定值。部署到其他机器时需单独复制 `models/meniscus/`，应用不会联网下载权重。

视觉抓取流程中会用到：

- `YOLO_MODEL_PATH`
- `SAM_MODEL_PATH`
- `VISION_DEBUG_SAVE_DIR`
- `VISION_CAMERA_HOST`
- `VISION_CAMERA_PORT`

WebSocket 模式下可通过 `camera_status` 查询相机状态，通过 `subscribe_camera_frames` 订阅 JPEG Base64 帧。

## 硬件说明

左右臂可独立配置固定夹爪或快换末端；睿尔曼内置夹爪继续复用 SDK，知行夹爪、ADP 和快换手通过
Provider 接入。快换手与工具共用命名串口，流程明确选择工具，不推断已安装工具身份。
主配置仅选择左右臂挂载（none/fixed/exchangeable）；厂商参数与共享连接分置于 `config/fragments/end-effectors/`。
机械臂自带夹爪统一使用 `provider = "robot"`；设备离线或缺少该能力不阻止启动。
配置见 [end-effectors.example.toml](config/fragments/end-effectors.example.toml)，
启用方式、切换要求与真机验收见 [末端设备接入说明](docs/end-effector-provider-plan.md#14-已落地接入与部署步骤)。

硬件模式下，启动器会尝试初始化：

- Robot1 / Robot2 机械臂
- Modbus 升降平台
- PWM 颈部舵机
- 底盘移动控制器
- 相机管理器
- MiniCPM Realtime / 聊天配置

若只调试前端、接口或 AI 流程，请使用：

```bash
uv run robot-llm --simulation
```

模拟模式不会连接真实硬件，可避免机械臂、串口或相机不可用导致启动受阻。

## 开发建议

安装开发依赖并执行本地/CI 共用的质量门禁：

```powershell
uv sync --frozen --all-extras --group dev
uv run --frozen --group dev python scripts/run_quality_checks.py
```

该入口依次执行 Python 编译检查、Ruff、核心 Mypy 检查、Pytest 和 LLM 离线 golden
regression，并构建 wheel、隔离安装后调用标准命令。测试分层、静态检查范围和 CI 规则见
[工程质量门禁](docs/quality-gates.md)。

- 新增配置项：同步维护对应领域 settings、对应的 `config/fragments/*.example.toml` 和环境变量映射。
- 新增动作类型：更新 `ActionType`、动作参数 schema、GUI 表单和 WebSocket 执行器。
- 新增技能：在 `data/skills/<domain>/` 中维护单技能单文件的 `*.skill.json`，或扩展默认技能定义。
- 新增 WebSocket 接口：在领域 handler 和 route/payload schema 中注册，并同步更新 `docs/websocket-api.md`。
- 新增硬件能力：在 `DeviceRuntime` 注册 provider/adapter，由 Application Service 或执行 handler 调用统一协议。

## 常见问题

### 启动时报机械臂或串口连接失败

确认是否处于真实硬件模式。没有硬件时使用：

```bash
uv run robot-llm --simulation
```

### WebSocket 连不上

确认 `[server].websocket_enabled = true`，并检查 `websocket_host`、
`websocket_port` 或命令行 `--websocket-host`、`--websocket-port`。

### AI 规划不可用

检查对应的 `[model_routing.<task>]`、其中引用的 `[llm_providers.<id>]` 连接参数，并调用 `ai_status` 查看服务端状态。

### 相机没有画面

检查 `[vision]` 下的 `[[vision.cameras]]` 相机目录中 `provider`、`device_id`
和逻辑名称，并先调用 `camera_status` / `test_camera` 排查。

## 参考文档

根目录中的技术手册与历史需求已归入 [docs/references](docs/references/README.md)，硬件、Web 和 UDP 测试 Demo 归入 [examples](examples/README.md)。硬件 Demo 会操作真实设备，不由主程序或自动化测试自动启动。

设备控制浮窗顶部可选择末端工具、继电器或身体升降，默认显示末端工具。身体升降使用绝对目标位置（驱动器脉冲），不是毫米高度或连续点动；设备就绪后才允许执行，底部保留任务停止入口。切换控制页不会发送指令，各页输入独立保留。

- [代码结构与模块说明](docs/codebase-architecture.md)
- [版本更新日志](CHANGELOG.md)
- [重构分支详细报告](docs/refactor-changelog.md)
- [GUI 应用架构](docs/gui-application-architecture.md)
- [WebSocket 接口手册](docs/websocket-api.md)
- [多协议任务服务与 TCP 接入](docs/remote-task-service.md)
- [TCP 客户端接入指南](docs/tcp-client-integration.md)
- [流程节点输出与结构化响应](docs/workflow-outputs.md)
- [依赖、配置与用户数据治理](docs/data-config-governance.md)
- [配置说明](docs/configuration.md)
- [配置示例用途索引](config/README.md)
- [大寰 RGD 夹爪接入与配置](docs/dh-rgd-gripper.md)
- [视觉架构](docs/vision-architecture.md)
- [机器人 Provider 架构](docs/robot-provider-architecture.md)
- [工程质量门禁](docs/quality-gates.md)
- [配置模板](config/config.example.toml)
