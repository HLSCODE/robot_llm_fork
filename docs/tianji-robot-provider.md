# 天机机械臂 Provider

天机双臂通过 `src.devices.robots.tianji` 接入统一设备运行时。应用层、执行器与
GUI 只依赖项目的 `ArmMotion`、`ArmStateReader` 等能力接口，厂商 SDK 仅允许在
Tianji 驱动边界内导入。

## SDK 与平台

当前固定使用 `tj-robot-proj 0.2.0` 的 `RobotClient`。普通运动通过公开接口下发。
阻塞式 `move_l` 在 SDK 返回后，另从同一会话的原生缓冲区读取所选臂的停稳反馈。
[试管架七轴运动](tube-racks.md#天机七轴试管架)需要保留已预检的关节点集，公开的
`movel` 会重新规划。天机驱动因此复用同一客户端的原生会话、互斥锁、按钮监控和
轨迹状态字段。更换 SDK wheel 时须检查 `feedback.py`、`rack_motion.py` 和
`rack_execution.py` 依赖的反馈接口、模型文件、KeepJA 和点集读写。

项目内置以下平台 wheel：

```text
third_party/wheels/windows-x86_64/
  tj_robot_proj-0.2.0-py3-none-win_amd64.whl
third_party/wheels/linux-x86_64/
  tj_robot_proj-0.2.0-py3-none-linux_x86_64.whl
```

在 Windows AMD64 或 Linux x86_64 上执行：

```shell
uv sync --extra hardware
```

仓库根目录的 `tj_robot_proj/` 仍是 SDK 源码与构建产物的临时参考目录，不参与
运行时导入；正式运行使用 `third_party/wheels` 中的平台 wheel。

## 配置

在 `config/fragments/robot.example.toml` 的 `[robot]` 中选择 Provider。完整字段和
注释见 `config/fragments/robots/tianji.example.toml`：

```toml
[robot]
provider = "tianji"
move_velocity = 10
move_radius = 0
move_connect = 0
move_block = 1

[robot_providers.tianji]
kind = "tianji"
model = "tianji-dual"
controller_ip = "192.168.1.190"
subscription_interval_seconds = 0.01
```

还必须核对以下现场标定参数：

- `left_base_transform`、`right_base_transform`：两臂基座相对
  世界坐标系的 4x4 齐次变换；
- `left_tool_transform`、`right_tool_transform`：工具相对末端
  的 4x4 齐次变换；
- `joint_limits_rad`：七个关节的弧度限位。

示例值来自 SDK 0.2 文档，仅作为默认机型起点，不能替代真实设备标定。

## 坐标、单位与臂映射

- 项目 `left/right` 映射到 SDK `Arm.LEFT/Arm.RIGHT`；驱动内部稳定键为 `A/B`；
- 笛卡尔位姿均为 `[x, y, z, rx, ry, rz]`，平移单位米，XYZ 欧拉角单位弧度；
- 关节状态由统一接口继续使用角度，驱动在 SDK 边界读取 `pos_deg`；
- SDK 0.2 的笛卡尔目标是世界坐标系目标，因此基座和工具变换必须正确。

## 当前能力

已接入：

- 双臂连接、初始化、状态订阅与幂等关闭；
- 双臂 TCP 位姿和七关节角读取；
- `move_j` 位姿目标关节运动（SDK `movej_p`）和 `move_l` 直线笛卡尔目标运动；
- `move_to_joints(arm, JointVector, options)` 七关节绝对目标（角度）；
- `move_joint_increment` 七关节增量，基于反馈计算目标并校验限位；
- `move_pose_increment` 末端局部坐标系增量，委托 SDK `movel_step`；
- 快速停止双臂、软件急停；停止调用不等待阻塞运动持有的命令锁；
- 单臂拖拽模式切换、双臂统一采集、按目录保存 raw/TXT/FMV；
- 指定 FMV 文件的回放接口 `run_trajectory`；
- SDK 异常向统一 `RobotOperationError` 的错误码与诊断信息转换。

明确不声明：

- 夹爪、流式遥操作、工具架换装；

## 新版 SDK 使用约定

### 创建关节运动动作

当前 Provider 为 `tianji` 时，移动类支持三种明确的目标/运动组合：

- `move_j`：六维位姿目标，支持定位补偿，调用 SDK `movej_p`。
- `move_l`：六维位姿目标，支持定位补偿，调用 SDK `movel`。
- `move_joints`：七关节角目标（度），调用 SDK `movej`，不应用笛卡尔定位补偿。

位姿和关节角输入框均可获取所选机械臂的实时数据。`movej_p` 在 SDK 内求目标关节角，
再执行关节空间运动，不保证末端直线路径；需要直线路径时选择 `move_l`。

七关节动作保存为明确的目标类型，内部模式名为 `move_joints`，避免与 RealMan 的
六维笛卡尔 `move_j` 混淆：

```json
{"目标": "机械臂", "臂": "左", "模式": "move_joints", "关节角": [0, 0, 0, 0, 0, 0, 0]}
```

数组必须恰好包含七个有限数值，禁止同时包含 `点位` 或 `补偿`。执行器通过
`ArmJointMotion.move_to_joints()` 调用 SDK `movej(joints_deg=...)`；设备边界继续校验
现场配置的关节限位。示例零值仅用于说明格式，不是建议的真机目标。

编辑已有 Tianji 六维 `move_j` 时保留位姿及模式，不再强制转成七关节目标。
已有 `move_joints` 仍保持七关节语义。RealMan 的表单及执行路径保持不变，
Robot Profile 隔离也继续生效，不能跨机型复用动作。

### 阻塞式直线运动的停稳确认

SDK 的 `movel` 以位姿误差进入容差范围作为到位条件，此时机械臂可能还在减速。
左右臂的阻塞式 `move_l` 收到 SDK 成功返回值 `0` 后，驱动继续持有命令锁，
每隔约 10 毫秒读取所选臂的反馈。连续 3 个不同帧都显示轨迹空闲
（`m_TrajState=0`）且处于低速（`low_speed_flag=1`）后才返回成功。
重复帧不计数，新帧显示运动时重新计数。非阻塞指令和 `movel_step` 不增加等待。

停稳确认从 SDK 返回时开始计时，最多等待 2 秒。反馈持续更新但未确认停稳时，
错误码为 `arm_standstill_timeout`。连续 1 秒未收到新帧时，错误码为
`arm_feedback_timeout`。控制器报警、模式异常、末端按钮中断或驱动收到停止请求时，
本次运动无法通过停稳确认。上述失败均终止当前动作，不自动重发运动指令。

排查离心机动作时，可按同一 `run_id` 查找失败的动作名、臂、路线和阶段。
SDK 抛出异常时，驱动尝试记录一帧控制器状态。该帧采自异常发生后，
只能辅助诊断，不能证明指令被拒瞬间的控制器状态。

### 录制与回放

GUI 录制通过 `TrajectoryRecordingDevice.trajectory_recorder` 获取厂商适配器。
RealMan 保留单臂拖拽、停止、保存单文件的流程；Tianji 拖拽所选臂，同时采集双臂。
点击确定后恢复所选臂正常模式，再停止采集并保存到当前 Robot Profile 的轨迹目录。
每次录制独占一个目录，结果包含原始文件及左右臂 TXT/FMV，界面显示全部产物。

开始、保存和取消均在后台线程执行。取消 Tianji 录制时，因 SDK 没有停止且丢弃接口，
数据保留在轨迹根目录的 `recovery/<会话ID>` 中。保存或取消失败会保留设备占用，
防止在采集状态不明确时继续执行工作流。安全停止后的清理不会重新切换正常位置模式。

录制协议与回放协议独立；旧 `TrajectoryControl` 作为兼容组合接口保留，RealMan
继续使用发送后轮询的 `TrajectoryPlayback`。Tianji 声明 `trajectory_recording` 和
`trajectory`，通过 `BlockingTrajectoryPlayback.execute_trajectory()` 在执行线程调用
`run_trajectory(is_block=True)`，只有整数 `0` 才视为完成；`1` 转为动作取消，工作流
不继续下一步；未知返回值（包括旧 SDK 的 `None`）按失败处理。

在“轨迹类”点击新增并录制后，会询问动作名称，将所选臂的 FMV 路径写入动作库。
左右臂分别使用 `*_L.fmv` / `*_R.fmv`，其余原始数据保留，不作为回放输入。
已有录制无需重录：新增时选择“使用已有文件”，选择对应机械臂及 FMV，命名即可。
位于该臂轨迹目录下的嵌套文件直接引用，不重复复制。动作仍受 Robot Profile 隔离。

`RobotConfig` 新增的左右臂采集选项已由驱动提供，默认采集两臂全部七个关节的位置。
默认 SDK 录制目录使用应用配置解析后的当前 Robot Profile 轨迹目录（包括用户配置的
路径覆盖），不使用 SDK 的 `C:\tj_trajectory_data` 或 `/tmp/tj_trajectory_data` 默认值。

2026-09-08 更新的同版本 wheel 在 SDK 内区分手动与按钮采集来源。GUI 调用公开的
`collect_data()` 创建手动采集，按钮按下不会接管该采集，松开也不会停止或保存它。
按钮仍会切换拖动/正常模式，松开后如需继续拖动需再次按下按钮。
独立按钮采集在松开时使用配置的 `traj_data_dir` 保存，不再写死相对目录 `data`。
当前 SDK 仍是停止并保存的组合接口，没有提供前述设计中的完整会话句柄、待保存事件
及保存重试协议；应用没有伪造这些能力，也尚未接入按钮结束后的命名弹窗。

显式录制接口调用顺序为：

```python
adapter.start_drag_teaching(ArmId.LEFT)
adapter.start_recording()  # 控制器级双臂采集，一次只能有一个采集任务
adapter.stop_drag_teaching(ArmId.LEFT)
adapter.save_recording(output_directory)  # 停止采集并保存多个文件
```

保存失败和重复启动采集会报错；恢复正常模式与停止采集是两个独立操作。回放必须明确
指定已有 `.fmv` 文件，不会自动选择 SDK 临时目录中的“最新轨迹”。七关节目标越限会
在发送前拒绝，避免 SDK 自动截断目标后仍返回成功。

新版 SDK 仍有以下限制，需在 SDK 层继续补齐：

- 阻塞运动及回放内部没有公开超时/主动取消参数。按钮中断已能返回 `1`（起点阶段
  中断不会继续启动回放），但软件停止后 SDK 等待不一定退出。调用在执行线程进行，
  返回前不释放设备资源；动作超时/取消在调用返回后检查，不伪装成可强制终止线程。
- `run_trajectory(is_block=False)` 仍会阻塞等待到达轨迹首点，不是完全异步接口。
- 初始化会自动启动末端按钮监控；暂无公开按钮策略开关。采集来源只区分按钮/手动，
  并非按左右臂或会话 ID 隔离，独立按钮录制期间不要交叉操作双臂按钮。
- SDK 停止成功后若文件保存失败，当前公开接口不能重试已停止采集的保存。
- 暂无公开的错误状态、反馈时间戳、轨迹句柄及取消/完成查询；不能将位置接近终点等同于
  控制器确认运动完成。

临时源码目录不加入运行依赖。原生反馈检查不会中断仍在阻塞的 SDK 调用。同版本 wheel 更新后，
应提交 `uv.lock` 中的新哈希及 `transitions` 依赖，再运行 `uv sync --frozen --extra hardware`。

## 验收

自动测试验证配置、能力声明、A/B 映射、单位边界、异常转换和资源释放，不连接
真实设备。上线前还需要在 Windows 与 Linux 分别完成：

1. wheel 导入及原生动态库加载；
2. 控制器连接与左右臂映射；
3. 世界/基座/工具坐标标定；
4. 关节限位和目标可达性；
5. 阻塞与非阻塞直线运动；
6. 断线、控制器拒绝、设备故障与关闭流程。
