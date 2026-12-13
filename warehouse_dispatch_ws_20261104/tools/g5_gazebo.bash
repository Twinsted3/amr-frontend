set -e
cd "$(dirname "$0")/../.."
W="$PWD/warehouse_dispatch_ws_20261104"
source /opt/ros/kilted/setup.bash
export PYTHONPATH="$PWD:$W/src/warehouse_sim:$W/vendor/networkx-3.4.2-py3-none-any.whl${PYTHONPATH:+:$PYTHONPATH}"
export ROS_DOMAIN_ID=91 ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST
unset ROS_STATIC_PEERS ROS_DISCOVERY_SERVER ROS_LOCALHOST_ONLY
run=${1:?new absolute directory}
[[ "$run" = /* && ! -e "$run" ]]
mkdir -p "$run"
export PYTHONHASHSEED=0
source "$W/scripts/env.sh"
colcon --log-base "$run/build-log" build --base-paths "$W/src" --build-base "$run/build" --install-base "$run/install" > "$run/current-build.log" 2>&1
source "$run/install/setup.bash"
export ROS_DOMAIN_ID=92 ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST GZ_IP=127.0.0.1
unset ROS_STATIC_PEERS ROS_DISCOVERY_SERVER ROS_LOCALHOST_ONLY
failed=0
for scenario in four five; do
 sub="$run/verified-gz-$scenario"
 mkdir -p "$sub/maps"; cd "$sub"
 export GZ_PARTITION="amr-g5-$$-$scenario"
 if ss -ltn | grep -q ':8866 '; then echo "dashboard port busy"; exit 1; fi
   unset SIM_AP13_SCENE
   export SIM_MAP_SWITCH_DIR="$sub/maps" SIM_ROUTE_MODE=segmented
   count=4; policy=segment_traffic_policy
   if [ "$scenario" = five ]; then count=5; fi
   export SIM_TRAFFIC_POLICY="$W/tools/$policy.json"
   setsid ros2 launch warehouse_sim fleet_demo.launch.py robots:=$count gui:=false initial_soc:=0.95 feedback_handling:=true durable_db:="$sub/dispatch.db" executor_db:="$sub/executor.db" actions_db:="$sub/actions.db" battery_db:="$sub/battery.db" >launch.log 2>&1 & launch=$!
   if python3 "$W/tools/g5_gazebo.py" "$sub/cutover.json" $count "$W/src/warehouse_sim/maps/warehouse.smap" >map.log 2>&1; then
     case "$scenario" in four) python3 "$W/tools/segment_traffic_probe.py" segmented >probe.log 2>&1 || tail -3 probe.log;; five) python3 "$W/tools/five_short_probe.py" --second-goal AP_PICK_01 >probe.log 2>&1 || tail -3 probe.log;; esac
   fi
 if ! grep -q '"status": "PASS"' probe.log; then failed=1; fi
 kill -INT -- "-$launch" 2>/dev/null || true; sleep 4
 kill -TERM -- "-$launch" 2>/dev/null || true; sleep 2
 kill -KILL -- "-$launch" 2>/dev/null || true; wait "$launch" || true
done
touch "$run/physical.finished"
exit "$failed"
