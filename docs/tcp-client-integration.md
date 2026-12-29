# TCP 客户端接入指南

本文面向调用已保存流程的客户端开发者，适用于 Python、C#、Java、C++ 等支持 TCP Socket 和 JSON 的客户端。当前协议版本为 `1`，不是 WebSocket，也不是 HTTP。

服务端架构与部署限制见 [多协议任务服务](remote-task-service.md)，流程输出配置见 [流程节点输出](workflow-outputs.md)。

## 1. 启动服务与快速验证

仅在本机联调时，可以在已被主配置 include 的 `config/fragments/server.toml` 中设置：

```toml
[server]
security_enabled = false

[server.websocket]
enabled = false

[server.tcp]
enabled = true
host = "127.0.0.1"
port = 8766
```

主配置 `config/config.toml` 的 `include` 必须包含 `"fragments/server.toml"`；只创建子文件不会自动加载。主配置中的同名设置优先于子配置。

在两个终端分别运行：

```powershell
# 终端一：模拟模式启动，不控制真实机器人
uv run robot-llm --simulation

# 终端二：列出当前 Robot Profile 的已保存任务
uv run --env-file .env python examples/network/tcp-task-client.py

# 使用上一步返回的真实任务名称执行
uv run --env-file .env python examples/network/tcp-task-client.py --task 移液
```

示例客户端源码：[tcp-task-client.py](../examples/network/tcp-task-client.py)。支持单任务和 `--parallel` 独立多任务联调，不自动续租或重试。

非本机访问建议启用认证和 TLS：设置 `security_enabled=true`，在 `.env` 配置 `SERVER_AUTH_TOKEN`，并在 `[server.tcp]` 配置 `tls_certificate_path`、`tls_private_key_path` 和监听地址。客户端使用可信 CA 校验证书及主机名：

```powershell
uv run --env-file .env python examples/network/tcp-task-client.py --host robot.example.com --ca certs/ca.pem --task 移液
```

`127.0.0.1` 只能由服务端本机连接。不要通过关闭证书验证解决 TLS 错误，也不要向他人提供真实 Token。

隔离内网中如需无认证明文接入，可设置 `[server] security_enabled=false`、`[server.tcp] host="0.0.0.0"`，证书和私钥均留空。服务端会警告但不阻止启动。客户端连接服务端实际局域网 IP（不是 `0.0.0.0`），无需认证和 `--ca`，但仍需 `control.acquire` 才能执行任务。该认证开关同时影响 WebSocket；任何可访问端口的客户端都可申请控制权，请通过防火墙限制来源，不要开放公网。

## 2. 分帧与消息分发

- 建立 TCP 长连接，使用 UTF-8；每条消息是一个 JSON 对象，末尾必须追加换行字节 `\n`。
- 不要假设一次 `recv()` 就对应一条消息。持续缓存收到的字节，按换行拆分；一包可能包含多条消息，一条消息也可能跨多个包。拆分完整行之后再解码 UTF-8、解析 JSON。
- 不发送 UTF-8 BOM、长度头、HTTP 头或 WebSocket 握手。
- 默认请求帧上限为 65536 字节（包含末尾换行）；输出可能使响应大于该值，客户端不要把请求上限直接当作响应上限。
- 默认每连接每秒最多 30 条请求、300 秒未收到客户端消息会断开。服务端推送不等于客户端心跳。

每个请求包含以下公共字段，业务参数直接放在顶层，不使用 `params` 包装：

```json
{"version":1,"request_id":"client-001","command":"ping"}
```

`request_id` 必须是 1～128 个 ASCII 字母、数字或 `._:-`，建议使用 UUID。普通新请求使用新 ID；同一次执行在不确定是否受理时重试，必须保留原启动 ID。

同一连接会混合收到两类消息：

| 类型 | 识别方式 | 客户端处理 |
| --- | --- | --- |
| 请求响应 | 含 `request_id` 和 `ok` | 按 `request_id` 分发给对应请求 |
| 运行事件 | 含 `event` 和 `run_id` | 按 `run_id` 更新运行状态；没有请求级 `ok` |

**不能把“发请求后的下一行”始终视为该请求的响应。** 执行期间发送查询、心跳或取消时，下一行也可能是运行推送。正式客户端应使用单一读取循环统一分发消息，并为写入操作加锁，避免多线程写坏 JSON 行。

普通成功与错误响应：

