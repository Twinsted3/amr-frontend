# AMR 调度控制台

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
