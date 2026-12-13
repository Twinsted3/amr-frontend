#!/usr/bin/env bash
# Run under Ubuntu with a clean virtual-only ROS domain. Use a new directory per suite.
set -e
repo=$(cd "$(dirname "$0")/../.." && pwd)
cd "$repo"
out=${1:?new output directory}
suite=${2:-short}
mkdir "$out"
out=$(cd "$out" && pwd)
set -e
W=$PWD/warehouse_dispatch_ws_20261104
source /opt/ros/kilted/setup.bash
export PYTHONPATH="$PWD:$PWD/console:$W/src/warehouse_sim:$W/tools:$W/tests:$W/vendor/networkx-3.4.2-py3-none-any.whl:$PYTHONPATH"
export PYTHONHASHSEED=0 ROS_DOMAIN_ID=91 ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST
unset ROS_STATIC_PEERS ROS_DISCOVERY_SERVER ROS_LOCALHOST_ONLY
git rev-parse HEAD > "$out/version"
run() {
 local tag=$1
 shift
 rc=0
 AMR_TASK_TRACE="$out/$tag-{pid}.jsonl" "$@" > "$out/$tag.log" 2>&1 || rc=$?
 echo "$tag $rc $(date -Is)" >> "$out/status.txt"
}

case "$suite" in
short)
  run unit python3 -m unittest discover -s "$W/tests" -v
  run console env ROS_DOMAIN_ID=68 python3 -m unittest discover -s console -v
  run energy python3 "$W/tools/energy_trial.py" "$out/energy"
  run regions python3 "$W/tools/region_trial.py" "$out/regions.json"
  run priority python3 "$W/tools/busy_fleet_probe.py" "$out/priority.json" --priority-stream
  run policies python3 "$W/tools/busy_fleet_probe.py" "$out/policies.json" --priority-stream --resource-policy
  python3 "$W/tools/resource_metrics.py" "$out" priority policies
  ;;
ros)
  run ros python3 "$W/tools/candidate_fleet_probe.py" "$out/ros" --resources
  run traffic python3 "$W/tools/candidate_fleet_probe.py" "$out/traffic" --traffic
  run rolling python3 "$W/tools/candidate_fleet_probe.py" "$out/rolling" --rolling --restart-orders
  run forklift python3 "$W/tools/candidate_fleet_probe.py" "$out/forklift" --forklift
  ;;
mixed)
  run ref2 python3 "$W/tools/rolling_load_probe.py" "$out/ref2" --event-delivery
  run mix2 python3 "$W/tools/rolling_load_probe.py" "$out/mix2" --event-delivery --resources
  python3 "$W/tools/resource_metrics.py" "$out" ref2 mix2
  ;;
scale)
run busy python3 "$W/tools/busy_fleet_probe.py" "$out/busy.json" --ticks 400 --drain-ticks 1600
run impaired python3 "$W/tools/busy_fleet_probe.py" "$out/impaired.json" --ticks 400 --drain-ticks 1600 --impaired
run stream python3 "$W/tools/shared_fleet_acceptance.py" --vehicles 100 --stream --soak-rounds 7 --feedback-loss --stress --restart --persistent-blockage --report "$out/stream.json"
for seed in 22 97 37; do run seed$seed python3 "$W/tools/forklift_benchmark.py" --traffic-strategy baseline --seed "$seed" --report "$out/seed$seed.json";done
  run risk python3 "$W/tools/busy_fleet_probe.py" "$out/risk.json" --ticks 400 --drain-ticks 1600 --resource-policy
  python3 "$W/tools/resource_metrics.py" "$out" busy impaired stream seed22 seed37 seed97 risk
  ;;
options)
run extra python3 "$W/tools/busy_fleet_probe.py" "$out/extra.json" --ticks 400 --drain-ticks 1600 --impaired --extra-bay
for mode in joint22 fixed22 nearest22 joint97 fixed97;do
  opts=()
  case "$mode" in
   joint*) opts=(--resource-policy);;
   nearest*) opts=(--nearest);;
  esac
  run "$mode" python3 "$W/tools/forklift_benchmark.py" --fixed-window --seed "${mode: -2}" --traffic-strategy baseline --report "$out/$mode.json" "${opts[@]}"
done
python3 "$W/tools/resource_metrics.py" "$out" joint22 fixed22 nearest22 joint97 fixed97 extra
  ;;
ap13)
  r=$out
  test -f "${G4_GAZEBO:?path to prior g4_gazebo output}/install/setup.bash"
source "$W/scripts/env.sh"
source "$G4_GAZEBO/install/setup.bash"
export GZ_IP=127.0.0.1 GZ_PARTITION=g4-special-$$ ROS_DOMAIN_ID=82 ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST
sub="$r/ap13";mkdir "$sub"; cd "$sub"
export SIM_AP13_SCENE=$sub/scene.json
python3 -m warehouse_sim.ap13_scene "$HOME/amr-frontend/runtime/inputs/default.smap" "$sub" >scene.log
setsid ros2 launch warehouse_sim ap13_demo.launch.py robots:=2 gui:=false >launch.log 2>&1 & launch=$!
trap 'kill -INT -- "-$launch" 2>/dev/null || true; sleep 5; kill -TERM -- "-$launch" 2>/dev/null || true' EXIT
python3 "$W/tools/gazebo_ap13_probe.py" --robots 2 --report "$sub/report.json" >probe.log 2>&1
tail -2 probe.log |cut -c1-190
  echo 'ap13 0' > "$out/status.txt"
  ;;
*) echo 'suite: short, ros, mixed, scale, options, ap13' >&2; exit 2;;
esac
cat "$out/status.txt"
awk '$2!=0 {bad=1} END{exit bad}' "$out/status.txt"
