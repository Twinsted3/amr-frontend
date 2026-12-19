# 服务器与 RoboKit 接口

适用于完整仓库的配置车队。所有示例只使用本机回环和独立运行库。现场控制、设备维护和对外发布仍需另行授权。[启动与复验](../README.md) · [逐项登记表](../console/field/robokit_contract.py) · [端到端用例](../tools/robokit_protocol_trial.py)

## 入口与数据方向

浏览器通过本地 HTTP 访问 `console/app.py --mode field`。服务器以 TCP 客户端连接每台控制器，控制器监听，推送和请求各用自己的通道。配置 `mode=loopback` 时只允许 127.0.0.1，端口按 `base + 标准端口 − 19204` 计算。预览图使用 `base+9`，对应协议定义的 HTTP 9301。浏览器不传 TCP 地址、端口、裸指令或控制器脚本。端口仅开放给本机测试进程。

| HTTP 入口 | 操作与判据 |
|---|---|
| GET /api/health | ready 检查线程及库可读，dispatch_ready 还看在线、地图、空闲合格车与阻断状态。具体任务仍须重新校验 |
| GET /api/state、/api/field/state | 档案与实时业务快照。按车辆 ID 选取 vehicles 中的项。features 为获准功能，interfaces 为扩展组，operations 为具名操作，status_queries 为当帧补查 |
| GET /api/field/events | 最近 100 条事件，完整历史在本地库。未决时按任务号、车辆、授权和段号复核 |
| POST /api/field/roster | 提交 op、id 和当前 revision，登记或修改使用 alias 和 profile。陈旧修订拒绝。已获准的备用设备来自 reserve |
| POST /api/field/controller | vehicle 和 op 必填。查询、申请、释放、扫图、点动、重定位、叉高、软急停等由服务器再次核准。扩展操作见下文 |
| GET /api/field/scan.png?vehicle=V1 | 仅本次受控扫描期间读取指定车 PNG。没有图像不等于扫描结束 |
| POST /api/field/map-application | id 为地图库内部版本号。所有车辆核对载图成功才切换。隔离环境可显式传 reference=true，仅用于普通站空载通行，不允许搬运和充电 |
| POST /api/field/execute-record | 提交草稿 id、kind、revision、map_id；循环作业另传 repeats。工艺字段由服务器按已保存版本转换 |
| POST /api/field/fleet/tasks | 批次传 map_id 和 orders。重复相同内容不重新发车。同号异单或任一非法行拒绝整批。执行控制按 operation、id 和当前阶段校验 |
| POST /api/field/fleet/tasks 的线路操作 | close_path / open_path 须提供 map_id、path 和 confirm=true。等待当前授权清场，按 3059 逐车回读。部分切换失败时维持冻结，以原操作重新核对 |
| 同入口 stop_after | 仅已暂停停稳的普通移动，另传原 grant 与中间段 task_id。3068 截停省略点位动作，须确认取消后续段并核实实际停车点 |

示例订单为 `{"map_id":2,"orders":[{"id":"demo1","type":"move","target":"LM2","priority":0}]}`。替换为当前已核实的图版和合法站点。返回 received 表示已处理请求数。终态和货态从 state 与实际回读核实。搬运用 transport、pickup、target 和 exit，补能用 charge、target 和 exit。车型要求可传 model，预计载荷为 weight_kg。指定车用 robot，不指定时交由调度分配。

**配置式服务的 JSON 请求。** 采用 UTF-8，可带文件开头的 BOM。对象任一层有同名字段、正文不完整或含非有限浮点数时返回 400，不调用对应业务操作。车号、授权、确认等字段即使重复值相同也不能重复填写。摘要和报文记录中的数字、布尔、字符串各保留原类型。

### 原任务页的读取和提交

`GET /tasks` 由服务器按启动配置显示“到站与车队调度”。只有 `field` 模式且配置了 RoboKit 车队才显示这个链接。它只导航到 `/tasks/fleet`，不申请控制权、不派单。实际动作仍走原业务入口。

任务管理页在 `field` 模式读取 `GET /api/field/state`，并按需分页读取 `GET /api/task-management/path` 与 `GET /api/task-management/chain`。每次列表读取有 2.2 s 等待时限，包含读取响应体。该值只用于浏览器读操作。实时状态读取失败时，列表保留原内容并限制为查看。单个草稿列表读取失败时保留其旧草稿，阻止在该列表直接编辑、执行或删除。当前列表未完整读到时，页脚显示“条数待核实”，路径任务的统计卡暂不显示数量。刷新成功后才按读取结果显示总数和分页。恢复后按最新状态、原修订号与授权判断。保存、执行及其他写请求均不套用这个时限，页面不会按读超时自动重发。

### 变更、待命与历史

任务类型 return 为明确目的站的空载返程。standby 到指定普通站后保留车辆和站点，wait_s 取 0 至 86400 秒，缺省 0 表示人工结束。原地待命核对位置、控制权、空载及队列，不虚构移动报文或发送时刻。计时结束和人工结束均重新核对实车状态。

操作仍发往 `/api/field/fleet/tasks`。读取当前单据后提交 id、operation、map_id、revision 和 confirm=true。已授权任务还须原 robot 和 grant。revision 为该任务修订号，随状态变化递增，旧表单须刷新。

| operation | 参数与结果 |
|---|---|
| expedite | 将排队任务提至紧急队列。不能抢走已授予的路权 |
| replace | target 为另一个 LM。仅空载类任务，原始单号重复提交时返回当前记录 |
| reassign | new_robot 为已纳入、能力匹配的其他车。未取货的普通排队搬运可调车。交接和已授权的作业段禁止强制转派 |
| finish_standby | 仅在 standby 阶段有效，核实停车与空载后释放本次任务 |