```json
{"version":1,"request_id":"client-001","ok":true,"status":"ok"}
{"version":1,"request_id":"client-002","ok":false,"error":{"code":"authentication_required","message":"此操作需要先完成认证"}}
```

字段错误、未知字段、未知指令会被拒绝。无法识别请求 ID 时错误响应的 `request_id` 可能为 `null`；超长帧或连接级错误也可能直接断开。客户端必须处理 EOF 和超时。

## 3. 调用顺序与指令

标准顺序：连接 → 认证（启用时）→ 列出任务 → 获取控制权 → 启动任务 → 接收最终事件 → 释放控制权。

| command | 额外请求字段 | 说明 |
| --- | --- | --- |
| `ping` | 无 | 公开连通性检查，返回 `status="ok"` |
| `authenticate` | `token` | 对当前连接认证，返回 `authenticated` |
| `task.list` | 无 | 返回 `tasks` 名称数组，需认证或关闭认证 |
| `control.status` | 无 | 公开查询，返回 `lease`，无人持有时为 `null` |
| `control.acquire` | 无 | 获取共享控制租约；其他连接持有时拒绝 |
| `control.heartbeat` | 无 | 当前控制连接续租 |
| `control.release` | 无 | 释放当前连接的租约，返回 `released` |
| `task.run` | `task`，可选 `hole`、`holes`、`on_not_detected` | 持有控制权时启动已保存任务 |
| `station.list` | 无 | 列出工位 ID、别名、类型、臂别和规格，无需控制权 |
| `rack.status` | `rack` | 查询试管架规格、库存和预留，需认证或关闭认证 |
| `rack.init` | `rack`、`occupied`，覆盖时加 `confirmed` | 持有控制权且执行空闲时写入整架库存 |
| `shaker.status` | `shaker` | 查询振荡仪已示教坐标、库存和预留，无需控制权 |
| `shaker.init` | `shaker`、`occupied`，覆盖时加 `confirmed` | 持有控制权且执行空闲时写入振荡仪完整库存 |
| `run.status` | `run_id` | 查询同一操作身份的运行，不需要控制租约 |
| `run.cancel` | `run_id` | 持有控制权时请求取消同一操作身份的运行 |
| `execution.pause` / `execution.resume` | 可选 `run_id` | 暂停或恢复；多个任务同时运行时必须指定，需控制权 |
| `safety.emergency_stop` | 无 | 全局软件急停，涉及所有任务和设备，需控制权 |

关闭认证只省略 `authenticate`，**不省略 `control.acquire`**。重新连接必须重新认证、重新获取所需控制权。Token 优先读取 `SERVER_AUTH_TOKEN`，旧的 `WEBSOCKET_AUTH_TOKEN` 为后备；示例客户端在环境中存在 Token 时自动发送认证。

例如逐行发送：

```json
{"version":1,"request_id":"auth-001","command":"authenticate","token":"<实际密钥>"}
{"version":1,"request_id":"list-001","command":"task.list"}
{"version":1,"request_id":"control-001","command":"control.acquire"}
{"version":1,"request_id":"execute-001","command":"task.run","task":"移液"}
```

等待每个操作的成功响应，再进行依赖该操作的下一步。`task.list` 示例：

```json
{"version":1,"request_id":"list-001","ok":true,"tasks":["移液","液面检测"]}
```

只接受当前 Profile 已保存且允许远程执行的任务。`task.run` 只允许临时指定孔位和液面未检出策略。客户端无法上传流程、传入文件路径或修改其他动作参数。服务端忙时不排队，也不会隐式连接设备、回零或初始化设备。任务必须先满足服务端执行预检。

需要统一起停、失败联动或等待所有分支汇合时，使用[含并行分支的父流程](workflow-parallel.md)，只发一次 `task.run`。
需要分别控制、分别返回结果时，可按下文启用独立任务并发。

在 GUI 的“另存为流程”窗口勾选 **允许远程调用** 并保存，任务才会出现在客户端列表中；未勾选时按名称直接调用也会返回 `task_forbidden`。新任务和未包含该设置的旧任务默认关闭。打开已有任务再保存可修改此设置；取消勾选并覆盖原名即可撤销开放。该设置保存在流程文件顶层的布尔字段 `allow_remote`，不需要迁移旧文件。已受理任务不会因撤销此设置而自动停止，历史查询与同 ID 回执去重仍可使用。本地执行以及作为其他任务的子流程不受此开关限制。

