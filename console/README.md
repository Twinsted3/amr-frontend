# AMR 调度控制台

## 当前完整服务入口

按[首单指南](../README.md)启动回环虚拟车和原 CAS。车队业务走 `app.py --mode field`、[车队调度](field/robokit_fleet.py)和[协议客户端](field/robokit_tcp.py)。[独立控制器](sim/robokit_controller.py)通过 TCP 收取请求。页面、指令、车辆能力及恢复条件见[接口说明](../docs/系统接口与RoboKit对接说明.md)。

- 日常在仓库根执行 `python3 -B tools/robokit_local.py runtime/plant-01 --scenario plant`，默认浏览器地址为 `http://127.0.0.1:18461`。新建目录用于初次启动。原库按原目录 `--resume`，结束用 Ctrl+C 或 `--stop`。切换场景不要复用同一库。
- 链内定高与前移、工位、货架识别、充电、跨车交接和旧库复核分别校验能力、车况及证据。时钟回退、失权、错图或载态不明时保留相应限制。详见[独立虚拟车与试验](../docs/TCP虚拟实车与测试指南.md)。
- [动态障碍物](field/robokit_obstacles.py)按车端 1019 的完整几何校验。车辆位置调整页只在图版和反馈有效时画已核实矩形。待复核时在原车调试页按票据核对，不重发原操作。
- 无配置的 field、轻量、Gazebo 仍可单独启动。下列日期段记录相应版本的入口。旧双车工具不作为本轮完整车队服务。

## 2026-12-17 · CAS 车辆页面与 RoboKit 操作

`--robokit-config` 与离线实车使用同一份 `common/web/pages/vehicles.html`、`vehicle-debug.html` 及 CAS 样式。恢复左侧列表和分页、右侧基本与状态信息、原新增和编辑弹窗。车辆调试仍是“车辆控制”“自动充电”“车辆位置调整”三个标签。扫图和控制器地图列表在车辆控制内，进入页面不自动获取控制权。车队下单仍在 `/tasks/fleet`。旧固定 Lab 和 PairLab 仍为独立实验模式。

- `GET /api/state` 增加配置车清单修订及可写能力。配置车数字编号取受信清单固定次序，断开或移除其他车辆不重排。列表保留离线车辆。显示的端口为 19301 对应的推送端口，回环模拟为配置基端口加 97。新增只选择本地已批准的备用设备。车型按本项目叉车配置，地址不由浏览器改写。名称与品牌、电机、雷达资料经 `POST /api/field/roster` 保存。未上报的信息保持缺项。
- `/vehicles/{编号}/debug` 按所选车号读取 `GET /api/field/state` 的对应车辆，核对有效图版、控制器地图标识和定位后才绘制位姿。控制页查询与动作仍经 `POST /api/field/controller`。点动限时 250 ms，线速度 0.01–0.10 m/s，转向角速度 0.01–0.05 rad/s，统一在服务器复核。模拟定量调试沿用原速度上限。申请控制权不强占。
- 等待线任务显示 `holding`，只在原始段已完成且再次核实停车、空载、授权和队列后，才可取消未发送的后段。后段仍以 3066 单独下发。补能按原停靠授权处理，重启后和切换供电阶段时复查 1110、19301 与 1007。等待区、自动补能和模拟继电器不开放到现场控制。

## 2026-12-17 · 配置车队按钮与执行反馈

以下为 `--robokit-config` 模式的增量。RoboKit 控制器作为 TCP 服务端。下列验证使用回环控制器，现场选配、时钟、身份、实际载荷、控制权策略和设备联锁待核。无真实场地图或报文。