替换或转派空载在途单前，先 pause，等待状态为 paused。选择有后段的普通站 task_id，按 3068 截停，核实后段取消后才可 resume 至中间站。旧车终态、位置、停稳、空载和队列对账后才申请新授权。已在 holding 等待线的任务可核实后直接退役未下发路径。首次合法请求时间、发送记录和旧授权留在原单。

`GET /api/field/fleet/history?limit=25` 按登记序号降序返回历史。下一页追加 before 返回值，末页为 null。可筛选 state，或用 id 精确查询单号、历次授权、货物确认和最近 500 条相关事件。查询无控制写入。见[订单复跑工具](../tools/robokit_order_trial.py)。

### 调度策略

配置车队快照的 policy 包含 revision、settings、effective 和 basis。任务根路径 `/api/field/fleet/tasks` 可提交下列请求。仅限所有纳入清单的控制器均有权限、图版及策略修订匹配、未冻结时处理。策略保存在当前运行库。换库时采用独立配置 dispatch_policy 或隔离默认 adaptive。

```json
{"operation":"policy","map_id":2,"revision":1,"confirm":true,
 "settings":{"mode":"adaptive","normal_wait_s":300,"weights":{"travel":1,"congestion":1,"energy":1}}}
```

设置项可单独更新。权重须为 0 到 10 的有限数，不可全为零。策略为 adaptive、balanced、distance 或 classic，计算见[算法说明](../调度算法说明.md)。已派任务的 selection 对应当次决策，后续转派保留 earlier_selections。请求重放不得绕过图版、锁、原授权和状态复核。

### 区域、道路与恢复

操作统一发往 `/api/field/fleet/tasks`。写入须确认当前 map_id 和 confirm=true。地图、权限、车辆状态或操作对象不符时返回 HTTP 409，保留原授权及请求时间。

| 操作 | 参数与结果 |
|---|---|
| set_traffic_zone | 另传 traffic.revision 作为 revision、zone、stations 和整数 capacity。以指定站点及其被路径覆盖的范围计入占用。在途不允许改容量。stations 为空数组可解除同名限流 |
| set_charger | 另传 traffic.revision、charger、布尔值 available 和核实原因 reason。已隔离的 CP 不参与新补能，在该桩有未结授权时不能改检修状态 |
| close_path / open_path | 若传 defer=true，可在普通任务在途时登记切换。停止新授权，原任务确认清场后逐车核对 3059。已授予等待线或正在执行联合让行时禁止直接修改。cancel_path_request 仅可撤回同一路线尚未发至控制器的请求 |
| reset_paused | 仅模拟授权支持 reset 和 redispatch 的设备。需要已确认暂停的 grant、robot、revision、id、reason。核对 1012、停稳、未决段和货物后，6004 复位，保留暂停。继续需独立执行 resume |
| confirm_clear | 若任务在路中取消或失败，rk_road_holds 的记录继续阻断新授权。必须已在原段的普通停车站，另传 id、robot、grant、station 和人工复核 reason。只读两次重复核实控制器，不靠重定位或人工点击更改物理位置。原终态保留 |

`GET /api/field/fleet/traffic` 读取最近 100 起等待环和 100 条冲突。protected 代表没有可证明的安全让行，rotating 为逐辆执行中，resolved 表示全部原业务及让行完成，interrupted 表示单据发生变化或旧计划未成功。人工解除需独立核实处置事件，不能按 interrupted 数量直接推算。

### 多工位与交接

每次确认交接库位，1310 必须返回当前工位唯一绑定的非空库位标识。6901 发起检测，1803 回查同一整数序号，核对目标库位唯一、连接状态为整数 0、占用为所需布尔值。交接已经开始后若反馈缺失、条目结构损坏或占用冲突，原单保留授权和占用，等待核对。未发段须按实际阻断阶段处理，不能推定取卸完成。

单车搬运可追加 `"additional":[{"pickup":"Q","target":"D"}]`，按顺序完成 1 至 15 对附加取卸后才驶离。取卸点为 AP。普通 AP 须倒入正出，进入与退出经过同一 LM。配置 prepoint 时须与前置站相符。前置站、工艺高度、叉载、终态或停车证据不一致均保留占用。

有显式 `workcell` 的 AP 由 [工位规划](../console/field/robokit_docks.py) 读取 [共享工位定义](../warehouse_dispatch_ws_20261104/src/warehouse_sim/warehouse_sim/workcell.py)。按图版、车型、载重和托盘匹配。可在订单指定 `pallet` 为 `800x1200`、`1000x1200` 或 `1000x1000`，单位 mm。指定后需双方登记。调姿 maneuver、倒入 ingress、正出 egress 各自按地图有向边授权，限速 0.28 m/s，封路不能绕过工位路线。每个停点按 1110、19301、1004、1005 和 1028 交叉核验，清场还需满足距离、位姿和工位外廓条件。取货后按下游工位和本车限制复核实重。

3066 载有第 105 页 §3.2 的 ForkLoad、ForkUnload 和行驶叉高。举升目标为 `pickup_height_m + fork_zero_m`，下放目标为 `dropoff_height_m + fork_zero_m`。如取货需要栈板识别，必须具备 `pallet_recognition`，下发 `recognize:true`。推送和主动查询可证明任务终态与取货实效。独立控制器的 recognized 事件仅供本机检查，不把它写成车端独立识别接口。选项 `--without-recognition` 和 `--fault no-recognition` 分别测试缺模块、执行识别失败。

