# 振荡仪试管取放

`SHAKER_TRANSFER` 用于把试管放入振荡仪孔位，或从孔位夹取试管。振荡仪的孔位可能是圆形、不规则或孔距未知，因此本动作不依赖半径、孔距或自动阵列计算。

GUI 中它与 `CENTRIFUGE_TRANSFER` 统一归入“工位转移类”；这只是界面分组，两个动作的参数和执行器仍然独立。

## 每个孔位的两点示教

每个孔位必须在动作库中示教两个机械臂 MOVE 动作：

- `place_action`：放入/压管点。机械臂将试管压入孔位，确保振荡时不会甩出；后续 `release` 阶段才释放夹爪。
- `pick_action`：夹取点。机械臂移动到适合夹持的位置，`grip` 后执行固定距离提起。

此外，每个工位需要一个 `safe_action`，作为进入和离开振荡仪的安全中转位。点位应使用未补偿的机械臂绝对笛卡尔位姿，建议使用 `move_l`；不要在这些点位上配置运行时补偿。

## 配置

将 [stations.toml](../examples/shakers/stations.toml) 复制到当前 Robot Profile：

```text
data/profiles/<robot-profile>/shakers/stations.toml
```

配置结构如下：

```toml
[stations.shaker_1]
label = "振荡仪 1"
arm = "left"
safe_action = "振荡仪安全中转位"
lift_distance_mm = 20.0

[stations.shaker_1.holes.hole_1]
coordinate = "A1"
place_action = "振荡仪孔位1放入点"
pick_action = "振荡仪孔位1夹取点"
```

通过 [TCP 指定孔位](tcp-client-integration.md#31-按坐标取放试管) 时，`hole` 或 `holes` 中的坐标优先匹配 `coordinate`。若省略该字段，可直接用 `A1` 等坐标作为孔 ID，已有的 `hole_1`、`hole_2` 等 ID 分别映射到 A1、A2。多行或不规则布局请给每个孔填唯一的 `coordinate`。例如要把 `hole_2` 绑定到第二行首孔，填写 `coordinate = "B1"`。修改配置后重启服务加载示教点。未配置或重复映射的坐标会在任务启动前被拒绝。

`lift_distance_mm` 是夹取后的固定提拉距离，单位是毫米，沿基坐标系 Z 正方向叠加到 `pick_action` 的 Z 值。当前实现不根据孔位几何自动计算提拉方向；若工位的安全方向不是基坐标系 Z，应重新示教独立的提起点或后续扩展点位模型。

缺少配置文件不会阻止程序启动；执行时会返回“工位未配置”或“缺少示教动作”的明确错误。

## 动作阶段

### 放入试管

按顺序创建同一工位、同一孔位的四个 `SHAKER_TRANSFER` 节点，`operation = place`：

1. `safe_in`
2. `place`
3. `release`
4. `safe_out`

调用前应确保夹爪已经夹持试管。处理器不负责试管从离心机或其他工位的来源流程。

### 夹取试管

按顺序创建六个节点，`operation = pick`：

1. `open`
2. `safe_in`
3. `pick`
4. `grip`
5. `lift`
6. `safe_out`

每个阶段都是独立节点，可以暂停、停止和恢复，但不能跳过阶段或中途换工位/孔位。完成后夹爪保持夹持状态，后续流程负责移动到目的地并释放。

## 设计边界

当前处理器统一编排机器人和末端夹爪，不自动检测孔内是否有试管，也不负责振荡仪的启停、夹持状态传感器或震荡参数。若需要库存追踪，可以在上层流程中记录每个 `hole_id` 的占用状态；若需要设备通信，再单独增加振荡仪 provider，不改变点位处理器。
