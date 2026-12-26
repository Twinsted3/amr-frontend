# TCP 虚拟实车与测试指南

此处用真实本机套接字和合成车辆验证完整服务。操作人员先按[README](../README.md)做首单。需要查找按钮、停机与处置步骤时用[手动操作指南](../手动操作指南.md)。需要读帧时对照[接口说明](系统接口与RoboKit对接说明.md)。下面命令在完整工程根目录运行。每轮使用独立目录，所有地址均为回环，勿接入现场。

## 复验核准流程

以下命令均在完整工程根执行，`python3` 在 Windows 可换为 `python`。浏览器工具使用 Playwright 和 Edge，必须在能访问该回环服务的同机环境执行。每轮指定未使用过的新目录。用原版独立虚拟控制器，经真实套接字和现场服务入口运行。主进程在前台，第二终端执行浏览器和停止命令。Windows 使用前先确认浏览器和端口可用。

~~~bash
python3 -B tools/robokit_local.py runtime/survey-run --scenario blank --site-profile --http 19067 --base 35004
python3 -B tools/robokit_site_browser.py runtime/survey-ui --http 19067
python3 -B tools/robokit_local.py runtime/survey-run --stop
~~~

第二轮使用刚才保存的 800 个模拟点，应用到本地分色路网。每台控制器经现场业务校验，仍有明确回环标记。车队程序不模拟现场硬件安全装置。

~~~bash
python3 -B tools/robokit_local.py runtime/check-site --scenario coil --site-profile --manual-setup --source runtime/coil-1223/source.json --survey runtime/survey-ui/survey.smap --http 19067 --base 35004
python3 -B tools/robokit_coil_map_browser.py runtime/check-site commission --repeats 3
python3 -B tools/robokit_site_browser.py runtime/check-site/run-0001/edge --http 19067 --orders
python3 -B tools/robokit_local.py runtime/check-site --stop
python3 -B tools/robokit_coil_review.py runtime/check-site runtime/check-site/review
~~~

核对首次申请与释放、最后一车未取权时禁止写图、导入、编辑、核准后切换、回切、100 次定位与三色搬运。浏览器会模拟越区、旧图和切换预览图的提交，应被拒绝。若要复核重启后首单，在 `--orders` 前先停止原目录，在第一终端运行 `python3 -B tools/robokit_local.py runtime/check-site --resume --reacquire`，将浏览器输出改为 `run-0002/edge`。

在无任务的全新演练车队上可另起终端执行 `python3 -B tools/robokit_site_browser.py runtime/map-loss --http 19067 --lost-submit`。本项只在回环演练验证浏览器收到应答前断开、按原单查回、旧选点清除及三种非整数图版被拒。会给已核权的虚拟车 V10 下发一笔到站，勿在其他用例中途运行。

另起全新目录运行 `python3 -B tools/robokit_site_browser.py runtime/location-check --http 19067 --lost-location runtime/coil-1223/source.json`。模拟单车执行定位但丢失 2002 应答后重启，检查 409 拦截、复核和 2004 取消。

批量测试用上述 `coil` 启动命令去掉 `--manual-setup`，按下文选用不同初始电量及工况。对照时仅在回环演练使用 `--charging-strategy fixed` 或 `--charging-strategy adaptive`。无权从已核准现场设备的浏览器改变该对照策略。正式测量须单独开启同窗监测，确认时钟误差和每笔车端回证。

## 同图百车的复跑方法

