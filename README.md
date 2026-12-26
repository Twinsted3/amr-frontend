# AMR 叉车调度系统

**现场使用请从[部署、接车与功能验证总入口](docs/AMR智能调度系统/README.md)开始。** 六册手册覆盖安装、单车调试、测绘与分色图版、任务、接口、调度算法、故障处置和维护。

完整源码可用独立 TCP 虚拟车验证服务器和 CAS 操作。实车及现场工况仍需独立验收。四个入口是地图总览、任务管理、车辆管理、地图管理。服务器使用同一套选车、路权、工位、任务状态及恢复逻辑。控制器独立保存地图、任务、位置、货叉和电量。设备选配和写入权限单独核准。

在原 CAS 任务管理中，已接单的车辆可以继续等待前单清场或补能。点“查看”核实车端受理号、依赖单和运动许可。自动派单排除全程电量和预留量不足的车。没有合格车辆时原单继续待分配，车辆可以单独补能。点“查看”分辨业务状态、候选排除原因、同区纳入调度的车数及补能任务。此时不要重复下单，补能回证只对应充电任务。指定低电车或忙车要提前接单，须由控制器实现并核准 `business-order.v1`。服务按原号核实独立回证，等前序、补能、货物和路权条件满足后才允许执行。参见[接单与放行依据](docs/系统接口与RoboKit对接说明.md#业务受理与运动放行分开核实)及[同图复验](docs/TCP虚拟实车与测试指南.md#同图百车的复跑方法)。

## 先确认当前接入方式

此版本保留 CAS 的地图总览、任务管理、车辆管理和地图管理。车间使用蓝、黄、绿三色路网。服务器可以按核准配置接入车队，验证使用本机独立 TCP 虚拟车。实车控制器、测绘底图、有效载荷、制动和充电互锁仍须逐项实测。

| 用途 | 准备与入口 | 权限 |
| --- | --- | --- |
| 首次核对 | 从安装表生成只读清单，在车辆管理点“首次接入核对” | 只查询身份和车况 |
| 单车调试与建图 | 隔离区内仅登记一辆车，在调试页完成点动、空载定高、二维扫图和保存 | 禁止车队派单 |
| 分色车队 | 将扫描点云与路网配准，用单独的核准单锁定车辆、分色权限、工位、库存和图版 | 申请控制权、应用及回读地图、逐车定位，之后可在地图总览或任务管理派单 |
| 本地演练 | 在下方 `coil` 命令增加 `--site-profile`，首次演练也可加 `--manual-setup` | 与分色车队共用业务校验，地址限本机回环，演练核准单不能用于现场 |

参照[安装和图版操作](手动操作指南.md#首次接入和分色车队)及[车端配合清单](docs/系统接口与RoboKit对接说明.md#车端配合清单)。初次接入不授予写入或运动权限。原有未核准的现场清单沿用原限制。普通导航追加不会用作等待订单。

## 在车间图上启动 100 台独立回环车

先选用安装时保留的本地 CAD 提取文件和一个**不存在**的运行目录。车间输入只保留在受信工作区，仓库中没有甲方图纸。完整服务器、原 CAS 和三个分色控制器进程均在本机运行，每车独立监听、存储状态并出具回证。请勿将已有联调库当作新目录。

~~~bash
python3 -B tools/robokit_local.py runtime/coil-check-01 --scenario coil --source runtime/coil-1223/source.json --http 19060 --base 24004 --charge-rate 0.02
~~~

Windows 项目根的子仓库可用 `python -B`，保留默认本地提取时省去 `--source` 及路径。等“CAS 已就绪”，打开[任务管理](http://127.0.0.1:19060/tasks)。检查 100 台在线，蓝 40、黄 30、绿 30。在“批量导入”选择新目录的 `demo-orders.csv`，确认 3 行均可提交，再点“提交有效行”。可从[总览](http://127.0.0.1:19060/)观察蓝黄先后通过共用入口，绿车可在另一侧并行运行。每单应有取货、卸货和驶离凭证。不要重复创建同一批。

在“任务管理”分开查看业务单、系统任务和全部记录。点“查看”后进入“查看授权与执行记录”，核对选车估时、接续关系、每批受理与回读、荷载和清场。待料车可能只获准出库到独立停点，实际取货须等前单实物核清。按原业务号追溯，避免把自动补能和腾位重复计入业务完成量。

另开终端执行 `python3 -B tools/robokit_local.py runtime/coil-check-01 --stop`。核查原目录后用 `--resume --reacquire` 代替 `--stop`，仅申请原有虚拟车控制权。暂停任务需检查原号、实物和路权后在页面继续。

详见[操作指南](手动操作指南.md)及[复跑和复核步骤](docs/TCP虚拟实车与测试指南.md)。正式环境与基准未共同核定，仓库中的本地仿真结果不授权任何现场动作。下方单车和四车样例使用其他地图、目录与端口。

## 先跑一笔搬运

使用 Python 3.10 或更新版本，建议 Ubuntu 24.04 自带的 Python 3.12，也可在 Windows PowerShell 将 `python3` 改为 `python`。在仓库根目录打开终端。配置式回环服务只用 Python 标准库和本仓库模块，不需要启动 ROS 2。保留完整目录，包括 `dispatch_core` 与 `warehouse_dispatch_ws_20261104/src/warehouse_sim`。手动操作使用 Edge，自动浏览器用例另需 Playwright 和已安装的 Edge。

~~~bash
python3 -B tools/robokit_local.py runtime/plant-01 --scenario plant
~~~

首次启动使用尚不存在的运行目录。等到终端显示“CAS 已就绪”。浏览器与服务器同机时直接打开[车辆管理](http://127.0.0.1:18461/vehicles)。若服务器在 Ubuntu、浏览器在 Windows，在 Windows 另开 PowerShell，将下行的用户名和主机改为自己的 Ubuntu 登录信息，保持窗口打开。

~~~powershell
ssh -N -T -o ExitOnForwardFailure=yes -L 127.0.0.1:18461:127.0.0.1:18461 用户名@Ubuntu主机
~~~

1. 在[健康检查](http://127.0.0.1:18461/api/health)核对服务 PID、`mode=field`、`ready=true`、`online=1` 和 `dispatch_ready=true`。在[车队状态](http://127.0.0.1:18461/api/field/state)核对 `simulated=true`、`active_map_name=plant`。V1 应已持有控制权，定位在 A1。V2 是备用档案。
2. 在[任务管理](http://127.0.0.1:18461/tasks)进入[到站与车队调度](http://127.0.0.1:18461/tasks/fleet)。新建任务，填单号 `first-01`，类型选“物料搬运”，指派 V1，取货 P，目标 D，驶离 B1，保留“直接搬运”，点击“下发任务”。
3. 查看 V1 进站、取货、带货行驶、卸货、空载驶离。“已完成”后打开“追溯”，核对同一车、图版和授权，以及 P 取货、D 卸货、B1 驶离三项凭证。回到[地图总览](http://127.0.0.1:18461/)查看位置。用不同单号可以继续试“充电并驶离”，目标 CP，驶离 B1。
4. 在启动终端按 Ctrl+C，或在同一工程另一个终端按下列命令停机、检查原库、重启。停止命令只通知这个运行目录。重启不会自动取权，依次进入车辆管理、V1 调试、车辆控制，点击“申请控制权”，核对原图版、车况、队列和未结单。结束后再关隧道。

~~~bash
python3 -B tools/robokit_local.py runtime/plant-01 --stop
python3 -B tools/robokit_database.py runtime/plant-01/runtime.db
python3 -B tools/robokit_local.py runtime/plant-01 --resume
~~~

只执行一种停机方式。运行目录内的 `demo.json`、`runtime.db`、`appliances/` 和每次启动的 `run-0001/` 等记录须配套保留。控制器日志与运动证据仅用于本地核查。重新开始另选目录，原目录用 `--resume`，不能用空库接旧车。

**多车接续。** 服务端断开时，仍在运行的虚拟控制器会自行推进已受理动作，保留暂停和急停。先确认各车停稳，再逐车申请控制权。若有车辆占住出口，先查在途授权、实际位置和原控制方。服务器可先停供，等出口清场后才允许驶离。遇到“原段尚未发出”，按[原库恢复与未发段核对](手动操作指南.md#原库恢复与未发段核对)复验。查看[断开全部连接后的复验](docs/TCP虚拟实车与测试指南.md#断开全部连接后的复验)可区分服务断开与虚拟控制器重启。

配置好车队后，任务管理页的“到站与车队调度”链接随页面一起返回。若显示“条数待核实”，请先刷新再判断有无任务。如果“新建任务”和“刷新”持续不可用且页面提示按 F5，重新加载该页。若刚提交过任务，先按原单号查询执行记录。见[任务页加载与恢复](手动操作指南.md#任务页加载与恢复)。

**发车前查电量和货叉。** 车队页面的推送电量充足时，主动回读仍可能低于本段所需电量。核对任务详情、原车和授权，不要反复下发。叉高、载态或停供反馈不一致时先排查原因。见[发车与恢复前的交叉核对](docs/系统接口与RoboKit对接说明.md#发车与恢复前的交叉核对)。

**定位结果要和作业状态一起看。** “定位待核对”时先看站点、朝向和置信度。发车前的主动回查与推送不一致会拦截导航，到站后发现异常会保留授权。先查原单，避免重复派发。见[位置读回与放行条件](docs/系统接口与RoboKit对接说明.md#位置读回与放行条件)。

**报警和清错。** 报警记录缺少可用编号、时间戳或与新版字段矛盾时，车辆可以在线，但不能据此发车。清错后先看主动读回和新推送是否一致，再决定是否恢复。见[报警复核](docs/系统接口与RoboKit对接说明.md#报警和清错回查)。

## 进一步复验

同一组端口顺序使用。默认 HTTP 18461，控制器基端口 24004，每车间隔 100。可在首次启动时指定 `--http`、`--base` 和 `--speed`，同步调整浏览器及转发端口。后两项分别是首车回环端口和模拟速度参数（m/s），较高取值用于加速测试。

| 场景 | 在工程根运行 | 核实内容 |
|---|---|---|
| 从无图开始 | `python3 -B tools/robokit_local.py runtime/blank-01 --scenario blank` | V1 取权、扫图、原编辑器建立 LM1 与 LM2、双向连线、保存图版、应用、定位、往返 |
| 四车与故障 | `python3 -B tools/robokit_local.py runtime/fleet-01 --scenario fleet --exercise-faults` | V3 在途失权，V4 不能提前进入共享通道。再核对 RFID 交接、多工位、充电和清场 |
| 四车单库全流程 | 按[原 CAS 手动操作 13 单](手动操作指南.md#用原-cas-连续完成四车-13-单)从空库开始。自动回归另见[四车单库联验](docs/TCP虚拟实车与测试指南.md#四车单库联验) | 同一库中扫图、定位、下单、交接、回送托盘、补能、人工回执和原单恢复 |
| 库存与标签反例 | `python3 -B tools/robokit_inventory_trial.py runtime/stock-01` | 核对第二轮缺货、卸货位占用和错标签。重启后未决单仍保留占用，竞争单不能提前发车。Windows 可加 `--edge` 查看原 CAS |
| 动态障碍物 | `python3 -B tools/robokit_obstacle_trial.py runtime/obstacles-01` | 独立验证封路、跨车旁路、明确拒绝、双端重启及添加和解除时的丢包。Windows 已安装 Edge 和 Playwright 时可加 `--edge` 核对原 CAS |
| 只读协议 | `python3 -B console/app.py --mode field --robokit-config console/field/robokit-loopback.example.json --port 18672 --db runtime/read-only.db` | 先另开终端执行 `python3 -B console/sim/robokit_controller.py --base 24004 --speed 1`。省略写入开关。浏览器端口改 18672，检查在线、只读及未持锁，两个终端依次 Ctrl+C |

- 端口占用或 PID 不符时停止本次操作，核实 `run-*/ready.json`、`process.log` 和原终端。另选一组空闲端口与新目录。启动失败后保留目录，不覆盖原始数据。
- 按钮不可用时先核对连接、控制权、是否纳入、载图和定位，再看功能授权及未结任务。“待核对”或路中停车时保留原占用，先查“追溯”，不要重复建单。设备成功应答不能代替执行结果。
- 配置式服务由 `console/app.py --mode field` 启动。脚本固定生成本地回环配置、独立服务器进程和控制器进程。控制指令还需配置允许、启动允许、车辆能力和当前状态全部满足。勿将示例改成真实设备地址。
- 设备维护请求中的车号、确认、图版和参数应当唯一。收到“已应答”或反馈不符时，保留操作编号并核对设备，不能将其当作完成或更换编号再发。交接库位回报异常时，先保留原单和原货物，按[手动操作指南](手动操作指南.md)核对。

**复查多车选桩。** 在新目录运行 `python3 -B tools/robokit_energy_matrix.py runtime/rows-01 --count 4 --shapes row4 skew4 --base 31604 --http 18914 --speed 8 --rate 0.45 --seconds 20`。按每种设置单独核对充电和移动各 4 笔。查看[选桩对照](docs/TCP虚拟实车与测试指南.md#多辆低电车共用一排桩)了解通行限制、单车代价和百车复测。快速试验用于复核功能。

CAS 调试页保留车辆控制、自动充电和车辆位置调整。所有配置均不提供设备专项核验或 3D 原始扫描文件读取入口。扫图预览、建图结果、地图库和识别搬运继续按设备能力开放。设备回读及原始取件可用[独立核验工具](手动操作指南.md#选配设备核对)复查。语音由车端处理。

## 模块和资料

| 入口 | 内容 |
|---|---|
| [手动操作指南](手动操作指南.md) | 四个 CAS 页面、车辆调试、复验顺序、重启和排查 |
| [调度算法说明](调度算法说明.md) | 实际启用的评分、路径、占用、死锁和补能 |
| [系统接口与 RoboKit 对接说明](docs/系统接口与RoboKit对接说明.md) | API、协议端口、能力、状态和失败语义 |
| [TCP 虚拟实车与测试指南](docs/TCP虚拟实车与测试指南.md) | 联合复验、设备权限与拒绝、百车混合路网、长稳采样、压缩记录与离线审计 |
| [控制台说明](console/README.md) | common 公共存储与页面、field 配置车队、sim 控制器和仿真 |
| [共享策略](dispatch_core/) · [ROS 工作区](warehouse_dispatch_ws_20261104/README.md) | 无 ROS 的共享规则、路网与交通策略、轻量及 Gazebo 专项 |
| [复跑工具](tools/) · [工程约定](AGENTS.md) | 试验程序和开发边界。原 CAS 参考保留在 `cas_recovery/` |

## 旧模式与回归

每个模式单独建库。未配置车队的 field 可以离线维护档案。轻量与 Gazebo 的完整开发环境使用 Ubuntu、ROS 2 Kilted 及工作区依赖，见 [ROS 工作区](warehouse_dispatch_ws_20261104/README.md)。Gazebo 服务须先自行启动并确认只连接目标实验。按需选一个控制台命令，退出用 Ctrl+C。

~~~bash
python3 -B console/app.py --mode field --port 8081 --db runtime/offline-test.db
source warehouse_dispatch_ws_20261104/scripts/env.sh
python3 -B console/app.py --mode sim --lightweight --port 8082 --db runtime/light-test.db
python3 -B console/app.py --mode sim --port 8083 --db runtime/gazebo-test.db --gazebo-url http://127.0.0.1:8866
~~~

运行完整回归时使用本地隔离 ROS 域。未启用隔离域的环境会跳过相关专项。轻量和 Gazebo 只作为补充，RoboKit 功能通过独立 TCP 验证。

~~~bash
source warehouse_dispatch_ws_20261104/scripts/env.sh
export ROS_DOMAIN_ID=68 ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST
unset ROS_STATIC_PEERS
python3 -B -m unittest discover -s console -p 'test_*.py' -v
(cd warehouse_dispatch_ws_20261104 && python3 -B -m unittest discover -s tests -v)
~~~