| 入口 | 执行和核实 | 约束及留痕 |
|---|---|---|
| 车辆新增、编辑、连接、纳入、退出、断开、移除 | POST /api/field/roster 校验设备白名单和 revision。1000、1060、1110、19301 核身份、锁、队列和车况 | 配置中 vehicles 为初始清单，reserve 为备用。只允许编辑别名，增删在首次应用地图前。两种清单及修订号随库保存。失联车辆阻断放行 |
| 控制权、查询、复核、车辆控制 | 4005、4006、1060 核申请释放。2010 点动，2000 停止，6004 软急停。停止和复位后两帧停稳并核 1005，软急停另看 1012 | 未核实不能报告已停稳。模拟复位须二次确认。3055、3056、3058、3003 调试与自动任务互斥，现场禁用 |
| 开始、核对、结束扫图、结果、地图列表及下载 | 6100、1025、6101、1300、4011。scan_sync 只读核实未决开始或结束。实时扫图经 19210 接收 17002，GET /api/field/scan.png 只访问当前持锁扫描车的 /slam | 实车预览需配置 scan_preview 和控制器的 9301 服务，默认关闭。结果延迟时保留 building，继续查 1025。新图在地图库建站、连线再应用 |
| 车辆位置调整、定位取消 | 地图平移缩放和选点只改前端。指定坐标或站点及弧度朝向用 2002，取消用 2004。回查 1021、1004、推送与图版 | 坐标不得越出图幅。仿真控制器仅支持临近已知站点还原，不验证现场定位算法 |
| 提升、下降、定高、停止 | 隔离车 6040、6041，1028 与两帧推送核高度和停车。未决请求保存在 rk_fork | 禁止未核实叉高时下单、换图。仅模拟空载，不代表实车机械限位 |
| 到站、调级、暂停、继续、取消 | 入队和调级为本地事务。3066 发送，1110 与 19301 交叉核对。3001、3002、3067 限自有队列，继续前重核占用 | 活动作业不开放通用撤单。未明终态保留授权。不能由页面提交任意协议号 |
| CAS 自定义任务链 | 普通站点须直连且绑定草稿修订和当前地图。模拟可填 method、maxSpeed、Wait 或 ForkHeight 配 fork_mid_height。按 3066 引用的 3051 参数表转换 max_speed，实际调度只发 3066 | 方向必须符合地图。隔离限速上限 1.5 m/s，非车型额定参数。定高段需核 1028、推送与空载，禁止直接取消。任意动作、脚本和现场附加属性拒绝 |
| 搬运、途经、循环和本轮后结束 | 取卸使用 ForkLoad、ForkUnload 和自定义高度，检查货叉压力、叉高、到站和退出。每轮重新选车和申请路权 | 仅模拟，2–100 轮。独立意图表保留每轮段号。不能据模拟压力推断真实托盘状态 |
| 货物凭证与未决处理 | 追溯按轮次展示取卸及驶离。取货待核和标签冲突不显示推定持有人，卸货未确认时显示上次确认的持货车 | 见[库存和重启反例](../tools/robokit_inventory_trial.py)。未知状态不靠重发解除 |
| 自动充电、停止充电 | 核 CP 接触、6005、1007、电量增长、断电和驶离，停止后记录取消 | 仅模拟。中止不提前释放桩位，实桩端和电气反馈未接入 |
| 维护、安全检查和回执 | 仅模拟到达工位，记录人工说明，复核原授权、位置及空载后再驶离 | 人工确认记录不代表已执行自动维修或硬件检查 |

原站场、固定实验入口和配置车队仍有不同的页面与权限。上述表列出当前覆盖和保留限制，不能据此签署全部原始 CAS 按钮或实车验收。

## 2026-12-16 · 配置车队

[完整操作和复跑](../手动操作指南.md) · [本机配置](field/robokit-loopback.example.json) · [独立控制器](sim/robokit_controller.py) · [执行管理](field/robokit_fleet.py)

在 field 模式以 `--robokit-config` 加载本地配置。模式 loopback 和 field 使用独立数据库归属，车辆清单及仓库与库绑定。默认只读。写操作需要配置 write 与启动参数 --enable-robokit 同时成立，运动另需 allow_motion。配置文件是可信数据源，不能由浏览器提交任意车端 IP 或指令编号。现场多车运动、实车装卸、充电、复位和定量调试仍未放行。无连接和控制实车的授权时只使用回环配置。