service_s 为预计服务时间，独立虚拟车按该值模拟停靠作业等待。timeout_s 从调姿、倒入或正出各自的授权意图起算。超时即保留占用，迟到终态仍须核实停稳、位置和货物后才能在 CAS 复核。向 `/api/field/fleet/tasks` 提交 `operation=review_dock`、id、robot、map_id、grant、revision、当前最后一段 task_id、confirm=true 与 note。每次仅允许复核该段，下一段派发前重查全部条件。见 [10 组独立试验](../tools/robokit_workcell_trial.py)和 [Edge 复验](../tools/robokit_orders_browser.py)的 `--cases docks`。

双车交接示例适用于 [独立货架试验](../tools/robokit_cargo_trial.py) 的路网。必须同时具备 handover、transport、bin、io 及独立库位标识，订单指定两车和唯一标签。

```json
{"id":"delivery","robot":"V1","type":"transport","pickup":"P","target":"D","exit":"B2",
 "handover":{"station":"X","exit":"B1","robot":"V2","rfid":1001}}
```

首车取 P、卸 X、驶离至 B1，接续车才可申请 X 至 D 和 B2 的路权。用 1310 绑定单个货位，6901 请求检测，1803 复核同一检测序号、设备状态和占用，1015 核对随车标签，1028 核对称重和高度。每次确认写入 rk_cargo，按授权与段组索引，任务保留 custody、exchange、wire_sends。标签不匹配时显示实际标签，不放行接续车。车端配置 `--inventory` 为库位到正整数标签的 JSON，重启必须沿用初始清单和 `--state-dir`。不同进程之间不共享此模拟货架。

### 取货计划、实物和凭证

新作业凭证中，`at_ns` 表示货叉样本核对时刻。`verified_ns` 表示本阶段核对通过的时刻，交接时包含 RFID 和该阶段要求的库位检测。两者均为服务进程读取的本机单调时钟，单位纳秒。核对失败不会写入成功凭证。驶离核实后才记录清场时刻。旧记录缺少后一个时间时，保留原值，不能据前一个时刻认定已经放行。

`GET /api/field/state` 的任务和 `GET /api/field/fleet/history?id=订单号` 的 jobs 使用同一口径。读 `custody` 时先看 state 和原 grant，不能从 station 推定实物已在该站。尚无有效凭证时 holder 可以为 null。读取旧记录时也不展示取货预留或标签冲突中的推定持有人，保留原始库。

| custody.state | station 和 holder 表示什么 | 处理 |
|---|---|---|
| pickup_pending | station 是计划取货点。holder 为空 | 不保证有货。检查原段终态、叉高、称重与适用的标签 |
| aboard | 本次授权已核实带货，holder 为车辆 | 暂停后继续前再查原车、授权及当前载荷 |
| dropoff_pending | station 是预定卸货点。holder 记录上次确认的持货车 | 尚无本次卸货凭证，不向接续车放行 |
| at_station | holder 为已确认卸货站 | 驶离另看 cleared 与 cleared_ns。只有满足该阶段的清场条件才能接续 |
| mismatch | 指定 tag 与实际标签检查不符，holder 为空 | 保留观察值和原占用，禁止把未知标签当作指定货物 |

`rk_cargo` 的 round 是实际凭证所在轮次。一张两轮单在首轮退出后重新申请授权。若第二轮缺货，保留第一轮的取货、卸货、驶离记录，第二轮停在待核对。不能把首轮凭证复用为第二轮取货成功。旧单人工复核中的 observed 可以是采样时间，不能当作 RFID 列表。

### 充电与通道释放

`type=charge` 的 target 必须是 CP，exit 指向可达的普通站。进桩仍走 3066 并按 1110 核对所有段。接触桩后保存 `contact_ns` 和初始电量。6005 开启后，推送及主动 1007 都出现实际增量，才记录 `power_rise_ns` 与 `rise_soc`。达到停止条件或中止时请求 6005 断电。需要推送和主动查询同时确认停止供电，才发驶离段。

多段进桩的订单可在同一运行实例内生成 `charge_entry`，记录接桩车号、授权、图版、段号、站点、末边、离桩路线、推送时间和核查时刻。上游清场前还要复核 1004、1005、1028、1060、1110、身份、载图、定位、空载与停稳。最后进桩边、CP 和离桩路线持续占用至实际驶离。单段进桩或旧库缺少凭证时保留原占用。已有凭证的订单在重启后须按原段再次核对。缺失历史、错车、错图、读数不一致时保护原授权。

`operation=stop_charge` 针对充电中的原车，界面提交当前订单、车号、授权、修订与图版。确认驶离后记录 `charge_exit_ns`，中止单状态为 cancelled，不写正常完工的 `complete_ns`。正常补能成功会有两个时刻。订单追溯显示相应阶段，原始值见 `GET /api/field/fleet/history?id=业务号`。试验入口为 `tools/robokit_traffic_trial.py 新目录 --cases dock-entry` 和 `tools/robokit_orders_browser.py 新目录 --cases charging`。

自动补能选择其他桩位时，历史记录的 `energy.alternative` 包括原候选桩 `plug`、本轮拟保留该桩的车辆 `vehicle`、本车往返增程 `extra_m` 和本车单独估算上限 `allowance_m`，距离均为米。三车及以上联合预判还可包含 `group_size`。各车按自己的估算速度折算，整组共用一份时间预算。实际选用的桩以本单 `spec.target` 为准，另一辆车的执行须查其自身授权和控制器反馈。普通近桩选择可能没有 `alternative`，旧记录无需补写字段。不会把这些本地解释字段附加到 RoboKit 车辆报文。

