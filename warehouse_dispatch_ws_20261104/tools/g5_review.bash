#!/usr/bin/env bash
# Each suite writes to a fresh directory. Never point this lab at field services.
set -e
repo=$(cd "$(dirname "$0")/../.." && pwd)
cd "$repo"
W=$PWD/warehouse_dispatch_ws_20261104
run=${1:?new absolute directory}
suite=${2:-faults}
[[ "$run" = /* && ! -e "$run" ]] || exit 2
mkdir "$run"
source /opt/ros/kilted/setup.bash
export PYTHONPATH="$PWD:$PWD/console:$W/src/warehouse_sim:$W/tools:$W/tests:$W/vendor/networkx-3.4.2-py3-none-any.whl:$PYTHONPATH"
export PYTHONHASHSEED=0 ROS_DOMAIN_ID=91 ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST
unset ROS_STATIC_PEERS ROS_DISCOVERY_SERVER ROS_LOCALHOST_ONLY
git rev-parse HEAD > "$run/version"
case "$suite" in
faults)
  python3 "$W/tools/g5_crash.py" "$run/crash.json"
  python3 -m unittest discover -s "$W/tests" -v >"$run/unit.log" 2>&1
  ROS_DOMAIN_ID=68 python3 -m unittest discover -s console -v >"$run/console.log" 2>&1
  tail -4 "$run/unit.log"
  tail -4 "$run/console.log"
  ;;
ros)
  python3 "$W/tools/g5_ros.py" "$run/restart"
  bash "$W/tools/g4_review.bash" "$run/ros" ros
  ;;
scale)
  bash "$W/tools/g4_review.bash" "$run/scale" scale
  for mode in repair extra both; do
    opts=()
    if [[ "$mode" != extra ]]; then opts+=(--restore-at 400); fi
    if [[ "$mode" != repair ]]; then opts+=(--extra-bay); fi
    python3 "$W/tools/busy_fleet_probe.py" "$run/$mode.json" --ticks 400 --drain-ticks 1600 --impaired "${opts[@]}"
  done
  ;;
cost)
  mkdir "$run/reference"
  git archive b1f6b1a warehouse_dispatch_ws_20261104/src/warehouse_sim/warehouse_sim warehouse_dispatch_ws_20261104/tools/candidate_fleet_probe.py dispatch_core | tar -x -C "$run/reference"
  ref="$run/reference/warehouse_dispatch_ws_20261104"
  for n in 1 2 3 4; do
    sides=(base g5)
    if (( n % 2 == 0 )); then sides=(g5 base); fi
    for side in "${sides[@]}"; do
      p=$PYTHONPATH
      if [[ "$side" == base ]]; then p="$ref/src/warehouse_sim:$ref/tools:$run/reference:$p"; fi
      PYTHONPATH="$p" python3 -P "$W/tools/g5_cost.py" "$run/$side$n.json"
      if [[ "$side" == base ]]; then grep -q 'reference/warehouse_dispatch_ws' "$run/$side$n.json"; fi
    done
  done
  ;;
*) echo 'suite: faults, ros, scale, cost' >&2; exit 2;;
esac