| 操作 | 接口与核查 |
|---|---|
| 车队状态与诊断 | GET /api/field/state、/api/field/events、/api/health。按车辆显示连接、定位、所属控制、工作线程及最近事件。发现状态不完整时保留未知 |
| 设备操作 | POST /api/field/controller 按 vehicle 与 op 路由。1000 核设备与车型，1060/4005/4006 管理归属。已知占用时不主动抢回。19301 主动推送，关键动作前复查 |
| 扫图 | 6100、6101、1025。停止后按 return_resultmap 轮询，结果未生成支持稍后再查。保存为新草稿，在原编辑器布站、设置有向连接和行驶属性 |
| 地图 | 1300、4010、4011、2022、1022、1301。控制器同名图先回读比对。逐车确认后记录标识，不一致时阻断。地图数据区限 16 MB，网页导入仍有独立大小限制 |
| 定位 | 2002、2004、1021 和推送。重定位可选自动或按已知站点加弧度朝向。需要额外确认定位的旧固件仍待联测 |
| 车辆调试 | 2010 限时点动、2000 停止、6004 软急停。隔离控制器另测 3055、3056、3058、3003、6040、6041。模拟旋转不证明单舵轮原地转向能力 |
| 调度 | /tasks 保留 CAS 表单，/tasks/fleet 为车队下单及调级。POST /api/field/execute-record 核草稿版本，/api/field/fleet/tasks 批次与任务操作。3066、1110、19301 分段核对。暂停继续 3001/3002。3067 限自有空载队列 |
| 模拟业务 | ForkLoad、ForkUnload 及 1028，CP 接触、6005、1007 和增量。6005 仅表示继电器，真实桩端反馈和载货证明待现场核实 |

以下为 12 月 16 日的历史限制，新增验证范围以上方表格为准。任务链首版限连续直连的普通站点，按段停稳。设备维护、安全检查保留草稿。循环、任意工艺、手填工艺高度、运行中替换、实时扫描画面、车辆档案在线增删改和带货交接仍缺完整 RoboKit 执行验证。

## RoboKit TCP 双车共享通道联测

在完整工程根目录开三个终端，依次运行以下三个独立进程。控制台使用工程现有的 NetworkX 匹配算法，Windows 本轮使用 NetworkX 3.4.2。无需启动 ROS 2。双车与单车的库、车号和地图互不通用。

```sh
python -B console/sim/robokit_peer.py --slot A --base 30204 --speed 4
python -B console/sim/robokit_peer.py --slot B --base 30304 --speed 4
python -B console/app.py --mode field --robokit-lab 30204 --robokit-pair 30304 --robokit-control --db runtime/robokit-pair/demo.sqlite3 --port 18645 --open-browser
```