### 任务链定高、前移和识别文件

原任务管理保存任务链后通过 `/api/field/execute-record` 执行。工艺段仍由 3066 下发。下列为两组独立的 **链内步骤**，不能当作独立控制端口的请求。先确认当前车停在起点、同版地图有普通站直连边和已核准的机构能力。载货用搬运订单，定高试验只允许空载。速度字段由服务器按任务链限制转换。

~~~json
[{"source_id":"A1","id":"B1","operation":"ForkHeight","start_height":0.15,"fork_mid_height":0.36,"end_height":0.18,"maxSpeed":1.4},
 {"source_id":"B1","id":"A1","operation":"ForkHeight","end_height":0.29}]
~~~

- 高度以 m 计。定高至少给出行驶高度或结束高度，所有高度在本车核定范围内。行驶终点以 `end_height` 优先，缺省取 `fork_mid_height`。通过 1028 和推送各自确认自动模式、空载和高度，误差须小于 0.005 m。
- 前移车在受控回环中显式登记 `reach_limit_m`，范围 0.01–0.30 m。行程不超过本车限制，单独校验所需外廓。每次伸出后下一段只允许以下原地收回。离开前，1028 和推送都须给出有效的 `forward_val`、`forward_in_place=true`，目标误差小于 0.002 m。未核实收回时不能普通撤销或行车。收到拒绝也不自动重发。

~~~json
[{"source_id":"A1","id":"B1","operation":"ForkForward","fork_dist":0.16},
 {"source_id":"SELF_POSITION","id":"SELF_POSITION","operation":"ForkForward","fork_dist":0}]
~~~

- 搬运单的可选 `recfile` 形如 `shelf/standard.shelf`。文件名主体仅允许 1 至 64 个英文字母、数字、下划线或连字符。原车和需要再次取货的接续车均需识别与资源读取能力。首腿和每次取货前通过 1798 确认 users 的 shelf 目录中只有一个匹配文件，非目录。取货段写入 `recognize=true` 及 `recfile`，保存识别请求与实物核实记录。文件存在仅证明可以引用，最终仍要核实取货和卸货。测试见[货叉和识别专项](../tools/robokit_fork_trial.py)。
- 交接暂停时的 6901 仅刷新库位观测。若应答 40102，原单仍暂停，保留资源和货物归属，待设备停稳可用后重新核对。禁止据此开放其他设备写入。

### 任务恢复

恢复只接受原任务 id、robot、map_id、grant、confirm=true 和对应操作参数。重启先核实设备、现有锁、图版、位置和 1110。有效请求仍须经过发送前核对。示例见[故障复跑工具](../tools/robokit_fault_trial.py)。

| operation | 附加条件与结果 |
|---|---|
| resend | task_id 为 1110 明确返回连续 404 的首段。仅普通空载任务，核实原意图、前缀完成、原车停车、无副作用和两次独立推送后，用原 ID 重发缺失后段。已拒绝、已终结、已重发和证据不足时拒绝 |
| retry_leg | task_id 为 blocked_send 记录的首段。仅处理调用 3066 前明确拦截的搬运意图或已断电的离桩意图。提交原单的最新 revision，离桩和同时核对多车时必填。仅确认请求中的一单，保留原授权和段号。已发后无应答不适用 |
| redo | new_id 为新业务单号。复核失败或已取消的普通任务及实际停靠，保留原终态，用新授权和新段号重做。原单只关联一个后继 |

**未发段的证据。** 需有恢复及相应业务权限。核对当前图版、车辆、授权、段号、历史发送和持久意图。1110 对前一批返回完整成功状态，对待发批逐段明确返回 404，空数据无效。首段接续交接货物还需确认交货车已清场。复核取卸凭证、标签或库位时沿用原工艺。离桩需核实接桩、实际增量和达标记录，或有据可查的中止记录，另确认断电且仍在原桩位。其他未决车不能凭 404 解锁。只有逐车核实明确未发、停稳且占用互斥的情形，才可保留其占用并处理本车。成功响应包含 id、grant、task_id，表示已安排发送，实际执行仍须观察后续反馈。

### 旧库接续、乱序与重启

车辆已经执行过的段要先与 1110、控制器状态和原 `rk_intents` 对齐。旧版未登记货物凭证的普通单车搬运，必须走专用复核。多对取卸、接力或含识别文件的旧任务不按单次取货补录。下列两项由 CAS 调用 `POST /api/field/fleet/tasks`。公共字段为 `id`、`robot`、`map_id`、`grant`、`revision`、`confirm=true`、原取货段 `task_id`、实际持有人 `holder`。取货仍在车上时 holder 为原车号，卸货后为原卸货站。必须依据当前状态提交，过期修订无效。

| operation | 操作与后续状态 |
|---|---|
| review_legacy_load | 另需 1 至 160 字的核对说明 note，首尾空白不计。核实原意图、每段历史、两次新推送和主动读数。成功写入 `rk_cargo` 的 legacy_load_review，保留实际核查时间。暂停时仍需明确继续。若车端已完成当前旧段，保持待核状态 |
| approve_legacy_step | 仅用于 `legacy_stopped` 且仍处于 `legacy_hold` 的待核单。再次比对持有人、原取货段和已持久化的凭证，确认后进入 checking。后续动作仍按最新车况及原授权复核，已做取卸不重放 |

