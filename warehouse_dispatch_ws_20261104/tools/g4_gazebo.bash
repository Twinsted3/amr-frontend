#!/usr/bin/env bash
# Run from repo root with an unused evidence directory and a local ROS domain.
set -e
repo=$PWD
w="$repo/warehouse_dispatch_ws_20261104"
out=${1:?empty evidence directory}
mkdir -p "$out"
out=$(cd "$out" && pwd)
test -z "$(ls -A "$out")"
if ss -ltn | grep -Eq ':(8866|18505) '; then echo "test ports occupied";exit 1;fi
source /opt/ros/kilted/setup.bash
source "$w/scripts/env.sh"
colcon --log-base "$out/build-log" build --base-paths "$w/src" --build-base "$out/build" --install-base "$out/install" > "$out/build.log" 2>&1
source "$out/install/setup.bash"
export PYTHONPATH="$repo:$w/src/warehouse_sim:$w/vendor/networkx-3.4.2-py3-none-any.whl:$PYTHONPATH"
export ROS_DOMAIN_ID=82 ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST GZ_IP=127.0.0.1 GZ_PARTITION="g4-$$"
unset ROS_STATIC_PEERS ROS_DISCOVERY_SERVER ROS_LOCALHOST_ONLY SIM_MAP_SWITCH_DIR
export SIM_AP13_SCENE="$out/scene.json"
cd "$out"
python3 -m warehouse_sim.ap13_scene "$repo/runtime/inputs/default.smap" "$out" --ordinary-transport
setsid ros2 launch warehouse_sim ap13_demo.launch.py robots:=1 gui:=false >launch.log 2>&1 & launch=$!
setsid ros2 run warehouse_sim dispatch_dashboard --ros-args -p robots:=1 >dashboard.log 2>&1 & dash=$!
python3 -u "$repo/console/app.py" --mode sim --port 18505 --gazebo-url http://127.0.0.1:8866 --db "$out/web.sqlite3" >web.log 2>&1 & web=$!
cleanup(){
  kill -INT -- "-$launch" "-$dash" 2>/dev/null || true
  kill -TERM "$web" 2>/dev/null || true
  sleep 5
  kill -TERM -- "-$launch" "-$dash" 2>/dev/null || true
}
trap cleanup EXIT
python3 -u "$w/tools/gazebo_workcell_observer.py" "$out/physical.json" >observer.log 2>&1
sleep 5  # Let the CAS poll observe the same terminal state.