打开 [双车调度](http://127.0.0.1:18645/tasks/fleet)，核对 A、B 两车位置和控制权，点击“提交双车通行示例”。A 先从 A 经 M、N 到 C，B 在 B 等待。A 停稳且清场后，B 从 B 经 M、N 到 D。再次点击可返程。暂停期间继续占用通道。去掉控制台的 `--robokit-control` 只读观察。任务可指定车号或自动分配，排队时可加急、恢复普通优先级或撤回。

- 实验图只允许 A、B、C、D 停车。M 和 N 属同一个容量为 1 的资源，全程预留到放行终点。两车同时互换起点会显示互等，没有安全路线时保留队列。可另下达一笔去空闲 C 或 D 的任务，观察让路后原单继续。
- 只停控制台可验证重启后按原编号恢复。保留两台模拟车进程与原数据库。若车在路中取消、定位失效或车端历史丢失，不允许新车进入。模拟车重启会丢失内存历史。另做一次独立实验请停三个进程后换用全新的实验库，保留原库供复查。
- 在 `console` 目录运行 `python -B -m unittest -v test_robokit_pair`。在完整工程根目录运行 `python -B tools/robokit_browser_smoke.py --pair` 复验浏览器和服务重启，需 Playwright 与 Edge。该范围只覆盖双车空载合成场景。

## RoboKit TCP 单车隔离联测

在完整工程根目录开两个终端，用 Python 3.10+ 分别启动下列进程。Windows 使用 `python`，Linux 使用 `python3`。服务只面向本机，不需要 ROS 2。默认协议版本 2。

```sh
python console/sim/robokit_peer.py --base 29204
```

```sh
python console/app.py --mode field --robokit-lab 29204 --robokit-control --port 18646 --db runtime/robokit-lab/demo.sqlite3 --open-browser
```

去掉 `--robokit-control` 即为只读。开启后只允许控制本机模拟车，使用专用数据库，不能混入现场配置、ROS 网关或候选车队。只在该模式下，任务管理和车辆管理分别显示单车任务和模拟车状态。模拟车监听 127.0.0.1，状态端口为 BASE，导航、配置和推送端口分别为 BASE+2、BASE+3、BASE+97。两端可同时改用协议 v1，分别加 `--version 1` 与 `--robokit-version 1`，另用新库。

1. 打开 [单车任务](http://127.0.0.1:18646/tasks/navigation)。等到可以下发，输入名称，选择 AP13，查看 LM7 → LM8 → AP13、两段 ID 和状态。试暂停、继续。查看 [车辆状态](http://127.0.0.1:18646/vehicles) 与 [地图](http://127.0.0.1:18646/)。
2. 终点和停稳确认后，向 LM7 下返程单并取消。路中取消后无法自动从路中起步。无未决单时先停控制台再停模拟车，重新启动两端可回到 LM7。退出用 Ctrl+C。
3. 验证断线时，在模拟车命令加 `--drop-reply`。模拟车接收首单后断开导航连接，服务器按原段号核对。暂停后可只重启控制台，用原库核对恢复。模拟车历史在内存中，重启模拟车会丢失历史。未知结果保留占用，不能通过重发或改库清理未决单。另开独立演示可同时换端口和数据库。

本机实验只支持内置合成地图、独占单车和空载到站。不接现场设备，不验证物理停车。协议支持范围见 [TCP 客户端](field/robokit_tcp.py) 与 [隔离执行层](field/robokit_lab.py)。

在 `console` 下运行 `python -B -m unittest -v test_robokit`。完整工程根目录下运行 `python -B tools/robokit_browser_smoke.py --version 2` 或改为版本 1。后者需要 Python Playwright 和 Edge，会自启两进程、丢弃首单应答、在暂停中重启控制台、核验到站和返程取消，测试结束后自行退出。

## 当前车辆与任务管理

实车和仿真使用同一套车辆与任务页面。实车按同一现场 IP、端口配置
`--vehicle-address-binding IP VEHICLE_PORT VEHICLE_ID` 和
`--ros-status-target VEHICLE_ID LOCAL_PORT`。实车手动调试单独启动并使用
`--debug-target VEHICLE_ID LOCAL_PORT`。车端网关更新后按
`/control/field` 拒绝其他工作模式的请求。仿真手动调试用
`--mode sim --sim-debug-target VEHICLE_ID LOCAL_PORT` 和 `--profile gazebo`
网关，通过 `/control/gazebo` 控制。实车应用的新图归属由
`--field-warehouse` 提供。具体页面和启动步骤以[手动操作指南](../手动操作指南.md)为准。

完整操作和当轮验收以工作区根目录的《手动操作指南.md》为准。

| 部署 | 启动参数 | 默认入口 | 运行库 |
| --- | --- | --- | --- |
| 实车 | `python app.py --mode field --open-browser` | `127.0.0.1:8081` | `runtime/field/console.sqlite3` |
| Gazebo 仿真 | `python app.py --mode sim --open-browser` | `127.0.0.1:8082/fleet` | `runtime/sim/console.sqlite3` |
| 轻量仿真 | `python app.py --mode sim --lightweight --open-browser` | `127.0.0.1:8082/fleet` | `runtime/lightweight/console.sqlite3` |

`启动控制台.cmd` 默认启动实车版，`启动仿真控制台.cmd` 启动仿真版。两者共用页面组件与地图代码。实车目录首次启动为空库，在「地图管理」导入现场地图，在「车辆管理」登记车端编号和 19301 状态端口。网页的任务服务状态为未接通。旧版混合数据库 `runtime/dispatch.sqlite3` 可供运维查询，两套服务都拒绝直接复用它。

Gazebo 仿真版在「车队运行」连接 Ubuntu 的 ROS 调度服务。该服务使用 `warehouse_dispatch_ws_20261104` 中的现有 Gazebo/Nav2 场景与调度 SQLite 会话库。此模式连接 Gazebo 车队接口及本机历史样本。历史样本登记号为 `SIM-DEMO-FORKLIFT`，历史模拟发送器只监听本机临时端口。

轻量仿真使用仿真控制台内置的执行端，同一场景内支持车辆停稳且队列清空后的路网编辑与直接应用。传 `--shared-vehicles 100` 进入百台共享路网联测，任务页可填入两批各 100 项任务。

| 目录或文件 | 职责 |
| --- | --- |
| `app.py` | 共用 HTTP 启动入口，按模式加载服务和数据库 |
| `field/pages.py`、`field/web/` | 实车导航菜单、页面、车辆管理与任务状态 |
| `field/vehicles.py` | 实车车辆登记和 TCP 状态连接规则 |
| `sim/pages.py`、`sim/web/` | Gazebo 车队、仿真任务和充电页面 |
| `sim/fleet.py` | 核对仿真会话、连接配置和执行端状态后转发指令 |
| `sim/lightweight.py` | 轻量模式运行地图和仿真任务接口 |
| `sim/vehicles.py`、`sim/sample_vehicle.py` | 历史车况模拟和本机样本发送器 |
| `common/` | 页面框架、地图编辑器与地图库、SQLite 车辆登记和车况解析 |

要改实车专用页面，优先在 `field/web/` 下修改。已共用的页面、外壳和静态样式可在对应模式的 `web/` 放同名文件覆盖。新增实车导航和脚本入口在 `field/pages.py` 登记。改动公共模板或 API 时，启动两个模式复核。

## 实车调试

车辆管理可直接登记 ROS 2 车况。车端在现有 ROS 2 环境启动 `vehicle_gateway.py` 后，调度端使用 `--ros-status-target FIELD-01 18767` 绑定转发端口。在车端加 `--read-only` 时，网关只有订阅者。网页选 ROS 2 登记并点连接，显示里程计、诊断和相对叉高。旧 TCP 车况仍可通过同一台账登记。手动调试以 `--debug-target` 明确启用，且车辆和同一网关绑定时也会接收 ROS 2 车况。

已登记的实车可打开调试页面。启动实际动作需要登记匹配的在线车况和调试许可。登记的 `19301` 端口只用于车况。调试指令经本机控制台、SSH 转发和车端 ROS 2 网关，发送到诺达佳底盘的 `/cmd_vel`（`TwistStamped`）和 `/nuodajia/fork_command`（`Int8`）。

1. 将 `field/vehicle_gateway.py` 放到车端。在与 `nuodajia_ros_bridge` 同用户、同 ROS 2 Kilted 环境、同 `ROS_DOMAIN_ID` 的终端运行。`FIELD-01` 替换为控制台的精确登记编号，ROS 发现范围可继续使用 `LOCALHOST`。

   ```bash
   python3 vehicle_gateway.py --vehicle-id FIELD-01
   ```

2. 在控制台电脑打开 SSH 转发。示例使用车端账号 `amr` 和主机名 `amr-car`，按实车地址替换。车端和电脑上的转发端口均只监听本机。

   ```powershell
   ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18767:127.0.0.1:8767 amr@amr-car
   ```

3. 保持转发连接，在 `console` 目录启动实车控制台。调试多台车时，为每台车建立独立转发并重复指定 `--debug-target 车辆编号 本机端口`。

   ```powershell
   python app.py --mode field --debug-target FIELD-01 18767 --open-browser
   ```

独立手动模式不能与 `--field-site-config` 或 `--field-ros` 在同一进程启用。台架验证时为同一台车只运行一套能下发运动的服务。正式自动任务运行中人工接管，需要车端确认自动指令退出、车辆停稳和控制权交接。紧急情况使用独立现场急停。

按住「前进」「后退」「左转」「右转」「货叉提升」「货叉下降」执行，支持鼠标、触屏以及聚焦按钮后按住空格或回车。松手、失焦、离开调试页签时请求停止。车端每 50 ms 更新指令，超过 400 ms 未收到续约即发零值，底盘节点自身的命令超时继续生效。每辆车同时只接受一项调试操作。另有「停止手动调试」按钮，用于结束该网关当前的输出。

- 直行默认速度 `0.10 m/s`，速度上限 `0.30 m/s`。转向为前进转弯，角速度上限 `0.50 rad/s`。现场确认左转对应的角速度符号后，启动车端网关时加 `--left-angular-sign 1` 或 `--left-angular-sign -1`。
- 货叉需要 `nuodajia_ros_bridge` 启动时启用 `fork_control_enabled:=true`，只支持持续举升、下降与停止。网关根据底盘诊断、ROS 订阅和指令发布者判断是否能开始，发现其他行驶或升降发布者时禁用调试输出。
- 可先按 `nuodajia_control/README.md` 使用 `hardware_enabled:=false` 核对转发及车端身份。此时页面应显示底盘未就绪。实际使能和首次转向、货叉试验按底盘说明在现场执行，使用独立急停。页面上的停止按钮只停止调试网关的运动请求。
- 扫图、重定位、自动充电、闭环导航运动和原车控制权接口仍待接入。仿真调试页继续提供预览。