预检发现推送回退或重复时，只对尚未调用 3066、无交接的段开放一次有限等待窗口。共用 950 ms 截止时刻，释放车辆串行锁后等新计数，再执行完整的只读预检。期间失权、时间过期或其他核对失败均停止下发。记录 `preflight_waits` 或 `blocked_send`。发送后失联要对账，不使用该窗口重发。连续对两车恢复时最多额外等 360 ms，让已恢复车辆的推送与历史一致，再复核所有车和授权。见[时钟回退](../tools/robokit_clock_trial.py)及[旧库升级](../tools/robokit_upgrade_trial.py)用例。

### 扫图数据与分层地图

6100 的 slam_type 取 1、2、3、4，分别为离线 2D、实时 2D、离线 3D、实时 3D。默认由 scan_preview 选择 2D。3D 只在明确支持 spatial_maps、localization 和 diagnostics 的隔离车上开放，按 1025 和 1100 核实状态。页面 4 型采用 real_time=true。附录另有 false 样例，两种请求均能在隔离控制器上触发连续上传。6101 后轮询 1025。2D 导航草稿、测量日志与完整 3D 版图分开保存与标注。

| 传输 | 范围和证据 |
|---|---|
| TCP 19210 上的 17002 | 处理穿插在正常应答前及连续到达的 Message_MapLog。每帧上限 2 MB，检查三轴长度、有限坐标与测距角度配对，页面最多显示最新帧的 512 个投影点 |
| UDP 19301 | 旧版回环配置 version=1 且 legacy_scan_udp=true 时，启动 6100 前监听本车映射端口。只接收试验控制器约定的源端点，控制器启动参数为 --version 1 --legacy-scan-udp。与 TCP 19301 任务推送独立 |
| 附件 1780、1800 | 1780 只见到请求和 list 字段，无官方应答号。试验客户端 raw_index_reply 与控制器 --raw-index-reply 配对，工具使用 50178，不能据此推论现场编号。另需 resources。rawmaps 提交原扫描 ticket，按连续 index 每次最多读取 4 个用户目录压缩文件。每个 ZIP 仅含一个 rawmap。落库和游标递增同事务。原件按 GET /api/field/scan-files/{ticket}/{index} 下载 |
| 3D 地图 2025 | 在原地图库导入后缀 .smap 的 ZIP，HTTP 为 POST /api/field/maps/spatial，类型 application/octet-stream，最大 16 MB。只在内存中校验根目录 info.json、0.smap 和 0.3dsmap。每个文件最大 16 MB，总展开不超过 32 MB。编辑另存新图时保留点云及未知字段，更新导航层和冗余图名。下载原版本返回原文件。2025 发送完整 ZIP，4011 回读导航层，再核对 1302、1300、1022、站点和控制权。同名已有 3D 图还须匹配本版本原车端回执 |

只进行已说明字段的格式复核与坐标预览，不在服务器重建三维场景。既有同名 3D 地图没有本库载图回执时，不能仅凭导航层相似认定其三维内容一致。故障样例和独立字节断言见[辅助通道复跑](../tools/robokit_maplog_trial.py)和[Edge 地图操作](../tools/robokit_maplog_browser.py)。

### 位置读回与放行条件

19204 上的 1004 请求无数据，应答为 11004。协议中的 `x`、`y` 单位为 m，`angle` 单位为 rad，`confidence` 的范围是 0 到 1。站点外的 `current_station` 可以是空字符串。字段可缺省，动作判定时仍须有可信的位置证据。示例应答为 `{"x":0,"y":0,"angle":0.1,"confidence":0.99,"current_station":"A1","ret_code":0}`。布尔值不能表示坐标、角度或置信度。

[位置证据](../console/field/robokit_evidence.py)要求用于核实的坐标及朝向为有限数值，0.8 ≤ 置信度 ≤ 1。[重定位](../console/field/robokit_site.py)返回的 `readback` 表示定位状态、坐标和方向是否达到此次核对条件，派单另查推送和图版。车辆调试页将本次定位未核实的结果单独标为红字。车队列表的“已定位”取自 `localization_valid`，需要有效的定位状态、坐标、朝向和置信度，不能只看 `reloc_status`。对指定位置的定位，平面距离须小于 0.08 m，圆周角差的绝对值须小于 0.1 rad。

[自动派发和到站](../console/field/robokit_fleet.py)分别核对停稳推送与 1004 主动读回。两个样本的站点名、坐标和朝向必须相符。起点和工位仍按各自规则核实。发车前拒绝时检查 `blocked_send`。已发车后若读回不可信，保留原授权及任务，恢复有效读数并完成连续停车核对后才能推进。

同一连接串行收发，19301 推送单独建立连接。控制器资料建议同端口请求间隔 100～200 ms。回环验证使用快速状态查询，测得的派单与控制时间只能用于对应环境。实际控制器的处理频率和同端口约束仍须确认，不能为缩短时延省去身份、权属、地图、货叉和任务队列核对。

### 发车与恢复前的交叉核对

与协议 024、041 对照。19204 状态通道的 1007 → 11007 返回 `battery_level`，比例取值 0 至 1。1028 → 11028 返回 `fork_height`（m）、`fork_pressure_actual`（kg）和 `fork_auto_flag`（布尔值）。协议允许缺省的字段不能凭空补出许可。推送缺少整组货叉数据时，按已有补查规则读 1028。运动所需读数仍不完整时保留具体原因。