左侧“已保存任务”列表使用网络连接图标表示允许远程调用、显示器图标表示仅本地，悬停可查看完整说明。远程图标表示任务自身已开放，不表示绕过认证、控制权、白名单或设备预检，也不表示网络服务当前已启动。

已有任务可选中后点击列表顶部的编辑图标，或右键选择“编辑任务属性…”，直接修改名称与远程调用开关，无需打开画布。改名不会复制任务或保存当前画布；与其他任务重名时拒绝覆盖。改名后客户端需使用新名称，配置中的名称白名单、欢迎任务等引用需自行核对；已插入其他流程的子流程快照不会被自动改写。

### 3.1 按坐标取放试管

先用 `task.list` 核对任务名称，用 `station.list` 获取实际工位 ID（见 §3.2）。下列请求各自独立，发送 `task.run` 前先取得控制权。**取或放由已保存流程决定**。例如流程「试管架抓取」只包含一个试管架工位，可在本次执行中指定 A2。

```json
{"version":1,"request_id":"pick-001","command":"task.run","task":"试管架抓取","hole":"A2"}
```

坐标按库存界面的行列标记填写。字母表示行，数字表示从 1 开始的列。小写会转为大写。请勿发送数字孔号、`A0` 或 `A01`。下表对应本项目天机双臂配置，其他 Profile 以 `racks/stations.toml` 和 `rack.status` 返回的行列数为准。

| 工位 ID | 规格 | 坐标范围 | 示例 |
| --- | --- | --- | --- |
| `tj_left96` | 96 孔，12 行 × 8 列 | A1 至 L8 | A2 为第 2 孔，B1 为第 9 孔，L8 为第 96 孔 |
| `tj_right24` | 24 孔，6 行 × 4 列 | A1 至 F4 | B1 为第 5 孔，F4 为第 24 孔 |

多工位任务使用 `holes`，键为流程中的工位 ID，值为坐标。以下任务名称及两种工位 ID 均仅作示例，需先保存并开放对应流程。

```json
{"version":1,"request_id":"move-001","command":"task.run","task":"96孔取放到24孔","holes":{"tj_left96":"L8","tj_right24":"F4"}}
{"version":1,"request_id":"shake-001","command":"task.run","task":"振荡仪取管","hole":"A1"}
{"version":1,"request_id":"shake-002","command":"task.run","task":"试管架放入振荡仪","holes":{"tj_left96":"A3","shaker_1":"A4"}}
{"version":1,"request_id":"shake-003","command":"task.run","task":"试管架放入振荡仪","holes":{"tj_left96":"A5"}}
```

