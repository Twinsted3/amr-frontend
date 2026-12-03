# AMR 实车调度联调包

用于核对服务器页面、车况和现场适配器。解压到独立目录后，在装有 Python 3.10+ 的 Ubuntu 上执行：

~~~bash
python3 -B console/app.py --mode field --port 8081 --db runtime/field.sqlite3
~~~

启动后使用空库，在同机浏览器打开 http://127.0.0.1:8081。跨机从 Windows PowerShell 建立 SSH 隧道，替换账号和服务器地址：

~~~powershell
ssh -NT -o ExitOnForwardFailure=yes -L 8081:127.0.0.1:8081 user@ubuntu-server
~~~

服务器终端按 Ctrl+C 停止。先在地图管理导入现场 SMAP 并预览，再登记车辆 IP 和端口，检查任务草稿及车辆调试。地图应用、动作执行和在线状态以真实反馈为准。

车端只读检查在与现有底盘桥相同的 ROS 2 Kilted 环境运行 console/field/vehicle_gateway.py，使用 --vehicle-id 和 --read-only。将网关的环回服务经现场约定的 SSH 转发到调度端，在控制台用 --vehicle-address-binding 配置车辆地址与唯一车号，用 --ros-status-target 指向调度本机转发端口。车端与服务端先按实际车号、状态话题和坐标系核对。已知状态能力包含里程计、诊断及货叉反馈。

已实现受门控的底盘和货叉手动调试通道。现场启用需另行验证和授权。扫图、自动充电和现场自动任务等待对应接口、回执及现场验收。实际自动导航适配器配置字段见 site-config.example.json，替换 provider 为已验证本地适配器后才可使用。空库页面无需 ROS。可选栅格图配对用 requirements-field-optional.txt，ROS 依赖随现场系统安装。来源见 VERSION.txt。