- 计划承担的任务使用持久化的 `reserve_soc`。控制器推送和主动读取都要覆盖该值。原单 404 仅在规定的原号重发条件全部满足后才可重发。继续执行前要重新检查两次。断电指令仍可先发，确认断电、桩位和余量后才能下发离桩段。
- [货叉核对](../console/field/robokit_forks.py)要求两侧自动许可均为真、叉高在车型范围内且相差小于 0.005 m。空载要读到数值零，带货须为正且不超过额定值。工位载荷、举升目标和前移轴另按工艺复核。布尔值不能代替实际测量。第一次读到矛盾值时，本次发车已被阻止，后一笔正常值不会抵消它。
- 例如 1007 返回 `{"battery_level":0.01,"charging":false,"auto_charge":false,"manual_charge":false}` 时，即使推送电量为 0.85，也不能执行门槛为 0.204 的任务。电量不足时，执行记录同时显示推送、主动回读及本段需求的百分比。显示值经舍入，判断用原始数值。首段未发时检查 `blocked_send`。带货下一段或离桩段明确未发时保留原授权，与 [恢复逻辑](../console/field/robokit_recovery.py)核对。仅当原意图、实物与历史一致时可复核原段，不能换号覆盖。到站后空载或叉高未核实，保留占用，等新的停车证据。

### 报警和清错回查

状态端口 19204 的 1050 应答 11050。对照协议 043 和附录 226，`fatals`、`errors`、`warnings`、`notices` 是记录数组。推送缺省时只接受本次主动补查，缺少列表不能按空列表处理。调度读取一条记录时使用报警码本身作为键，值是自 Unix 纪元起的整数秒，`desc` 为描述，`times` 为正整数次数。例如以下为本机构造的非阻断警告。

```json
{"54900":1697436477,"desc":"Test warning","times":1,"code":54900,"timestamp":1697436477}
```

附录 226 说明较新版本增加 `code` 与 `timestamp`。保留旧格式，出现新字段时必须和原有编号、秒值一致。`dataTime` 的表格类型和示例有差异，不用它代替原时间戳或判断放行。当前控制配置接受五位 5 开头的十进制报警键，重复、歧义、布尔时间戳、类型不符或缺少必要字段均须核对。描述性扩展字段不参与授权。告警键的核对实现见 [alarm_codes](../console/field/robokit_evidence.py)。

4009 只清除 Error。无指定编号时复核 Error 为空，传入 `error_codes` 时只核实对应编号已不存在。4800、4801 复查第三方 Error 52900，4802、4803 复查第三方 Warning 54900。五项操作均按 1050 和同车持权后的新推送交叉核对对应级别。已应答但回读无效或不一致时保留原票号，不能显示为已核实。操作核对通过不代表车辆已满足所有行驶条件。

## 线协议

16 字节大端头依次为同步字节 5A、版本字节、16 位序号、32 位数据长度、16 位类型和 6 字节内部区。版本 1/2 对应 3.4/3.5 报文。JSON 请求用 ASCII 转义，接收 UTF-8。长度按字节计算。1799 和多语言试验音频的 JSON 路由长度在帧偏移 12–13，后接二进制。常规数据上限 2,000,000 字节，大图等为 16,000,000；HTTP 入站体上限 12,000,000。默认不压缩，显式支持 gzip 和 zlib 的双向或单向组合，压缩前后均检查大小。未支持的方式拒绝。

| 端口 | 主要用途 |
|---|---|
| 19204 | 1000 身份、1004–1007 车况、1012 急停、1021/1022 定位载图、1025 扫描、1028 货叉、1050 报警、1060 当前锁、1110 按段状态、1300–1303 地图与路径。该端口也有写操作，不能按端口整体授予读取权限 |
| 19205 | 2000/2010 限时开环，2002/2003/2004 定位，2022 或已配置的 2025 载图 |
| 19206 | 3066 直连连续的指定路径，3001/3002 暂停继续，3067 清队列，3068 受控截停，3059 线路开关。3051 只用于已核准的隔离单车试验 |
| 19207 | 4005/4006 控制权，4009 人工处理后清错，4010/4011 上传下载，4091 全局推送配置。启动不重写全局配置 |
| 19210 | 6004 软急停，6005 充电继电器，6040/6041 货叉，6100/6101 扫描和 17002 二进制日志 |
| 19301 | 19301 主动推送及本连接 9300/19300。另链 9301 报文仅按试验配置解释，与 HTTP 端口分开 |

1000 的版本 1、序号 1 空体请求样例为 `5A 01 00 01 00 00 00 00 03 E8 00 00 00 00 00 00`。应答类型 11000，车名 vehicle_id、设备 id、model 和 version 需核实。1060 必须确认本连接端点和昵称；推送及主动查询不一致时停止放行。状态推送时间按带时区的 create_on 校验，接收年龄上限 650 ms，车辆时间与本机偏差须小于 950 ms。缺少压力或称重传布尔值不能判为空载。控制器电量 0–1，距离和叉高为 m，速度 m/s，角度通常 rad，3058 的 rot_degree 为度，称重为 kg。

响应缺省 ret_code 或值为 0 仅说明调用未报告错误。40000 不可用、40001 缺少参数、40002 类型不符、40003 参数非法、40020 控制权异常、40051 地图不存在、40102 设备忙。收到明确拒绝时保留会话。常规请求等待约 0.8 s，大图约 10 s。超时、错序、断线或数据区不合法时终止该通道，重新连接不隐式重发写操作。1110 省略 task_ids 查询最近完成及所有未完成，空数组只查询空集。状态 4、5、6 分别为完成、失败、取消，0、7、404 不能当作清场证明。

## 能力与反馈

在车辆条目中按需填写 interfaces 数组。只填写所需类别。features 缺省使用部署原有许可上限，显式空数组可用于缺能力反例。capacity_kg 上限 2000，min_height 和 max_height 在 0.085–1.60 m 内。firmware 可以绑定明确的版本字符串。配置与库绑定，能力配置不同的试验用独立库。legacy_location 配合 localization 在旧版核对坐标后调用 2003，map_transfer=combined 使用 2025，map_suffix 可设 .smap。现场配置拒绝试验写能力。

