#!/usr/bin/env bash
# Run from repo root with an unused evidence directory and a local ROS domain.
set -e
repo=$PWD
w="$repo/warehouse_dispatch_ws_20261104"
out=${1:?empty evidence directory}
extra=()
if [[ ${2:-} == --gui-turns ]]; then
  extra=(--turns)
  export LIBGL_ALWAYS_SOFTWARE=1
elif [[ $# != 1 ]]; then
  echo "usage: bash $0 NEW_DIRECTORY [--gui-turns]"; exit 2
fi
mkdir -p "$out"
out=$(cd "$out" && pwd)
test -z "$(ls -A "$out")"
if ss -ltn | grep -Eq ':(8866|18505) '; then echo "test ports occupied";exit 1;fi
source /opt/ros/kilted/setup.bash
source "$w/scripts/env.sh"
echo "Run directory: $out"
if (( ${#extra[@]} )); then
  xdpyinfo >/dev/null || { echo 'Open a terminal on the Ubuntu desktop'; exit 1; }
fi
colcon --log-base "$out/build-log" build --base-paths "$w/src" --build-base "$out/build" --install-base "$out/install" > "$out/build.log" 2>&1
source "$out/install/setup.bash"
export PYTHONPATH="$repo:$w/src/warehouse_sim:$w/vendor/networkx-3.4.2-py3-none-any.whl:$PYTHONPATH"
export ROS_DOMAIN_ID=82 ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST GZ_IP=127.0.0.1 GZ_PARTITION="g4-$$"
unset ROS_STATIC_PEERS ROS_DISCOVERY_SERVER ROS_LOCALHOST_ONLY SIM_MAP_SWITCH_DIR
export SIM_AP13_SCENE="$out/scene.json" G4_SIM_STOP_FILE="$out/stop.request"
cd "$out"
python3 -m warehouse_sim.ap13_scene "$repo/runtime/inputs/default.smap" "$out" --ordinary-transport "${extra[@]}"
setsid ros2 launch warehouse_sim ap13_demo.launch.py robots:=1 gui:=false >launch.log 2>&1 & launch=$!
setsid ros2 run warehouse_sim dispatch_dashboard --ros-args -p robots:=1 >dashboard.log 2>&1 & dash=$!
python3 -u "$repo/console/app.py" --mode sim --port 18505 --gazebo-url http://127.0.0.1:8866 --db "$out/web.sqlite3" >web.log 2>&1 & web=$!
cleanup(){
  local run_status=$? failed=0 deadline pid status role
  trap - EXIT
  trap '' INT TERM
  if [[ -n ${gui:-} ]]; then kill -TERM -- "-$gui" 2>/dev/null || true; fi
  if [[ -n ${watcher:-} ]]; then kill -TERM "$watcher" 2>/dev/null || true; fi
  kill -TERM "$web" 2>/dev/null || true
  # Keep the ROS/Gazebo velocity subscriber up while the guard sends zero.
  # All application nodes share this run's private shutdown request.
  if ! (set -o noclobber; : > "$G4_SIM_STOP_FILE"); then failed=1; fi
  deadline=$((SECONDS + 5))
  until grep -Fq 'Stopped simulation node MotionGuard' launch.log &&
        grep -Fq 'Stopped simulation node RouteDispatcher' launch.log &&
        grep -Fq 'Stopped simulation node Dashboard' dashboard.log; do
    if (( SECONDS >= deadline )); then
      echo 'G4 did not confirm an orderly stop before bridge shutdown' >&2
      failed=1
      break
    fi
    sleep .1
  done
  kill -INT -- "-$launch" 2>/dev/null || true
  if kill -0 "$dash" 2>/dev/null; then kill -INT -- "-$dash" 2>/dev/null || true; fi

  # The launch parent may exit successfully even if a ROS child crashed.
  # Check the exit reports of the five application nodes and the dashboard.
  deadline=$((SECONDS + 12))
  while kill -0 "$launch" 2>/dev/null || kill -0 "$dash" 2>/dev/null || kill -0 "$web" 2>/dev/null; do
    if (( SECONDS >= deadline )); then
      echo 'Timeout stopping G4 simulation' >&2
      failed=1
      kill -TERM -- "-$launch" "-$dash" 2>/dev/null || true
      break
    fi
    sleep .1
  done
  for pid in "$launch" "$dash" "$web"; do
    if kill -0 "$pid" 2>/dev/null; then
      echo "Simulation process $pid still running" >&2
      failed=1
      continue
    fi
    status=0
    wait "$pid" || status=$?
    if (( status != 0 )) && ! (( pid == web && status == 143 )); then
      echo "Simulation process $pid exited $status" >&2
      failed=1
    fi
  done
  for role in MotionGuard RouteDispatcher SimActions FleetScheduler ChargeManager; do
    if ! grep -Fq "Stopped simulation node $role" launch.log; then
      echo "No clean shutdown for $role in launch.log" >&2
      failed=1
    fi
  done
  if ! grep -Fq 'Stopped simulation node Dashboard' dashboard.log; then
    echo 'No clean shutdown for Dashboard in dashboard.log' >&2
    failed=1
  fi
  if grep -Eq 'process has died|Traceback \(most recent call last\)|final zero velocity delivery not confirmed' launch.log dashboard.log; then
    echo 'Unexpected process or delivery failure, inspect launch.log and dashboard.log' >&2
    failed=1
  fi
  if (( run_status != 0 )); then exit "$run_status"; fi
  exit "$failed"
}
trap cleanup EXIT
trap 'exit 0' INT TERM
if (( ${#extra[@]} )); then
  sed 's|<camera_pose>.*</camera_pose>|<camera_pose>8.5 0.6 11.8 0 1.0 1.5707963</camera_pose>|' \
    "$w/src/warehouse_sim/config/warehouse_gui.config" > "$out/close.config"
  echo "DISPLAY=$DISPLAY GZ_PARTITION=$GZ_PARTITION software=$LIBGL_ALWAYS_SOFTWARE"
  echo "Waiting for Gazebo and ROS 2..."
  python3 -u "$w/tools/gazebo_workcell_observer.py" "$out/physical.json" --interactive >observer.log 2>&1 & watcher=$!
  until grep -q OBSERVING observer.log; do
    for pid in "$watcher" "$web" "$launch" "$dash"; do
      kill -0 "$pid" || { tail observer.log web.log dashboard.log launch.log; exit 1; }
    done
    sleep 1
  done
  # Attach after spawn. Early clients can miss the dynamically inserted model in VMware.
  timeout 20 gz model --list >models.log 2>&1
  grep -Eq ' - agv01$' models.log || { tail models.log; exit 1; }
  setsid gz sim -g --gui-config "$out/close.config" >gui.log 2>&1 & gui=$!
  sleep 3
  kill -0 "$gui" || { tail gui.log; exit 1; }
  echo "READY http://127.0.0.1:18505/tasks   AP13 -> AP_WORKCELL_DROP"
  wait "$watcher" || { tail observer.log; exit 1; }
  watcher=
  cat observer.log
  echo "Ctrl+C to end the session."
  wait "$web"
  exit
fi
python3 -u "$w/tools/gazebo_workcell_observer.py" "$out/physical.json" >observer.log 2>&1
sleep 5  # Let the CAS poll observe the same terminal state.