- `hole` 只适用于恰好有一个孔位工位的任务。`holes` 可指定部分或全部工位。两种字段互斥。未指定的工位沿用保存的选孔模式。
- 如果振荡仪各阶段均选“自动选择孔位”，`shake-003` 会从试管架 A5 取管，放入振荡仪按配置顺序找到的第一个空孔。自动取管则找第一个有管孔。只操作振荡仪时可直接省略 `hole` 和 `holes`。自动模式必须先在[设备菜单中盘点振荡仪库存](shaker-transfers.md#盘点库存与自动选孔)或通过 `shaker.init` 按实物盘点。初始化后固定、远程、自动三种模式都检查占用。满载、空载、指定孔不可用或未核对的预留会阻止启动。
- 如果振荡仪任一阶段选择了“由远程调用指定”，则必须提供该工位坐标。上例中 `shaker_1` 需已示教 A4；仅传试管架 A3 会返回 `invalid_request`，不会启动取管。传坐标而非孔位 ID 或界面别名。要再次转移，使用新的 `request_id` 和所需坐标。
- 指定坐标对本次任务中该工位的所有取放阶段、子流程和循环生效。指定后每轮都使用同一孔；如需循环自动换孔，请将对应工位设为自动并省略它的坐标。不要发送 `@auto` 或 `@remote`。调用结束后，已保存的流程保持原样。相同请求重试应复用原 `request_id`，再次取放应使用新 ID。
- 在振荡仪“退出到安全位”节点导出 `/coordinate`，例如命名为 `shaker_hole`，任务成功后可从 `result.outputs.shaker_hole` 读取实际孔位。循环收集全部时读取每项的 `value` 和 `source.loop_iteration`。见[流程节点输出](workflow-outputs.md)。
- 启动前会检查所有指定的试管架孔位。取管要求有管，放管要求空孔。跨架转移时建议同时指定源孔和目标孔，这样可在抓取前发现目标孔已被占用。执行到预留阶段仍会复查实时库存，指定孔不可用时不会自动换孔。坐标格式错误、越界或任务未引用该工位都会在启动前被拒绝。
- 振荡仪取放使用 [振荡仪示教配置](shaker-transfers.md) 中的夹取点和放入点。可用 `coordinate="B1"` 映射已示教的孔，或直接将孔 ID 命名为 `B1`。未配置坐标的 `hole_1`、`hole_2` 分别对应 A1、A2。多行布局需明确映射。无匹配或多孔重名时拒绝执行。

### 3.2 查询和初始化整架库存

**先查工位，再查库存。** 下列指令只读写当前 Robot Profile 的库存记录，不会移动机械臂或产生运行事件。库存来自人工盘点和已完成的取放，不是实时传感器测量。仿真和真机分别保存。启用认证时先认证；查询无需取得控制权。

#### 发现工位

```json
{"version":1,"request_id":"stations-1","command":"station.list"}
```

响应示例（为便于阅读已换行；线上仍是一行 JSON）：

```json
{
  "version": 1, "request_id": "stations-1", "ok": true,
  "stations": [
    {"type":"rack","id":"tj_left96","label":"96孔试管架（左臂）","arm":"left","rows":12,"columns":8,"capacity":96},
    {"type":"rack","id":"tj_right24","label":"24孔试管架（右臂）","arm":"right","rows":6,"columns":4,"capacity":24},
    {"type":"shaker","id":"shaker_1","label":"振荡仪 1","arm":"left","capacity":3,"coordinates":["A1","A2","A4"]}
  ]
}
```

- `id` 是服务端 `racks/stations.toml` 或 `shakers/stations.toml` 中 `[stations.<ID>]` 的 ID，**不是显示别名 `label`、规格名或机械臂名**。调用时用实际 ID 替换示例值。
- 列表包含配置的试管架和成功加载的振荡仪。列出工位不代表已盘点、标定就绪或设备在线；没有工位时返回 `stations: []`。
- 振荡仪只列示教过的孔，`coordinates` 按配置顺序排列，不能根据容量推算。若存在未映射（`null`）或重复坐标，振荡仪远程库存接口返回 `not_ready`，需配置唯一坐标并重启服务。

#### 查询库存

```json
{"version":1,"request_id":"stock-q1","command":"rack.status","rack":"tj_left96"}
{"version":1,"request_id":"stock-q2","command":"shaker.status","shaker":"shaker_1"}
```

示例响应：

```json
{"version":1,"request_id":"stock-q1","ok":true,"rack":"tj_left96","rows":12,"columns":8,"simulation":true,"initialized":true,"occupied_count":2,"occupied":["A1","L8"],"pending":null,"next_pick":"A1","next_place":"A2"}
{"version":1,"request_id":"stock-q2","ok":true,"shaker":"shaker_1","capacity":3,"coordinates":["A1","A2","A4"],"simulation":true,"initialized":true,"occupied_count":1,"occupied":["A2"],"pending":null,"next_pick":"A2","next_place":"A1"}
```

| 字段 | 含义 |
| --- | --- |
| `simulation` | `true` 为仿真库存，`false` 为真机库存 |
| `initialized` | 首次盘点前为 `false`，省略 `occupied_count`、`occupied` 和 `pending`；不是全部空孔 |
| `occupied_count`、`occupied` | 已提交的有管数量和完整坐标清单；不能用数组末项推算下一孔 |
| `pending` | 已预留尚未完成的坐标，无预留为 `null`。中断遗留的预留须在设备端核对实物 |
| `next_pick`、`next_place` | 当前自动取管、放管候选坐标；无管时前者为 `null`，满载时后者为 `null`。未初始化或存在预留时两者均为 `null` |

每次从头查找首个可用孔。试管架按蛇形顺序扫描（96 孔架 A1 → A8 → B8 → B1 …），振荡仪按 `coordinates` 的顺序扫描。例如前 8 孔有管，取走 A1 并完成后，两种试管架的 `next_place` 都是 A1。查询只提供快照，不锁定目标；执行时按实际库存重新检查。

#### 初始化或覆盖库存

`rack.init` 和 `shaker.init` 需要 `control.acquire`。仅在执行空闲且没有未完成预留时操作。第一次盘点可省略 `confirmed`。覆盖已有库存必须先核对实物，再发送布尔值 `confirmed=true`。以下写入示例各自独立：

```json
{"version":1,"request_id":"stock-full-001","command":"rack.init","rack":"tj_left96","occupied":"full","confirmed":true}
{"version":1,"request_id":"stock-empty-001","command":"rack.init","rack":"tj_right24","occupied":"empty","confirmed":true}
{"version":1,"request_id":"stock-part-001","command":"rack.init","rack":"tj_left96","occupied":["A1","L8"],"confirmed":true}
{"version":1,"request_id":"shake-stock-001","command":"shaker.init","shaker":"shaker_1","occupied":["A2"]}
```

`full` 表示全部有管，`empty` 或 `[]` 表示全部空孔。数组是**该工位所有有管孔的完整清单**，未列出的孔全部置空。坐标不能重复，振荡仪不接受未示教坐标或内部孔 ID。示例响应：

```json
{"version":1,"request_id":"stock-full-001","ok":true,"rack":"tj_left96","rows":12,"columns":8,"simulation":true,"initialized":true,"occupied_count":96,"duplicate":false}
{"version":1,"request_id":"shake-stock-001","ok":true,"shaker":"shaker_1","capacity":3,"coordinates":["A1","A2","A4"],"simulation":true,"initialized":true,"occupied_count":1,"duplicate":false}
```

响应丢失时，同一身份使用原 `request_id` 和原参数重试。回执保留期内返回 `duplicate=true` 时，本次没有重写库存，`occupied_count` 表示原请求写入的数量。请用对应的 `rack.status` 或 `shaker.status` 读取最新库存。每次新盘点应分配新的 `request_id`。

### 3.3 液面检测结果

在「离心管液面检测」节点勾选「将结果作为流程输出」，选择「补液判断（文字）」对应的 `/result`，输出名称填 `decision` 并保存流程。调用时无需传入阈值。

```json
{"version":1,"request_id":"level-001","command":"task.run","task":"液面检测"}
```

确认 `status="succeeded"` 和 `result.outputs_complete=true` 后，读取 `run.finished` 或 `run.status` 里的 `result.outputs.decision`。按未舍入的实测高度与换算后阈值比较。

| 测量情况 | `result.outputs` |
| --- | --- |
| 高度大于或等于阈值 | `{"decision":"不需要补液"}` |
| 高度低于阈值 | `{"decision":"需要补液"}` |
| 未检出管身或可靠液面 | `{"decision":null}` |

未检出时保留 `decision` 键并返回 JSON 空值。相机、模型或标定故障仍会导致任务失败。检测动作只返回判断，不执行加液。

联调时，在流程的液面检测节点上勾选「模拟检测」，选择「模拟返回」并重新保存任务。默认「随机返回」在每次执行时独立判断；也可选「固定返回：需要补液」或「固定返回：不需要补液」来重复测试指定分支。以上配置均不取帧、不推理，其他动作仍照常执行。返回方式由节点决定，不是 `task.run` 的请求参数。查询和同一请求的去重重试不会重新执行；修改任务后请用新的 `request_id` 发起测试。

**返回方式不改变输出路径。** 例如固定返回「需要补液」时，选择 `/result` 并命名为 `decision`，读取 `result.outputs.decision`；选择「全部结果」并命名为 `vision_result`，则读取 `result.outputs.vision_result.result`。服务端不会自动添加 `decision` 字段。

单独导出 `/result` 无法区分模拟和实测。选择「全部结果」时，模拟检测返回 `simulated=true`，`method` 为 `random_decision`（随机）或 `fixed_decision`（固定）。两者均为 `height_px=null`、`detected=false`、`fallback_used=false`，`refill` 与 `sufficient` 仍对应返回的文字判断。详见[液面检测输出](workflow-outputs.md#离心管液面检测)。

如需布尔值，可单独导出 `/refill` 或 `/sufficient`。未检出时两者默认都是 `null`。可通过「未检出时的布尔值」或单次请求的 `on_not_detected` 指定布尔值。该参数只在实际检测未检出时生效，不改变 `/result` 的文字结果，也不会覆盖模拟判断。

| `on_not_detected` | 未检出时的 `refill` | `sufficient` | `fallback_used` |
| --- | --- | --- | --- |
| `refill` | `true` | `false` | `true` |
| `sufficient` | `false` | `true` | `true` |
| `unknown`（默认） | `null` | `null` | `false` |

例如选「全部结果」并命名为 `liquid`，未找到液面且设置 `on_not_detected="refill"` 时，`result.outputs.liquid` 包含以下字段。

```json
{"detected":false,"reason":"meniscus_not_found","height_px":null,"threshold_px":null,"refill":true,"sufficient":false,"result":null,"fallback_used":true}
```

只有正常取帧和推理后未找到管身（`tube_not_found`）或可靠液面（`meniscus_not_found`）才应用上述策略。检出时始终按实测高度判断，`fallback_used=false`。

### 3.4 用示例客户端联调

按实际任务名称和库存选择命令。示例客户端在写库存或执行任务前自动申请控制权。`--holes` 接受 JSON 对象，`--occupied` 接受 `full`、`empty` 或逗号分隔的完整有管孔清单。

```bash
uv run --env-file .env python examples/network/tcp-task-client.py --station-list
uv run --env-file .env python examples/network/tcp-task-client.py --rack-status tj_left96
uv run --env-file .env python examples/network/tcp-task-client.py --shaker-status shaker_1
uv run --env-file .env python examples/network/tcp-task-client.py --shaker-init shaker_1 --occupied A2 --request-id shake-stock-001
uv run --env-file .env python examples/network/tcp-task-client.py --rack-init tj_left96 --occupied full --confirmed --request-id stock-full-001
uv run --env-file .env python examples/network/tcp-task-client.py --task 试管架抓取 --hole A2 --request-id pick-001
uv run --env-file .env python examples/network/tcp-task-client.py --task 96孔取放到24孔 --holes '{"tj_left96":"L8","tj_right24":"F4"}'
uv run --env-file .env python examples/network/tcp-task-client.py --task 液面检测 --on-not-detected sufficient
```

## 4. 受理、进度与最终结果

`task.run` 成功响应表示已受理，不表示动作完成：

```json
{"version":1,"request_id":"execute-001","ok":true,"run_id":"abc123","status":"accepted","duplicate":false,"steps":5,"arguments":{}}
```

保存 `request_id` 与 `run_id`，用于故障恢复和查询。重复提交可能返回已有运行的状态，不能假设响应状态始终是 `accepted`。

受理响应、运行事件和 `run.status` 用 `arguments` 回显本次传入的参数。比如传入 `"hole":"a2"` 会得到 `"arguments":{"hole":"A2"}`。未传参时该对象为空。

该连接随后自动接收 `run.status`、`run.progress`、`run.finished`。进度推送按约 200ms 检查状态，可能合并快速步骤，不保证逐节点完整回放。每个连接同时订阅其提交的各个运行，按 `run_id` 区分，终态或断线时结束订阅；`run.status` 查询不会建立订阅。

最终成功事件示例（离心管液面检测节点导出 `/height_px`，对外名称为 `height_px`，单位为像素）：

```json
{"version":1,"event":"run.finished","run_id":"abc123","task":"液面检测","arguments":{},"status":"succeeded","execution_request_id":"level-002","created_at":1794550776.94,"updated_at":1794550777.03,"result":{"code":"","operation":"","device_id":"","error_category":"","raw_error_code":"","outputs":{"height_px":198.0},"outputs_complete":true,"message":""}}
```

客户端应同时判断：

1. 顶层 `status`：`succeeded`、`failed`、`cancelled`、`unknown` 是终态；`unknown` 需人工核对，不能视为成功。
2. `result.outputs_complete`：是否完整采集本次流程的输出；失败、取消可能保留部分输出。
3. `result.outputs`：仅含流程节点**显式配置的导出**，不是所有节点参数或全部内部结果。未配置导出时 `{}` 是正常结果；`outputs_complete=true` 不保证其中存在特定业务字段。
4. 业务字段是否存在、类型和范围是否符合双方约定。字段名、单位由流程配置和业务能力共同约定，不要仅凭流程成功就假定存在液面高度。

输出支持 JSON 对象、数组、字符串、数字、布尔值和 `null`。循环节点的收集模式可能返回数组，具体结构见 [流程节点输出](workflow-outputs.md)。目前只有已接入输出链路的动作提供数据，配置导出不会自动产生新的视觉测量能力。

例如客户端从终态消息读取：

```python
result = message.get("result", {})
outputs = result.get("outputs", {})
if message["status"] == "succeeded" and result.get("outputs_complete"):
    if outputs.get("height_px") is not None:
        height = outputs["height_px"]
        # 按双方约定继续校验数值类型、单位和合理范围。
```

### 并发调用多个独立任务

在实际加载的 `config/fragments/server.toml` **已有的** `[server]` 下设置并重启服务：

```toml
[server]
max_concurrent_tasks = 2  # 默认为 1；TCP 和 WebSocket 共用总上限
```

先在仿真环境中保存两个仅包含等待动作、允许远程调用的任务，例如“等待A”和“等待B”，再运行：

```powershell
uv run --env-file .env python examples/network/tcp-task-client.py --parallel 等待A 等待B
```

示例按顺序申请启动，等待每个已受理任务的 `run.finished`。如果某次提交被拒绝，停止后续提交，等待已受理任务结束后以非零状态退出。并发模式只传任务名；如需指定各自的孔位，请分别构造下列协议请求。重试单个任务用 `--task` 和它原来的 `--request-id`，不要重新提交整组。

1. 在同一连接取得一次控制权。先提交第一个任务，收到 `accepted` 后即可提交第二个，不用等第一个结束。每次新执行都用不同的 `request_id`，即使任务同名也一样。
2. 分别记下两个受理响应的 `run_id`。用一个接收循环按 `request_id` 匹配请求响应，按 `run_id` 分发事件；期间继续续租。两个任务的完成顺序不确定。
3. 示例中将 `<左任务ID>`、`<右任务ID>` 换成真实返回值。暂停、恢复和取消仅作用于指定任务。一次任务失败不会自动取消另一个独立任务。

```json
{"version":1,"request_id":"left-001","command":"task.run","task":"左臂任务"}
{"version":1,"request_id":"right-001","command":"task.run","task":"右臂任务"}
{"version":1,"request_id":"status-001","command":"run.status","run_id":"<右任务ID>"}
{"version":1,"request_id":"pause-left","command":"execution.pause","run_id":"<左任务ID>"}
{"version":1,"request_id":"resume-left","command":"execution.resume","run_id":"<左任务ID>"}
{"version":1,"request_id":"cancel-right","command":"run.cancel","run_id":"<右任务ID>"}
```

服务端在启动前检查整个流程（含后续步骤、子流程、循环和并行分支）。同一机械臂、同一工位或其他独占设备冲突、达到上限、已有独占执行时，返回 `busy`，不排队。暂停中的任务仍占用资源和名额。不同孔位不代表能同时占用同一工位。GUI、AI 和临时动作序列仍独占执行；并发不增加控制权持有人数。

天机双臂真机还需满足[控制器并行条件](workflow-parallel.md)：`[robot].move_block = 1` 且 `[robot_providers.tianji].parallel_arm_motion = true`。未启用或控制器不支持时，不允许两个任务同时使用该控制器。资源互斥不做轨迹碰撞检测。

## 5. 查询、取消和心跳

查询：

```json
{"version":1,"request_id":"query-001","command":"run.status","run_id":"abc123"}
```

查询响应含 `ok=true`、本次查询的 `request_id`，以及 `run_id`、`status`、`task`、`execution_request_id`、时间和 `result`。`execution_request_id` 才是原始启动 ID；不要与查询 ID 混用。可轮询直至终态，避免超过限流。

持有控制权时可取消：

```json
{"version":1,"request_id":"cancel-001","command":"run.cancel","run_id":"abc123"}
```

返回 `status="cancel_requested"` 只是收到取消请求，仍需等待终态。取消不是硬件急停，也不保证机械臂立即停稳。

需要长期保留控制权时发送 `control.heartbeat`，根据租约返回的 `expires_in_seconds` 在到期前续租，并持续处理异步推送。`ping` 不代替控制续租。租约到期、断线或释放控制权不会自动取消已受理任务；需要取消时先确认并取得控制权，再发取消。

## 6. 断线恢复与安全重试

### 暂停、恢复与双臂软件急停

以下操作需先认证（启用认证时）并取得控制权。省略 `run_id` 的暂停、恢复仅适用于应用有一个活动任务的情况；有多个时返回 `invalid_execution_state`。指定 ID 时仅能操作同一身份的已保存任务。软件急停始终作用于全部任务，不接受单任务范围，也可在没有任务运行时调用。

```json
{"version":1,"request_id":"pause-001","command":"execution.pause"}
{"version":1,"request_id":"resume-001","command":"execution.resume"}
{"version":1,"request_id":"emergency-001","command":"safety.emergency_stop"}
```

暂停/恢复响应为 `ok=true`、`run_id`、`status="pause_requested"` 或 `resume_requested`。暂停不打断当前节点，节点结束后才暂停；没有可操作任务或状态不允许时返回 `invalid_execution_state`。不得把暂停响应视为机械臂已停稳。

软件急停复用 GUI 的安全停止服务，取消当前任务并发送设备级软件急停（天机双臂），还会执行现有安全状态与控制会话释放逻辑。响应为 `ok=true,status="stop_report",report={...}`；必须检查 `report.complete`、`report.errors`、`report.execution` 和 `report.devices`，`ok=true` 仅表示取得了报告，并不表示全部停止成功。SDK 阻塞调用未退出时可返回不完整报告，不会强制重置任务状态。该指令不是实体急停，不提供安全等级或立即停稳保证。服务处理停止报告期间，同一 TCP 连接的后续请求会等待；正式客户端应设置足够的响应超时并继续区分运行推送和请求响应。

WebSocket 使用 `execute_task` 启动、`run_status` 查询，`pause`、`resume`、`stop` 支持指定 `run_id`；`emergency_stop` 是全局操作。

- 断线、超时、未收到受理响应都不代表任务未启动；客户端本地等待超时也不是任务取消。
- 已知 `run_id`：重连、认证后调用 `run.status`。
- 未知 `run_id` 时，重连、认证、获取控制权后，用**原 `request_id`、相同的任务名和全部原参数**再次提交 `task.run`，利用去重取得原运行。不要换 ID 自动重跑。
- 同一操作身份下，同 ID 的任务名称或参数不同会返回 `request_conflict`。同一 Token 的连接共享操作身份。关闭认证时也共享无认证身份，因此不同客户端的新请求 ID 必须避免冲突。
- 服务端重启会将未完成回执标为 `unknown`，不会自动恢复执行。必须先核对现场设备，不能自动重跑。
- 默认回执保留七天；超出保留期限不保证去重。回执不是对物理动作 exactly-once 的保证。

示例客户端查询已有运行或复用启动 ID：

```powershell
uv run --env-file .env python examples/network/tcp-task-client.py --run-id abc123
uv run --env-file .env python examples/network/tcp-task-client.py --task 移液 --request-id execute-001
```

## 7. 常见问题

| 现象或错误码 | 检查与处理 |
| --- | --- |
| 连接被拒绝 | 应用是否运行、日志是否显示 TCP 服务已启动、include 是否生效、地址端口是否正确、端口是否被占用 |
| 一直无响应 | 是否发送末尾 `\n`、是否误用 WebSocket、是否遗漏 `flush`、是否正确解析完整行 |
| `authentication_required` | 认证启用时先发送有效 Token；本地确需无认证时显式关闭配置 |
| `invalid_credentials` | 核对服务端与客户端环境中的 Token，修改服务端环境后重启应用 |
| `control_required` / `control_busy` | 获取控制权或处理其他连接占用；不能绕过租约 |
| `task_not_found` / `task_forbidden` | 使用 `task.list` 返回名称，核对 Profile、保存状态和 `task_allowlist` |
| `invalid_request` | 核对顶层字段、工位 ID、坐标范围、振荡仪映射、未检出策略与任务节点是否匹配 |
| `confirmation_required` | 该工位已有库存，核实全部孔位后才可用 `confirmed=true` 覆盖 |
| `inventory_pending` | 试管架或振荡仪有未完成的预留，请在“设备 → 试管架与振荡仪管理”核对实物并保存盘点，再执行任务 |
| `request_conflict` | 同一 ID 的任务或库存参数发生变化。重试须保留原参数 |
| `history_full` | 回执数量达到上限。检查服务端的保留期限和数量配置 |
| `invalid_workflow` / `not_ready` | 按返回消息检查流程、设备、工位标定及指定孔库存。源孔应有管，目标孔应为空 |
| `busy` | 当前有执行或资源占用，完成后再由业务方决定是否发起新执行 |
| `run_not_found` | 核对运行 ID、身份、当前 Profile、回执是否已过期 |
| `outputs={}` | 检查节点输出设置是否保存、动作是否实际产生该字段；任务成功不等于配置了输出 |
| 收到事件却没有 `ok` | 这是运行推送，按 `event`/`run_id` 分发，不当作请求失败 |

服务端错误堆栈只写日志，不发送给客户端。排查时记录请求 ID、运行 ID、时间及错误码，避免记录 Token。