具名操作使用 `POST /api/field/controller`。例如在已配置 diagnostics 的本机虚拟车上查询 `{"vehicle":"V1","op":"device","action":"runtime","parameters":{}}`。响应包含 api、sequence 和 result。写入还须传本次唯一 ticket、confirm=true、map_id、清单 revision，清错须附 reason。二进制附件使用 attachment 的 Base64。按[字段校验](../console/field/robokit_devices.py)限制路径、大小、类型和操作范围。状态 acknowledged 只证明收到应答，verified 表示完成规定的本机回读，mismatch 表示回读冲突。设备未决时保留原 ticket，不换号盲发。试验使用合成素材、站点、传感器和无位移的 station_check 预存链，不能推断现场设备实际安装了这些模块。

**隔离设备的两项只读查询。** 单独选择所需接口组。两项均使用 19204，不写控制器、不产生写入票据，不据此取得行驶、取货或补能许可。只在本机回环配置启用，原 `robot_calibration`、`recognition` 组不会自动获得新查询权。

| 具名操作与接口组 | 请求与应答 | 参数及结果 |
|---|---|---|
| `calibration_devices`，`calibration_inventory` | 1509 → 11509 | 第 52 页。请求无数据区。`result.calib_list` 按设备列出可用字段，`is_calibrated` 是是否已标定，`available` 是能否标定。空列表和缺报保留原值，不据此推测传感器状态 |
| `camera_image`，`camera_images` | 1668 → 11668 | 第 57 页。`type=2D_image` 只取原图，不能附带 tag。`2D_recognition` 和 `recognize_all` 须传 `tag`。成功数据为图像字节，HTTP 的 `result` 返回 `bytes` 和 `base64`。错误 JSON、空数据和不匹配的应答不能作为图像 |

例如 `{"vehicle":"V1","op":"device","action":"camera_image","parameters":{"type":"recognize_all","tag":"chargerspot/fork.chargerspot"}}`。本机还接受 `pallet/local.pallet`、`shelf/standard.shelf` 两个指定样例。不接受其他路径或附件。独立控制器用合成 PNG 区分原图、裁剪图、带框图。协议未限定图片编码。识别图不证明已接桩或取货，也不表示修改了标定。

两种标定状态查询均使用 19204 和空数据区。只查诊断状态，不启动或写入标定，不产生调度许可。原始应答保留在 `result`，本次选用的字段名、状态及可选描述放在 `calibration`。响应号不符、选用的状态无效或控制器拒绝时返回错误，不改用另一编号。

| 操作与能力 | 请求与应答 | 解释 |
|---|---|---|
| `robot_calibration_status`，隔离车显式配置 `robot_calibration` | 1510 → 11510 | 按第 53 页读取 `calib_status.status` 整数。0 无、1 正在标定、2 成功、3 失败。`desc` 可给出传感器名 |
| `calibration`，配置 `sensors` | 1023 → 11023 | 第 88 页规定有 `calib2_status` 时忽略 `calib_status`，只有未报新字段才读旧字段。原样返回整数状态，不套用 1510 的枚举 |

涉及协议歧义的 4356、1665、1676、4353、6034 只在显式开启对应 draft 组选项时测试。附加 9301 也须显式选择 `push_id`。模拟验证仅说明该解释可互通。没有向现场开放这些候选，也不允许在调度中使用安全输入屏蔽、未核实的标零或任意脚本部署。

**4356 清除对象。** 第 126 和 156 页分别指货物形状与货架描述，端口 19207、空请求体和应答号 14356 都相同。第 126 页示例标了 35 字节却未列正文，回环按两页的“无数据区”试验。不能靠帧版本、序号或成功应答区分对象。禁止顺次尝试两种解释。

隔离配置显式开启 `draft_shape`，`shape_target` 必须和 `clear_shape` 操作的 `parameters.object` 一致。独立控制器的 `--draft goods` 或 `--draft shelf` 通过 1000 的可选 `features` 数组声明对应的测试模块 `loopback.4356.goods` 或 `loopback.4356.shelf`。这两个名字仅供本机样例使用，甲方协议未定义其含义。发包前重新查询身份，要求仅有一个同名试验模块，`active` 为布尔真且无到期字段。缺失、重复、过期条件不明、对象不符或旧虚拟车没声明模块，均在写入票据和发送 4356 前拒绝。收到应答仍然只记 `acknowledged`。现场配置禁止声明这组接口。

### 具名动态障碍物

隔离部署须给对应车辆配置 `interfaces` 中的 `obstacles`。读取用 `op=device, action=obstacles`（1019），写入另须有 maintenance 权限、停稳空载、持锁、身份和当前图版核对，车队无在途和排队任务。下列 action 从 `POST /api/field/controller` 进入，写前先归档一次性票据与目标清单。

| action | 请求 | 参数和核实内容 |
|---|---:|---|
| body_obstacles | 4350 | 在车体坐标系按顺序给出四角。核对推送与 1004 的停稳位姿后，用当时的平移与朝向转成地图坐标 |
| world_obstacles | 4351 | 地图坐标系下的有名矩形。新建不能覆盖同名对象 |
| remove_obstacles | 4352 | 每项仅给 name。禁止无名清空。未登记对象需查明来源并逐个具名 |
| obstacles | 1019 | 对照 user_objects 的名称、边数和四条线段。允许线段反向和乱序。距离误差上限为 1 mm 和最短边的 1% 两者中较小值 |

