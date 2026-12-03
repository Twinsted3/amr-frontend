# AMR 智能调度系统

项目仍在持续开发和实车联调准备阶段。控制台提供 CAS 风格的地图、车辆、任务和调试页面。共享模块负责派单与策略，轻量及 Gazebo 用于复跑调度验证。

| 目录 | 职责 |
| --- | --- |
| console/common、console/field、console/sim | 公共页面与存储、实车适配、仿真控制台 |
| dispatch_core | 公共派单和调度策略 |
| warehouse_dispatch_ws_20261104 | ROS 2 场景、执行端、实验与测试 |
| cas_recovery | 原版恢复参考资料 |

实车空库页面使用 Python 3.10+ 标准库。ROS 2 对接、轻量与 Gazebo 使用 Ubuntu 上的 ROS 2 Kilted 工程。仿真求解依赖见 ROS 工作区的 requirements-dispatch.txt。

~~~bash
# 在仓库根目录运行，三个模式使用各自数据库
python3 -B console/app.py --mode field --port 8081
source warehouse_dispatch_ws_20261104/scripts/env.sh
python3 -B console/app.py --mode sim --lightweight --port 8082
# Gazebo 调度服务运行后，单开一个控制台
python3 -B console/app.py --mode sim --port 8083 --gazebo-url http://127.0.0.1:8866
~~~

浏览器访问相应端口的环回地址。跨机演示经 SSH 本地转发访问。Gazebo 场景的构建、启动及停止见 [ROS 工作区](warehouse_dispatch_ws_20261104/README.md)。关闭控制台在其终端按 Ctrl+C。

~~~bash
source warehouse_dispatch_ws_20261104/scripts/env.sh
python3 -B -m unittest discover -s console -p 'test_*.py'
(cd warehouse_dispatch_ws_20261104 && python3 -B -m unittest discover -s tests)
~~~

[操作入口](手动操作指南.md) · [调度原理](调度算法说明.md) · [工程约定](AGENTS.md)。经确认后可用 tools/package_field.py 从选定提交生成独立实车联调包。