**怎样判接单。** `forecast` 与 `flow` 分别复测指定低电和短间隔原托盘返程。原时间零点保留。核实 [透传承载的车端等待位](系统接口与RoboKit对接说明.md#业务受理与运动放行分开核实)时，对比 `订单.csv` 中的车端确认、首批导航确认和首次行动。另检查 `ledger.json` 的 `onboard_proof`、`batches` 及 `review.json` 的异常列表。原始写入、11900、独立动作和最终文件缺证均应追查，不能把 16900 单独判作接单。启用这种业务应用只适用于该回环场景。

按[手动操作](../手动操作指南.md)配置回环机器。以下 PowerShell 在完整工程根目录运行。示例假定 `python` 已有 Playwright 和 psutil，并且安装了 Edge。浏览器脚本只访问本机实时 PID 匹配的 `simulated=true` 场景。每场用一个新目录，先准备车辆，再起采样，最后操作页面。不要在用户的业务库上执行。

~~~powershell
python -B tools/robokit_local.py runtime/coil-01 --scenario coil --source runtime/coil-1223/source.json --http 19060 --base 24004 --charge-rate 0.02
~~~

在第二个终端开启采样，第三个终端执行浏览器脚本。首次示例实际选取该目录的 `demo-orders.csv`。

~~~powershell
python -B tools/robokit_coil_monitor.py runtime/coil-01
~~~

~~~powershell
python -B tools/robokit_coil_browser.py runtime/coil-01 sample
python -B tools/robokit_local.py runtime/coil-01 --stop
python -B tools/robokit_coil_review.py runtime/coil-01 runtime/coil-01/review-01
~~~

回环浏览器脚本默认目录为本次 `run-000N/edge`，如需在同库继续，使用新 `--name` 并先复核原号。脚本超时仅表示观察器未能按期确认，必须检查未结与车端状态。停止只在业务结束或有意保存保护现场时执行。停机后用新输出目录复算，禁止用覆盖结果的方式替换一次失败。

| 浏览器场景 | 首次部署的额外参数与核对重点 |
|---|---|
| `sample`、`cas` | 三色示例原文件，或 BP09→BP10 的主表单与有效、无效行混合导入。两个模式使用不同空白目录。 |
| `working-queue` | 仅标速，在 V1 已卸货清场但未停妥时再下独立的 BP01→BP02 自动搬运。核实车端追加和暂停期间后单无误动作，以原号继续。 |
| `junction-rush`、`junction-equal`、`junction-aged` | 分别使用三套空白库。将 BRED、YBR、G0 临时设为容量 1。V1 先到，V41 后到。只改变后到优先级或提级阈值。绿车清场后，核对实际第二段放行顺序。 |
| `timed-energy` | 固定 6 个低电初值，6 次各 3 笔，网页按 0、35、90、125、180、215 秒的计划提交。实测到达偏差、首次增电和 300 秒可用时间独立计量。 |
| `staged` | 先给三辆车明确停靠要求。车端首批真实接单后再下三张同标签回程单。空载取货接近只能在独立车库等候点停稳。分别核首段确认、前车卸货驶离、站点复读和后车进场。 |
| `parallel`、`hold-pair` → `resume-pair` | 分别验证蓝黄共用驶离线路、双工位同时作业。后两步在同一目录执行，按黄车暂停、蓝车卸完等出口、停止、`--resume --reacquire`、复核原号并继续的顺序。 |
| `mixed` | 蓝 V1/V11 和绿 V71/V81/V91 先停指定站，再同时下两车与三车交叉停位的搬运订单。V1 实际载货后追加黄色高优先单，核实六次取卸、实际出口与两环所有成员复工。 |
| `burst` | 一次 CSV 提交 100 笔，蓝 40、黄 30、绿 30，每个暂停位 5 辆依次占用。观察首批实收、等候点、闲车回库和全部原单排空，主动腾位另列。 |
| `traffic`、`store-sharing` | 依次在两套新库复核封唯一出口后拒单、开通后设置容量 1 虚拟区段，以及 GIN/GOUT 同口待命、自动腾位和后续搬运。 |
| `pickup-cas`、`pickup-recovery` | 前者通过原任务管理 CSV 及详情的“途中插充”，后者用车队页。分别使用空白库。 `--disturb V1=empty-failure --soc V71=0.66 --charge-rate 0.02`。V1 取货前实故障、同色车接手，V71 在途先插充后继续取货，V41 并行业务。 |
| `peak-power` | 高于 20 桩的需求压力测试，与 300 秒同条件效率对照分开。将下方 24 车低电参数与标准部署参数放在同一条命令中，`--charge-rate` 只传一次。 |
| `production` | 12 对工位全覆盖，去程在约 0、38、80、120 秒分别提交 3、1、2、6 单，第 210 秒提交 12 笔反向搬运。按实际网页事件计时，等积压清空。可另用 `--speed 6` 诊断，缩短到单间隔并取消标速惯性，不能并入标速结果。 |
| `waves`、`flow` | 20 批指定车辆出库、返程各一次，用于逐车检查。另一场景为 3 单去程、3 单依赖实物返回，检查同货争用和安全直达。还要核对按共享出口切换车辆时的空驶停点、原托盘标签和清场后第二次授权。两种接续的原单都从前端提交计时。对已完成交货后再次获车库内许可的订单，要逐一核实 `garage_pass` 旧许可与两次停稳、原单标签及主路实际放行。 |
| `full` | 20 位全满，2/3/3 互等、满位自动回库、空闲车腾位。场景开跑前定义为可解。等待人工、重启或取消不视为自动成功。 |
| `passing`、`follow`、`stores` | 各用新目录，查绿线分向会车、封路同向跟进和入出库待停位。 |
| `ops` | `--disturb V10=empty-failure --soc V49=0.65 --soc V80=0.72`，核 V10 退役后由同色车接原单、V49 在途插充、V80 急单和恢复。 |
| `forecast` | `--soc V49=0.215 --soc V79=0.218 --charge-rate 0.02`。在原车队页加批，核实 V49 先确认待执行单，补能、停供、回位后才发业务导航。另核 V79 的空闲预测补能 |
| `triple-queue` | V10 出发后再将 3 条指定后单按低、中、高导入。各单先拿到不同真实受理号，再按高、中、低顺序逐笔授权执行，前后各自的原单时间均保留 |
| `cancel-waiting-parent` | 忙车已收后单，前单受控截停取消。旧依赖撤回并核实原站位后，按真实起点给原业务新许可 |
| `changes` | 前车暂停，3 张指定后单待放行。调整优先级、插队、替换、转派、撤回并继续前单，核对旧受理号、原车撤回时间及后来实际执行的车辆 |
| `auto-power` | 两个空白目录均加 `--charge-rate 0.02`，第二个另加 `--soc V10=0.205`。比较 BW01 自动订单的担当车、补能和两者的结束时间 |
| `charge-waiting` | `--soc V49=0.18 --charge-rate 0.02`。等 V49 已接桩并开始增电，再从任务管理指定该车下单 |
| `busy-low` | `--soc V10=0.215 --charge-rate 0.02`。原车在去 BW01 时再指定去 BW02。核对前单结束前已回证，随后从 BW01 出发补能，离桩后回到 A10，再按车端受理号执行第二单。 |
| `busy-low-hold`、`busy-low-resume` | 使用与 `busy-low` 一致的初值。另可同时加 `--order-fault drop-order-write --order-fault drop-order-read` 核实写入与读取均丢答后只查原号。第一段核实真实增电后停止原库，第二段在同目录以 `--resume --reacquire` 恢复。核实先后两次控制会话的受理号、前单许可和补能许可相同，后单只执行一次。 |
| `plug-outage` | `--soc V49=0.215 --charge-rate 0.02`。隔离全部同色桩，确认原位收单不行驶，恢复一桩后核实补能和放行 |
| `designated-queue`、`hold-queue` → `resume-queue` | 指定 V71 和 V41 执行中各自接一笔独立返程，撤销 V41 的后单。复启试验首次启动加 `--order-fault drop-order-write --order-fault drop-order-read`。后两步分别以 `--name edge` 运行，暂停后停止，原库 `--resume --reacquire` 后继续。核实同一受理号、原车与首段号，确认撤回单无动作 |
| `cycle`、`variety` | 分别验证同标签循环和回补、车队页多工位与交接待命。 |
| `incident`、`restore` | 首启加 `--disturb V1=loaded-lock --disturb V41=wrong-token --disturb V71=empty-lock`。第一步结束时保存带货失权现场，`--stop`，同目录 `--resume --reacquire`，再以 `restore` 核对原授权、队列、实物和受限操作后继续。 |
| `deviations` | `--navigation-error-mm V1=32 --alignment-error-mm V1=-4 --navigation-error-mm V41=53 --navigation-error-mm V71=-15 --alignment-error-mm V71=19`。应有 1 张完整搬运单和 2 张未决保护单。 |
| `unavailable` | `--disturb V10=empty-failure --disturb V80=empty-failure --disturb V41=loaded-failure`。保持在线，先缩小同色可派池，再释放待命车。指定车故障和带货保护单保留原状态。 |

在 Windows 的 PowerShell 中可以这样为高峰组生成参数。这里的电量与补能速度都是仿真初值。

~~~powershell
$ids = 9,10,19,20,29,30,39,40,2,4,49,50,59,60,69,70,42,79,80,89,90,99,100,72
$low = foreach ($n in $ids) { '--soc', "V$n=0.18" }
python -B tools/robokit_local.py runtime/peak-power-01 --scenario coil --source runtime/coil-1223/source.json --http 19060 --base 24004 --charging-strategy adaptive --charge-rate 0.02 @low
~~~

**充电对照。** 两个全新目录分别显式传入 `--charging-strategy fixed` 和 `--charging-strategy adaptive`。都加 `--charge-rate 0.02 --soc V9=0.18 --soc V10=0.18 --soc V49=0.18 --soc V50=0.18 --soc V79=0.18 --soc V80=0.18`。各运行一次浏览器场景 `timed-energy`，记录固定提交节奏和实际到单偏差。早期 `energy` 为上一批结束后才提交下一批的对照，两个场景的测量不要混用。监视器要覆盖首个低电需求后的 300 秒，且业务全部排空后再停。建议从就绪后至少记录 310 秒。若仍未排空，保留未达事实。两次同机顺序运行，逐车核对触发、接桩、增电、停供、离桩与完成。

~~~powershell
python -B tools/robokit_coil_compare.py runtime/fixed runtime/adaptive runtime/energy-comparison.json --seconds 300
~~~

**单向与回证回归。** 在工程根按前文配置好 Python 包搜索路径后执行以下测试。使用临时回环 TCP 控制器。构造 A1→S→T 单向边，验证未取权、反向、错向和重复段被拒。再检查 13066 重复或无对应入队的反例，以及部分 1110 不能提前结束计时。独立运行的 Windows 例子如下。

~~~powershell
$env:PYTHONPATH='tools;console;.'
python -B -m unittest -v test_robokit_workshop.DirectedRouteTests test_robokit_workshop.ContinuationTests test_robokit_coil_policy.WorkshopStrategy
~~~

**两车忙车对照。** 改用 `--scenario pair --pair-distance 6.6 --http 19062 --base 45104`，省略车间源文件。执行 `short-cargo` 和 `long-cargo` 各一场，在 V1 剩余接近 5 秒或 40 秒时再下 C→D 的独立业务。`position-near-cargo` 和 `position-far-cargo` 用两套相同的空白 6.6 米双车图，只用定位接口设 V2 在 SIDE 和 A2，V1 均剩约 12 秒时提交新单。短余时加 `--soc V1=0.25` 检查低电淘汰，`detour-cargo` 关 B-X，`isolated-cargo` 再关 B-ALT，`blocked-cargo` 关 X-C 后复开，观察等待与原号恢复。`recover-blocked` 仅在确实保留 X-C 关闭与未发原单的断点使用。另可复核 `busy`、`both`、`pause`、`cancel`、`restart`。用 `--pair-fault fail-parent` 或 `--pair-fault drop-append` 配 `busy` 验连带取消和丢答。停机后执行 `python -B tools/robokit_coil_audit.py runtime/pair-01 --output runtime/pair-01/independent.json`。保留 `wire.jsonl` 的原始请求、回复与序号。

**读取结果。** `review.json` 有原单、额外业务、即时和排空结果，`ledger.json` 可追溯至授权、入队、回包和动作，`replay.json` 为位姿和库存复算，`episodes.json` 保留去重关系，`dependencies.json` 区分车库空驶确认和前车交货后获准进入生产通道。`alignment.json` 列状态待同步的区间，使用本机事件时钟，独立于性能计时。`vacancy-clearance.json` 把提前释放的单车回库路段与控制器的缓冲段终态逐项交叉核实。冲突 CSV 中两车均到位、核实风险、提交意图、发布控制、车端入队与发送确认、末段完成和整单结束分列。订单、车辆、冲突 CSV 用于筛查。纳秒级长整数请在导入表格时按文本保留，统计使用 JSON 原值。没有可靠时钟或缺回证不补值。无碰撞或复核脚本成功退出只说明其核查项，没有自动给七项门槛判通过。端口、地址、脚本生成的场景和调查接口均限受控回环环境。

## 环境与隔离

- 已用 Ubuntu 24.04、Python 3.12、Windows PowerShell 和 Edge 验证。回环服务、控制器、任务及几何核查工具依赖 Python 标准库和完整仓库中的共享模块。保留 `console`、`tools`、`dispatch_core` 和 `warehouse_dispatch_ws_20261104`，不需要启动 ROS 2 或机器人。运行 Git 来源对照或旧库升级另需 Git 和相应本地历史。自动 Edge 试验需在调用脚本的 Windows Python 环境中安装 Playwright 和 Microsoft Edge。
- 服务由 `console/app.py --mode field` 启动。它向设备各端口建立连接。控制器进程通过 `console/sim/robokit_controller.py` 监听。每车独立维护设备标识、连接、锁、地图、位姿、在车任务和货叉。批量时每个控制器进程可承载多车，货架交接只在同一组支持库位的控制器内验证。不从订单库生成设备反馈。
- 配置 `mode=loopback` 的地址固定为 127.0.0.1。第 i 辆的基端口为 `base + 100 × (i − 1)`，常规端口偏移为协议端口减 19204，推送偏移 97，扫描图片为基端口加 9。大规模试验先检查整个端口区间及 HTTP 端口。不同试验不要争用同组端口。跨端只转发浏览器访问的 HTTP 端口，控制器端口留在 Ubuntu。
- 配置式车队的起点为[单车示例](../console/field/robokit-loopback.example.json)。启动器使用受控生成的隔离清单。底层服务器写操作需命令行授权、清单允许、设备配置和实时状态共同满足。每车 `features` 与 `interfaces` 分别表示业务功能和接口组，声明新协议不自动允许业务控制。控制器参数和服务器能力可有意不一致，用于拒绝试验。
- 首次启动检查 `/api/health` 和 `/api/field/state` 的进程号、在线数、环境、锁归属、地图版本与未结单。进入页面、切换车辆或刷新本身不应取权或运动。原库用原运行目录重启，控制器保留原有检查点，不向旧库补写假终态。现场部署限制保持独立。

### 主动定位与连续停车

在完整工程根目录执行下列命令。测试使用临时库和回环控制器。保持正常推送，只变更主动查询应答，分别检查发车前拒绝、停稳后继续保留原授权、后车等待及重定位不确认。另测跨越正负 π 的等价朝向。

~~~bash
python3 -B -m unittest discover -s console -p test_robokit_site.py -k active_position -k invalid_active_pose -k valid_active_pose -k relocation_does -v
~~~

应完成 5 项。异常到站期间，第二辆车没有 3066 受理。读数恢复后两车逐一完成，保留各自原任务和首段记录。命令中的筛选词若被更改，须重新核对实际执行的方法名和数量。

### 报警记录与清错

从完整工程根目录运行以下测试。使用回环控制器及临时运行库，包含报警的旧格式、新格式、缺失与矛盾字段。保持正常推送，单独改变 1050 回查时不应发出 3066。恢复后用新单确认可用，原拒绝单不得改写。另核对推送异常时通信状态保持在线并显示原因。

```bash
cd console
python3 -B -m unittest -v test_robokit_site.ProtocolTests.test_alarm_permits_require_one_valid_timestamp_key_and_agreeing_new_fields test_robokit_site.ProtocolTests.test_alarm_clear_needs_parseable_matching_codes test_robokit_site.SiteTests.test_malformed_alarm_read_cannot_authorize_navigation_over_a_good_push test_robokit_site.SiteTests.test_alarm_push_keeps_vehicle_online_and_explains_motion_block
```

在 Windows PowerShell 将 `python3` 换为 `python`。常规设备闭环仍由 `tools/robokit_protocol_trial.py` 验证。确认设备操作时，核对票号、操作应答、主动报警读回和新推送，不能仅靠页面提示判断。

### 电量、载荷和叉高的冲突

在完整工程根目录打开终端，运行下列命令。Windows PowerShell 使用 `python`。这些用例在独立临时库中通过 TCP 读取控制器，故障只改变指定主动答复。

~~~bash
cd console
python3 -B -m unittest -v test_robokit_site.SiteTests.test_first_send_needs_the_active_battery_reserve test_robokit_site.SiteTests.test_a_later_empty_fork_read_cannot_erase_a_conflicting_first_read test_robokit_site.SiteTests.test_start_requires_consistent_measured_fork_height test_robokit_site.SiteTests.test_paused_motion_needs_a_fresh_active_battery_read test_robokit_site.SiteTests.test_notfound_does_not_bypass_active_battery_or_fork_checks test_robokit_site.SiteTests.test_active_height_mismatch_keeps_terminal_occupancy test_robokit_site.SiteTests.test_active_battery_blocks_undocking_without_delaying_power_off test_robokit_site.SiteTests.test_active_battery_keeps_cargo_on_the_original_vehicle
~~~

应运行 8 项。推送正常但主动电量不足、首次称重与后续矛盾、叉高无效时不得发送 3066。主动电量仍不足时，暂停后请求继续不得发送 3002。原号重发不能绕过确认。到站无法核实叉高时仍占用原授权。带货、停供离桩要分别检查货物和接桩状态。恢复后核对原段只执行一次。完整的本机验证还要另跑独立进程控制器和原 CAS 操作。

### 设备与交接异常

在工程根目录执行下列命令。设备用例检查错误回读和地址歧义。交接用例包括库位绑定损坏、检测离线、重复库位及过期序号。HTTP 用例仅使用本机临时端口，确认重复字段及短正文到不了控制入口。

~~~bash
python3 -B -m unittest discover -s console -p test_robokit_options.py
python3 -B -m unittest discover -s console -p test_cas_mode_boundaries.py -k robokit_json
python3 -B -m unittest discover -s console -p test_robokit_wire.py -k transient_peer_maps
~~~

同一控制器进程承载多台虚拟车且未指定 `--state-dir` 时，每车独立保存压缩后的地图文档，按需还原，运行中的路径与位姿保持独立。单车和带检查点的控制器继续使用原存储格式。此优化只作用于虚拟车进程，未改服务器地图版本检查与传输内容。

### 断开全部连接后的复验

在完整工程根目录执行以下命令。测试使用回环上的虚拟车和临时库，不需要连入现有服务。用例会先令调度服务断开并确认所有测试连接已退出，再直接检查虚拟车的物理状态或日志，避免读状态的动作本身推进仿真。

~~~bash
python3 -B -m unittest discover -s console -p test_robokit_site.py -k without_any_tcp_client -k disconnected_controller_ -k disconnected_lift_ -k with_no_network -k stationary_offline
~~~

核对已受理路线终态、补能增量、暂停和急停、等待站静止位置以及升叉、点动、平移的最后检查点。已完成的原段重启后不会再受理。虚拟控制器进程本身重启时按原检查点恢复，未结束的队列暂停，不能把停机时间作为行驶时间补算。

[控制器](../console/sim/robokit_controller.py)的监听线程在等候新连接时也检查运动。等待超时为 0.1 s。最近一次更新尚不足 0.075 s 时由原有请求或推送路径继续处理，两条路径使用同一把锁和单调时钟。模拟时间按实际间隔计算。这两个数是本地参数，不承诺固定采样频率。控制器不生成新任务或额外授权。

启用 `--motion-log` 可以核对车辆坐标、载荷和接桩状态。连接全断而且队列已空时，也记录已经到站的车辆。测试进程异常中断时，分别记下旧服务退出、准备启动新服务、看到第一包和新服务就绪的时刻。只把新进程启动前实际采到的记录计入断服轨迹，另查 `--wire-log` 中有无请求。运动终态与控制权仍需通过控制器反馈重新核实。

## 联合场景复跑

以下示例仅用于按脚本原样复跑。每组重新选一个不存在的目录。第一次先在 Ubuntu 终端启动并保持运行。例如工厂场景用以下命令。

~~~bash
python3 -B tools/robokit_local.py runtime/joint-plant --scenario plant --base 30604 --http 18982 --speed 5 --exercise-faults
~~~

在 Windows 建立到本次 Ubuntu 的本地 SSH 转发。把登录名和主机替换为本次虚拟机，保留窗口。确认 `http://127.0.0.1:18982/api/health` 的 pid 等于 Ubuntu 当前 `run-0001/ready.json` 的 **server**，不要使用启动器的 pid。另开 PowerShell，在同一完整版本的源码目录执行第二段。

~~~powershell
ssh -N -T -o ExitOnForwardFailure=yes -L 127.0.0.1:18982:127.0.0.1:18982 用户名@Ubuntu主机
~~~

~~~powershell
$health = Invoke-RestMethod http://127.0.0.1:18982/api/health
$health
python -B tools/robokit_joint_browser.py runtime/ui-plant --stage plant --port 18982 --server-pid $health.pid
~~~

工厂用例有意在第五笔暂停时结束。按以下命令在 Ubuntu 另一终端停止并重启。停机确认后再执行下一行。核实新一代 ready.json 服务进程号已变化。

~~~bash
python3 -B tools/robokit_local.py runtime/joint-plant --stop
python3 -B tools/robokit_local.py runtime/joint-plant --resume
~~~

~~~powershell
$health = Invoke-RestMethod http://127.0.0.1:18982/api/health
$health
python -B tools/robokit_joint_browser.py runtime/ui-resume --stage resume --port 18982 --server-pid $health.pid
~~~

第二次完成后在 Ubuntu 停止，按运行库和控制器原始记录核查。检查全部 5 单成功、两代会话、15 批和 18 段完成，取卸各两次。关转发窗口前先确认本轮服务结束。

~~~bash
python3 -B tools/robokit_local.py runtime/joint-plant --stop
python3 -B tools/robokit_joint_audit.py runtime/joint-plant
~~~

另两组沿用同样的启动、端口转发、进程核对、浏览器、停止与核查顺序，每组均带 `--exercise-faults`。这些速度用于缩短虚拟车测试时间。只对上述标准流程使用 joint_audit，个人手动改变订单、重启次数或场景后用 `tools/robokit_database.py 目录/runtime.db` 查看实际账目。

| 新目录 | scenario 和浏览器 stage | base / http / speed | 期望 |
|---|---|---|---|
| runtime/joint-blank | blank | 30204 / 18981 / 5 | 一次启动。无图起步，建站、载图、定位、往返，2 批 2 段 |
| runtime/joint-fleet | fleet | 31004 / 18983 / 10 | 一次启动。4 车 5 单、15 批 36 段，核对失权、互斥、标签交接、多工位、充电与离桩 |

### 四车单库联验

在同一个运行库里从无图开始，检验 13 笔订单和一次保留现场的重启。整个过程只用合成点云、独立控制器和真实的回环网络请求。第一步的 `--manual-setup` 保留车队及初始托盘，启动器不会代为取权、载图和定位。请保持服务终端打开，后面的停止与重启命令使用另一个终端。

1. Ubuntu 完整工程根执行 `python3 -B tools/robokit_local.py runtime/line-01 --scenario fleet --manual-setup --exercise-faults --base 48404 --http 18936 --speed 10`。核实 `runtime/line-01/run-0001/ready.json` 里的 server 数字和端口。使用另一目录复跑时替换下列相同路径。
2. Windows 访问 Ubuntu 时只转发 HTTP。按上面的方法转发 18936 到同一端口，保持转发窗口。若服务直接在 Windows 同一台机器运行，跳过转发。两个系统的工程版本须一致。
3. Windows 完整工程根执行 `python -B tools/robokit_line_browser.py runtime/line-ui-01 --port 18936 --server-pid 第一次的server数字`。使用已安装 Playwright 的 Python。脚本经原车管页取权并扫图，在扫描点上附加示例工位和有向路网，保留草稿，另经地图库导入及应用 one_line。核对四车定位、原路往返、失权与对向停车、RFID 交接、多工位及充电。循环中实际由 V2 把同一托盘送回。维护和安检使用有记录的模拟人工回执。要与手动操作完全相同，复制本次启动器生成的 `runtime/line-01/demo.smap` 至 Windows，首次浏览器命令加 `--demo-smap "文件的实际路径"`。此时导入原文件 `workshop`，扫描草稿仍保留，第 5 步恢复时不要再次传图。
4. 首段浏览器正常退出时应有 12 单完成，B1 到 A1 的定高任务链暂停。先执行 `python3 -B tools/robokit_local.py runtime/line-01 --stop`，再执行 `python3 -B tools/robokit_local.py runtime/line-01 --resume`。核实 run-0002 的新 server 数字。不要重设初始库存、重用旧进程号或新建运行库。
5. Windows 再执行 `python -B tools/robokit_line_browser.py runtime/line-ui-02 --port 18936 --server-pid 第二次的server数字 --resume`。程序会重新取权、核对原单和原授权、恢复既有队列。完成后 V1 位于 A1，V2、V3、V4 在各自的 B 站。
6. 再按上面的停止命令正常结束。在服务端运行 `python3 -B tools/robokit_joint_audit.py runtime/line-01 --line`。预期共 34 批、83 段、8 次取货和 8 次卸货，标签 1001 留在 Q，1002 留在 X。检查控制器接单、清场次序、手工回执、阶段授权、停点和轨迹交叠。最后关闭本次端口转发。

若程序报错，先保留原目录、浏览器截图和原始日志。查当前状态和最后一次受理，避免在原会话重复执行首段。以上命令为联合回归，单项操作可查[手动指南](../手动操作指南.md)。

## 模块验证和反例

从仓库根为每组创建一个全新的工作区。不要用 Python 的 `-O` 优化参数，测试程序使用断言核对本地结果。Ubuntu Bash 中先执行下列两行，后续命令共用这个新目录，但每个子目录只运行一次。

~~~bash
mkdir -p runtime
testroot=$(mktemp -d "$PWD/runtime/accept-XXXXXX")
~~~

| 验证目标 | 仓库内命令 | 判断方法 |
|---|---|---|
| 报文及缺失能力 | `python3 -B tools/robokit_protocol_trial.py "$testroot/protocol"` | 观察 current、legacy、对应负例，核对帧头、序号、原始请求和实际应答、推送、拒绝和设备状态。用 1509 区分已标定和未标定的设备。1668 分别读原图、识别区域及充电位识别图，按 11668 的二进制内容核对。另查 `shape-profiles/results.json`，两组对象一致且回读已核实，四组对象冲突或未声明时没有 4356 帧或票据 |
| 普通继电器 | 同上，核对 `relay-profiles/results.json`、各组的 `http.jsonl`、`packets.jsonl`、`effects.jsonl` 及库中原票据 | 虚拟控制器默认省略可选的 `electric`。`--relay-feedback reported` 与额外加 `--omit electric` 两组都能用 1012 核实开关。仅应答、卡滞、数字冒充布尔和推送冲突四组均不得报已核实。一个票据只有一次 6003 写入。充电继电器和急停分开验证 |
| 设备执行反馈 | `python3 -B tools/robokit_equipment_trial.py "$testroot/effects"`。查原结果可加 `--review`，不启动服务 | 两种独立清除配置、仅应答未执行、应答丢失、缺少观测和错应答号。核对车端观测、实际帧、原票据及独立设备记录。常规调度不启用声音协议 |
| 原调试页面 | Windows 上以装有 Playwright 的 Python 执行 `python -B tools/robokit_equipment_browser.py runtime/equipment-ui-01` | 普通、货架、货物三种隔离配置均无设备核验及原始文件入口。核对陈旧按钮、错配动作不会发请求，再对照当前车辆、HTTP 请求和 TCP 实际收帧 |
| 三维扫图 | `python -B tools/robokit_maplog_browser.py runtime/maplog-ui-01` | 配置可取件的虚拟车，验证实时预览、建图、地图导入导出与到站。CAS 不发原始扫描读取请求，不提供文件下载链接 |
| 车辆与调度操作 | `python -B tools/robokit_vehicles_browser.py runtime/vehicles-ui-01`、`python -B tools/robokit_operator_browser.py runtime/actions-ui-01 --actions`、`python -B tools/robokit_operator_browser.py runtime/operator-ui-01`、`python -B tools/robokit_orders_browser.py runtime/orders-ui-01 --cases queue policy charging transfer reroute` | 分别使用新目录。核对车辆档案与切车、运动与停止、授权与恢复、充电、双车交接、改派和策略变更。结合任务终态及收发记录判读预期拒绝与主动取消 |
| 具名动态障碍物 | `python3 -B tools/robokit_obstacle_trial.py "$testroot/obstacles"` | 7 组独立库，含车体坐标变换、地图矩形、双端重启、跨车改道、外部新增及具名解除，Windows 可加 `--edge` |
| 服务器未授权或只读 | `python3 -B tools/robokit_permission_trial.py "$testroot/permissions"` | 对比 no-capability 和 read-only。配置拒绝，目标请求未发送，无写入记录或执行动作 |
| 服务器允许但设备未安装 | `python3 -B tools/robokit_absent_trial.py "$testroot/absent"` | 观察 read、write、legacy 的 checks.json，核对控制器明确拒绝和服务存储状态。控制器仅在 TCP 写入成功后记录该帧。用写入前的 `tx_begin_ns` 核对所属请求窗口，保留写完后记日志的 `time_ns`，后者可晚于 HTTP 返回。旧记录仅有后者。两者均不替代服务器派单的实际输出时间 |
| 辅助通道 | `python3 -B tools/robokit_maplog_trial.py "$testroot/maplog"` | 17002、旧版 UDP、三维附件、错误应答及拒绝路径。1780 应答号仍是样例。结束后在原命令末尾加 `--review` 只读核对扫图流量和报文 |
| 地图切换 | `python3 -B tools/robokit_cutover_trial.py "$testroot/cutover"` | 四车和五车在途拒绝，部分拒载和重启后冻结，退回旧图后再上新版本 |
| 任务变更 | `python3 -B tools/robokit_order_trial.py "$testroot/order"` | 排队、停稳、截停、替换、改派和带货拒绝 |
| 取卸与交接 | `python3 -B tools/robokit_cargo_trial.py "$testroot/cargo"` | 原车、标签、库位与交接车一致，异常保留归属 |
| 库存、标签和重启 | `python3 -B tools/robokit_inventory_trial.py "$testroot/stock"` | 第二轮缺货、卸货位已有另一托盘、交接错标签。每组重启前后分别拒绝重发、重做、继续、撤销，竞争单未下发。加 `--edge` 需 Windows 浏览器依赖。复核原始记录可用原命令另加 `--review "$testroot/stock-check.json"` |
| 前移与识别 | `python3 -B tools/robokit_fork_trial.py "$testroot/fork"` | 量程、收回、定高、识别资源、暂停和重启 |
| 工位 | `python3 -B tools/robokit_workcell_trial.py "$testroot/workcell"` 及 `python3 -B tools/robokit_workcell_queue.py "$testroot/queue"` | 接近、倒入、作业、正出和清场。出口未空、确认迟到时保留占用 |
| 道路与多车 | `python3 -B tools/robokit_traffic_trial.py "$testroot/traffic"` 及 `python3 -B tools/robokit_incident_trial.py "$testroot/incident"` | 有解让行、无解停车、人工处理分列。checkpoint 核实首车在 K 中停后才提交 K 至 Y0。检查叠加故障与旧连接反馈 |
| 选车与策略 | `python3 -B tools/robokit_selection_trial.py "$testroot/selection"` | 比对四种策略、改策略、等待提级和车型能力 |
| 暂停与恢复 | `python3 -B tools/robokit_recovery_trial.py "$testroot/recovery"`，另用新目录并加 `--holding` | 同一授权对账，等待线后段只有重审通过才可发送 |
| 逐车取权与离桩 | `python3 -B -m unittest discover -s console -p test_robokit_site.py -v` | 另用进程内的独立 TCP 端点检验部分取权、重启时出口被占、在桩停供、原意图核对和错误历史。检查首批段号、实际 3066 和 6005 次数、货物凭证及中止终态。与独立进程的联合试验分开记录 |
| 故障、急停和时钟 | 顺序运行 `python3 -B tools/robokit_fault_trial.py "$testroot/fault"`、`python3 -B tools/robokit_safety_trial.py "$testroot/safety"`、`python3 -B tools/robokit_clock_trial.py "$testroot/clock"` | 明确 NotFound、已拒绝、无应答分开处理。仅改变控制器样例时间，不改计算机时钟 |
| 升级 | `python3 -B tools/robokit_upgrade_trial.py "$testroot/upgrade"` | 依赖本地 Git 的 ee7cdcc。创建独立旧库、在线备份后升级。旧取货历史缺失时仍暂停属于预期，其他组核实旧单和新单。Windows 可加 `--browser` |

**并行试验的端口。** 同一主机的批量回归和浏览器场景使用各自的 HTTP 和车辆端口。给第 1 辆指定 `--base` 后，后续每辆车的基端口增加 100。按上表完整运行交通试验时，最后一个 checkpoint 场景的 3 台车会使用 30404、30504、30604 等端口。若另有工艺场景使用 30604，应先正常结束那组服务或错开完整的控制器端口范围。遇到 `cannot listen`，保留首次 `process.log`，核对占用者和试验配置，用新目录重跑。此时不能把未就绪的车辆算入业务。

每项通过还需核对预期分支。故意丢失应答时，检查锁、原段号和终态，不把无响应自动视为失败或可重发。未知状态久留时先查 `process.log`、`http.jsonl`、`wire.jsonl`、`motion*.jsonl` 或对应摘要。日志文件按场景开启，压测默认不保存全部状态帧。控制器记录由试验端读取，服务器不读取它们。

Windows 在干净 Git 工作树运行 `python -B tools/robokit_cas_suite.py runtime/ui-all --complete`。如另有获准且含 LM1、LM2 的参考 SMAP，在命令末加 `--reference "本地文件路径"`。该项只在独立场景使用原始参考文件，结果不影响默认开机地图。核对 summary.json 的源码版本、clean_version、每项 exit_code 及子目录，保留失败的首次输出。轻量编辑器使用 `python -B tools/sim_editor_browser.py runtime/editor`，仅该位图测试固定 Edge 2D 画布渲染路径。

对照实时扫图时，`observations.json` 的 `first_sample` 是首次达到预览条件的反馈。`samples` 是 6101 结束、取回结果后再次查询的会话统计。默认在预览后至少再等 3 帧。用新目录加 `--extra-frames 0` 可取消额外等待，结束前仍可能到达新帧。核实时前者只和控制器对应的前几帧比较，后者必须和完整流的帧数、数据字节数及合成的束数或点数一致。仅离线的 3D 试验不应收到实时数据。两次读数及 `wire.jsonl` 都保留，离线复核不建立连接。

在 Windows 复查页面加载失败和恢复时，使用空闲的 18771–18775 端口及五组隔离的本机控制器。先结束使用同组端口的其他测试。在完整源码根目录执行下列命令，使用未存在的目录。

~~~powershell
python -B tools/robokit_records_browser.py runtime/recheck-entry --cases entry_script entry_state entry_path entry_chain entry_draft
~~~

前四项从车辆管理返回任务管理，依次在当前浏览器中中断任务脚本、挂起状态查询、挂起路径草稿或挂起自定义任务草稿。检查每项的 `isolated.png`、`browser.json` 和 `accepted-0.jsonl`。车队链接应只有一个，仍能打开车队和地图库。脚本缺失时依赖脚本的按钮应停用，重新加载可恢复。读取超时显示“条数待核实”，路径统计卡显示“—”。无任务的用例在恢复后才显示“共 0 条”。四项均无页面写请求或车端接单。

最后一项预置路径草稿，暂停刷新后核实 `preserved.png` 中的旧草稿只能查看。恢复后再保存，延迟 2.6 s 才放行写请求。预期只有一次保存，修订号只增加 1，车端不执行。五项结论见 `summary.json`。不加 `--cases` 时仍运行原有草稿、任务链、到站和撤销四组。

只复查任务状态中断时，在 Windows 完整工程根执行 `python -B tools/robokit_records_browser.py runtime/recheck-queue --cases withdraw`。V1 在 A1 待命，任务链已提交并排队。脚本先验证后端拒绝修改或删除已提交记录，再仅对这一个浏览器页面中断状态读取，并另外模拟模式变化。查 `withdraw/state-interruption.json` 与两张中断截图。恢复后确认取消一次，原库重启后仍为已取消，车端接单为零。

### 短段与等位复验

在工程根使用独立的空目录。下列试验只连接本机 TCP 虚拟车。先在小场景中检查占用，再按需要核对百车结果。已有证据只需执行对应的只读复核命令。

~~~bash
python3 -B tools/robokit_window_trial.py runtime/held-exit
python3 -B tools/robokit_window_trial.py runtime/held-exit --review
python3 -B tools/robokit_trial.py runtime/linked-window --count 100 --base 20004 --http 18671 --traffic linked --auto --rounds 2 --forecast --stream --clearance --linked-stops --motion-audit --drop
python3 -B tools/robokit_trial_audit.py runtime/linked-window
~~~

第一组让 V3 进入尚未授权的第二段。V1 在 H1 停靠，V2 使用上游，原库重启后保持对 V3 的等待。V3 驶离后 V1 必须依次经 J1、B1 完成。原单三次受理，两处有独立停车证据。第二组沿用互通试验图，`--linked-stops` 只在已核对间距和站型的工位外增加可停车标记。100 台车共有 50 个这样的普通站，未增删道路。此选项须与 `--traffic linked --clearance --motion-audit` 同用。实际项目的停车点必须另按真实地图核定。

## 负载与补能复验

所有场景使用受控本机虚拟车。每组先确认空闲端口和独立目录，记录代码提交、已有修改、操作系统、CPU 与内存。避免同时运行另一组性能负载。单车、两车、五车和二十车可先用第一组命令缩小规模。以下示例依赖上文的新建 `testroot`。

~~~bash
python3 -B tools/robokit_trial.py "$testroot/n5" --count 5 --auto --rounds 2 --drop --motion-audit
python3 -B tools/robokit_trial_audit.py "$testroot/n5" > "$testroot/n5/independent.json"
python3 -B tools/robokit_trial.py "$testroot/bypass" --count 100 --auto --rounds 2 --mixed --bypass --drop --motion-audit
python3 -B tools/robokit_trial_audit.py "$testroot/bypass" > "$testroot/bypass/independent.json"
python3 -B tools/robokit_energy_matrix.py "$testroot/energy" --count 100 --shapes scarce symmetric single offset --schemes nearest classic adaptive --trials 2 --seconds 55 --base 20004 --http 18902
python3 -B tools/robokit_energy_matrix.py "$testroot/contention" --count 100 --shapes unequal mirrored remote --schemes nearest classic adaptive --trials 2 --seconds 55 --base 20004 --http 18902
python3 -B tools/robokit_spare_trial.py "$testroot/alternates" --count 100
~~~

- 在 `--mixed` 原图上分别去掉 `--bypass`、换用 `--handoff`，或保留 `--bypass` 再加 `--shortest-only`。另测 `--traffic throat --auto --whole-route`、`--traffic network --auto`、`--traffic linked --auto --start-low`、`--traffic linked --auto --forecast --stream`、`--traffic junction --auto`，这些替换原先的 `--mixed --bypass --auto`，每次使用新目录。拓扑、可选等待站和到单方式均会影响结果。
- 窄道分段复验使用 `python3 -B tools/robokit_trial.py "$testroot/aisle-split" --traffic throat --count 100 --rounds 2 --auto --drop --motion-audit --clearance`。停止后执行 `python3 -B tools/robokit_trial_audit.py "$testroot/aisle-split"`。另用新目录将 `--clearance` 换为 `--whole-route` 或去掉，依次对照整段互斥、仅允许到等待线。去掉 `--auto` 时按原车派单，三组均应同步去掉。使用独立目录逐组运行。
- 单独使用 `--clearance` 时只为隔离试验设置已有的 H/J 停车点。车到入口等待线只是首批完成。前车越过共享段到出口停稳后，调度服务核实车况并授权驶往终站。复核时用控制器最后一段的完成记录核对车号、段号、来源、停点、空载、速度和空队列，核对服务清场时刻不晚于后车过道授权的提交。无证据不能缩短占用。原图的 M/N 汇合节点不能当作远端 H/J 清场点。仍需对所有车辆的位置插值检查间距。
- 补能矩阵按同图、同初始电量、同速度与充电速率，2 秒时给每台车一笔普通任务。nearest 把每辆车固定给最近桩，classic 由原策略分配，adaptive 允许按可用桩数打破同电量平局。第二轮反序。主等待从统一触发时刻到首次实际电量增加。每车的接触、供电、增量、停供、物理脱离和驶离点都在 per-car.json。普通单可能因指定低电车全部超过 1 s，也须报告。
- 补充矩阵单列，避免改变原四组权重。每两台车中电量 16% 的车可用两桩，19% 的车仅有一桩。`unequal` 备用桩往返多 4 m，`mirrored` 把备用桩换至对侧并增加 2–8 m，`remote` 多 16 m。前两组检查两桩同时供电和低电优先，后一组在默认代价下仍串行。查看两车各自的等待和下一笔移动的真实输出。
- 可替代车辆对照中，每两辆有一辆初始低电。pinned 指定原车，available 不指定，under-rated 让备选车额定载重低于订单声明值。查每单计划、承诺、实际发送、接收和完成时间。额定不足的车即使空闲也不能接该单。

### 多辆低电车共用一排桩

这四种附加布局需显式选择，保留原默认矩阵。每排 4 台或 10 台，间距 16 m，首台后方 10 m 有独立桩。各车从自己的起点出发，补能完成后返回原站，再执行两秒时提交的指定车移动。四车初始电量从 16% 递增至 19%，十车从 10% 递增至 19%。固定最近桩在前后等距时固定选前方，末车选身后的桩。两轮反转三种策略的运行顺序。

~~~bash
python3 -B tools/robokit_energy_matrix.py "$testroot/rows" --count 100 --shapes row4 skew4 row10 skew10 --trials 2 --speed 1.5 --rate 0.12 --seconds 55 --base 20004 --http 18902
~~~

在 `row4` 和 `row10` 中，两个起点之间的桩距左右各 8 m。若道路可用，首车多走 4 m 往返就能为其余车辆腾出相邻桩。`skew4` 和 `skew10` 中，前方 6 m、后方 10 m。改用前一桩的每台车都需多走 8 m 往返，合计 24 m 或 72 m，超过默认整组代价上限。车辆总数须为各所选排长的整数倍。

核对 `summary.json`、每组的 `per-car.json`、`result.json`、`geometry.json` 和控制器记录。分别比较相同布局、同一车号的首次实际电量增长、停供、退出与普通单完成，不从平均值推断每辆车都变快。只在具备实际替代路线时才对比并发进桩。

**Windows 回环建连。** 本机试验 HTTP 客户端在 127.0.0.1 建连阶段遇到 WinError 10055 时，若连接尚未建立且未发出 HTTP 内容，可分别等待 50 和 200 ms 再试，最多尝试三次。每次失败写入本轮目录的 `connect-errors.jsonl`。读响应失败、写入阶段异常及 HTTP 拒绝不触发该重试。长稳状态读取的独立恢复仍记入 `read_errors.jsonl`。保留两类记录和实际到单时间。不要把试验客户端的规则扩展到车辆写指令。

### 百车同时处理普通任务和多个等待环

下列独立负载保留 92 辆车的业务，另 8 辆构成三车和五车两个等待环。每环有一个允许让行的站点。首批 100 单同时进入，其后普通单按预生成时间表释放，环内车辆每 185 秒再接一批转移任务。每车首次导航的直接应答丢失。地图、到单、每台车的运动和作业证据都保存在新目录。默认入单 450 秒，等待清空再核查。执行目录不能复用。

~~~bash
python3 -B tools/robokit_mixed_trial.py "$testroot/mixed" --count 100 --seconds 450 --seed 4769
python3 -B tools/robokit_mixed_audit.py "$testroot/mixed" "$testroot/mixed-recheck.json"
~~~

对照 `independent.json` 和复算结果。按 `business` 统计全部业务，按 `ordinary`、`injected_original` 分列普通和环内原单。另看自动补能与让行、自然竞争、注入环次、`cycles.from_first` 让行首发和 `cycles.to_clear` 完成清场。只计入真实发出的指令。业务响应超过 1 s 或让行处理超过 100 ms 要保留，不因最终完成而忽略。若遇超时，检查 `failure.json`、`samples.jsonl`、`observations.jsonl` 和最后的受理、占用记录。脚本退出成功表示证据一致，时延要另行评价。

### 固定到单和逐档长稳

同一台 Ubuntu 的固定时刻混合负载用以下命令，每档更换目录。驱动在服务正常时按计划入单，过期批次仍会保留。关闭入单窗口后等待清空，再离线审计。下面使用 Bash。不中途改源码、重启机器或暂停虚拟机。

~~~bash
seconds=3600
out="$testroot/shift-$seconds"
python3 -B -u tools/robokit_shift.py "$out" --count 100 --speed 1.5 --drain 0.003 --seconds "$seconds" \
  --base 20004 --http 18671 --period 72 --charge-rate .12 --seed 263 --warm 5 \
  --idle-forecast --compact-tracks > "$out.log" 2>&1 &
driver=$!
python3 -B tools/robokit_resources.py "$out-host.jsonl" --pid "$driver" --folder "$out" &
sampler=$!
driver_status=0
sampler_status=0
wait "$driver" || driver_status=$?
wait "$sampler" || sampler_status=$?
echo "driver=$driver_status sampler=$sampler_status"
if [ "$driver_status" = 0 ] && [ "$sampler_status" = 0 ]; then
  python3 -B tools/robokit_resources.py "$out-host.jsonl" --folder "$out" > "$out-host.json"
fi
~~~

1. 先检查两个退出码都是 0。另一个终端用 `tail -n 2 运行目录/samples.jsonl` 看在线数、最老未结单、保护原因和等待。正常结束后查 window.json、arrivals.json、census.json、independent.json 与同级资源文件。运行失败先保留 failure.json、原库、进程日志、未结授权和实际到单，未跑完的样本单列。
2. 同版本 1 h 完整核查后再以 28,800 秒做 8 h。后续 24 h、72 h 分档使用真实经过时间。固定计划按 4 车分组，首批齐发，后续错峰。速度和电池耗用均为测试设定，禁止用运动加速倍数换算长稳时长。
3. 业务、自动补能和让行分账。对每笔单先查原始到达至实际 3066 成功写出，再看控制器接单和最终清场。客户端写完后才取时间，另一进程可能先入队，负差保留。跨机时间不可直接相减。到达等待线、另选车、有效绕行和清场分列。未结束、无输出和无冲突样本均须说明。
4. 采样进程从 Linux 的 /proc 读取本次服务、控制器和驱动的 PID、CPU、驻留内存、线程和文件描述符，默认约 2 秒一次，约 10 秒统计本轮所属回环 TCP 套接字。CPU 统一除以可见逻辑核数，内存除以整机内存。网络速率取回环口，可能含本机其他通信。按角色和整机分别报告。几何审计使用采样位置、线性插值和给定圆盘，在直线试验图核对授权与运动。该模型不能标定实际货叉尺寸、制动、路面或现场载荷。
5. 驱动会先停止服务器，随后等待各控制器写完记录。采样器在读取进程 I/O 或文件描述符时遇到拒绝访问，会复查进程状态。只跳过已退出或已更换身份的进程。仍在运行且权限不足、主机计数缺失均按采样失败处理。保留原始记录和两个退出码，换新目录复跑。不要提权或用零补齐计数。只比较同一组 PID 的连续采样，按业务窗口核实覆盖时间和缺失样本。

### 多日记录和离线核对

长时间记录可以逐文件压缩，减少试验机上的磁盘与报告生成开销。使用新的运行目录。沿用上面的资源采样和等待命令，只在 `tools/robokit_shift.py` 的参数中加入 `--archive-traces`。它启用分车位置记录，保存动作 JSONL 和各车二进制轨迹的 gzip 文件。接单文件、原库、时间窗口、订单计划和资源采样仍单独保存。保持控制器进程的输入管道由驱动管理，正常关闭后才能得到完整文件。

- 先用较短窗口同时加 `--mirror-traces`，核对普通日志和压缩记录完全一致。长测不加此选项，以免存储两份运动记录。以这台机器的实际文件增长和剩余空间估算容量，别用压缩率代替可用空间检查。
- 采集结束显示 `CAPTURED_PENDING_OFFLINE_REVIEW`。此时只得到 capture.json 和原始证据，跳过汇总全量订单的 result.json、timings.json，尚未判定试验通过。不要把采集成功计入验收。保留同级资源文件、进程日志和源码版本。
- 确认相关进程正常停止后，完整复制本次输出目录至空间足够的本机位置。用同一版完整工程，在工程根执行 `python3 -B tools/robokit_archive_review.py 复制后的目录 --expand`。展开需要额外磁盘空间。Windows 可换为 `python`。已有普通文件逐字节核对，不会被覆盖。
- 程序核实控制器退出、日志长度、位置文件的车号和采样条数，从数据库按笔取单，再核对计划、发送意图、TCP 受理、动作、路径、占用和终态。首次成功写出 independent.json，已有结果时逐字段比较。可不加 `--expand` 再次复核。缺文件、截断或内容不符时保留原件，换用另外的完整副本排查。性能仍需按各个分布、超限、未结与资源统计分别判定。

## 运行库与故障处理

- 目录自带的 demo.json 和 run-*/ready.json 对应同一部署。先确认运行目录、服务与设备进程、在线车辆和地图，再读取原库。禁止仅删除锁文件强制接管。故障注入只对明确启动的独立虚拟控制器生效。
- 工作库用 SQLite 的在线备份机制取得一致快照。运行中不能只复制主库，配套保存车辆检查点、工位状态和地图。普通升级演练由专用工具在新目录做，回退时停止新版本，按版本恢复匹配的整套旧状态。新版本已经发出过车辆操作时，要先按原段核实实际状态，不能用旧账覆盖后续执行。
- 发生拒绝、无应答或异常状态时，按业务号、车号、图版、授权号、段号和协议序号串联请求、执行与反馈。确认应用错误码、控制权、载态和路权。对仍有疑问的订单保留原占用。需要人工处置的入口和证据见[接口说明](系统接口与RoboKit对接说明.md)。