每个写请求可传一个对象或 1–32 项数组。矩形对象包含 `name`、`x1,y1` 至 `x4,y4`，单位 m。例如独立试验里 V1 停于 A1，中心线通往 B1。下例只说明合成报文，图号、清单修订和票据需与本次隔离实例匹配。

~~~json
{"op":"device","vehicle":"V1","action":"world_obstacles","parameters":{"name":"closed","x1":3.7,"y1":-0.8,"x2":4.3,"y2":-0.8,"x3":4.3,"y3":0.8,"x4":3.7,"y4":0.8},"map_id":2,"revision":1,"ticket":"close-01","confirm":true}
~~~

`GET /api/field/state` 返回 `user_obstacles` 的 map_id、protected 数量、verified、regions、pending 与 fault。只有地图、控制权、定位和近期整组回读有效时显示已核实矩形。控制器丢失已登记对象时仍保留路权限制，可先核对缺失原因，再在原图用原几何和一次新授权恢复。地图版本变化或几何不一致时禁止猜测放行。这里仅按 1019 中具名对象在地图坐标下回读的解释验证，不能把传感器的相对坐标直接叠到地图上。

若写入回执缺失或几何不符，原库重启仍保留 `rk_barrier_pending`。从车辆调试点击“核对动态障碍物”，或按原车、原图、原票据和当前清单修订提交 `op=verify_obstacles`、`confirm=true` 与非空 reason。服务器检查两次不同的停稳帧和两次 1019。与目标一致为 verified，仍为原清单为 not_applied，其他情况继续保护。核对不会重发写入、解除急停或恢复运动。操作结果保存在 `rk_device_ops`，活动矩形和操作记录在同一事务中更新。见[障碍物核对](../console/field/robokit_obstacles.py)、[独立虚拟车检查](../console/sim/robokit_equipment.py)和[故障复跑](../tools/robokit_obstacle_trial.py)。

### 选配动作如何核对

4091 从新建的只读推送连接观察，9300 在原会话观察。两者检查连续 5 帧的设备及锁、时间更新、字段过滤和 4 个实际接收间隔。以中间两个间隔的均值与目标比对，隔离诊断容差取 20 ms 和目标 25% 的较大者。该诊断不能确认控制器重启后是否保持设置。9300 的错误码按原序号返回，不会因明确拒绝误报为配置成功。

6003 设置普通继电器。协议将该接口限定在 SRC2000，本工程仅在隔离回环设备维护中启用。收到 16003 后只读回查 1012 的可选布尔字段 `electric`。字段缺失时只记应答，即使目标为关闭也不补成 false。类型错误或与请求相反时记为 `mismatch`。值相符时再次核对身份和控制权，等待回查后更新的一帧有效推送。新帧若带有该字段，必须同时相符。推送省略该字段时可以用有效的主动回查。在 0.75 s 内没有新帧就不报已核实。回查异常时按原票据核对，不重发 6003。核实范围仅为控制器报告的继电器状态，不据此确认现场触点、解除急停或确认 6005 充电。

- 1071 可用整数或十进制字符串查 4x 寄存器。本地 6086 的地址键限定为 `110` 至 `199` 的三位 ASCII 十进制文本，6049 批次不允许重复外设编号。回查分别使用 1071 和 1100，只接受对应地址或索引的整数值。6001、6002 和 6020 从 1013 查唯一匹配端口，虚拟输入还须核实来源和启用状态。
- 6900 与 1900 比对透传内容时区分嵌套的布尔值与数字。6901 的通用确认核对 1803 检测序号、库位标识、连接和占用字段，不替代工位交接验证。4151 用 1040 核对指定电机、错误码及已返回的报警状态。6000 的 1850 回查包括音频名、播放状态和指定的循环标志。错目标、矛盾回读或不符的值不得计为已核实。
- 本地点云模板 1675 接受 3 至 256 个点，每点只有 `x`、`y`。使用数值或十进制数字串，向控制器发字符串。排除布尔值、非有限数、越界值和转换后丢失非零值的字符串。检查请求类型、模板名和非空 Base64 图像，设置多边形只凭响应不能确认实际写入。6910 检查回复动作和已返回的起止时间格式。1901–1904、4357 等缺少独立的设备状态确认时只标为已应答。试验侧 `--effect-log` 记录脚本开关、模板、货架、继电器、录制和回放状态，由复验程序在进程结束后核对。服务器不读取此文件，不将其作为作业完成条件。

## 复验

在仓库根运行 `python3 -B tools/robokit_protocol_trial.py runtime/typed-probe-01`。须选择未使用的目录。测试启动本机隔离服务器、独立控制器和能力缺失的对照控制器，保存 HTTP 结果及按连接记录的帧。summary.json 列出实际收到的编号，vectors.json 为首个匹配字节样例，rejections.jsonl 为从受控拒绝配置收到的结果。详见[操作指南](../手动操作指南.md)。完整运行数据留在本地。

通过 [服务权限试验](../tools/robokit_permission_trial.py) 检查未配置能力和只读两种情况。HTTP 拒绝后核查目标帧、任务和写入票据均未产生。通过 [设备缺失试验](../tools/robokit_absent_trial.py) 与独立控制器验证相反配置。服务器允许的具名操作已发往设备，设备明确拒绝并回显 40000，HTTP 返回 409。每个写入的 ticket、API 编号、原序号和 rejected 均可在 `rk_device_ops` 找到。两组同为 HTTP 409，处置时需区分发包前和发包后。具体命令见[测试指南](TCP虚拟实车与测试指南.md)。
