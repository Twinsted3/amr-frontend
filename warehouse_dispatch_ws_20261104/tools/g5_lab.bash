#!/usr/bin/env bash
# Synthetic candidate server and four virtual peers. Always allocate fresh local storage.
set -e
repo=$(cd "$(dirname "$0")/../.." && pwd)
cd "$repo"
W=$repo/warehouse_dispatch_ws_20261104
source /opt/ros/kilted/setup.bash
export PYTHONPATH="$repo:$W/src/warehouse_sim:$W/vendor/networkx-3.4.2-py3-none-any.whl:$PYTHONPATH"
export ROS_DOMAIN_ID=91 ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST PYTHONHASHSEED=0
unset ROS_STATIC_PEERS ROS_DISCOVERY_SERVER ROS_LOCALHOST_ONLY
run=${1:-$(mktemp -d)}
mkdir -p "$run"
run=$(cd "$run" && pwd)
test -z "$(ls -A "$run")"
if ss -ltn | grep -Eq ':18497 '; then echo '18497 in use'; exit 1; fi
if [[ "$2" == "traffic" ]];then
  python3 "$W/tools/candidate_fleet_probe.py" "$run/scene" --traffic --prepare-only
elif [[ "$2" == "transfer" ]];then
  python3 "$W/tools/candidate_fleet_probe.py" "$run/scene" --rolling --prepare-only
else
  python3 "$W/tools/g5_scene.py" "$run/scene"
fi
echo "$run"
pids=()
cleanup(){
  kill -TERM "${pids[@]}" 2>/dev/null || true
  wait || true
}
trap cleanup EXIT
trap 'exit 0' INT TERM
for n in v_1 v_2 v_3 v_4; do
  python3 -m warehouse_sim.virtual_peer "$run/scene/profile.json" "$n" "$run/$n.db" >"$run/$n.log" 2>&1 &
  pids+=($!)
done
python3 -u console/app.py --mode field --candidate-fleet "$run/scene/profile.json" --db "$run/console.db" --port 18497 &
web=$!
pids+=("$web")
wait "$web"
