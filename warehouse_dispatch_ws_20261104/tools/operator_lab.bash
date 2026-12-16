#!/usr/bin/env bash
# Launch existing isolated services only. No automatic task submission.
set -e
cd "$(dirname "$0")/../.."
W="$PWD/warehouse_dispatch_ws_20261104"
export PYTHONPATH="$PWD:$W/src/warehouse_sim:$W/vendor/networkx-3.4.2-py3-none-any.whl${PYTHONPATH:+:$PYTHONPATH}"
run=$(mktemp -d)
echo "$run"
case "${1:-}" in
  gazebo) exec bash "$W/tools/g4_gazebo.bash" "$run/gz" --gui-turns ;;
  stations) exec bash "$W/tools/g4_lab.bash" "$run/stations" ;;
  traffic|transfer|map) exec bash "$W/tools/g5_lab.bash" "$run/$1" "$1" ;;
  field) exec python3 console/app.py --mode field --field-warehouse WH-A --db "$run/field.db" --port 18401 ;;
  sim) port=18402; args=() ;;
  editor) port=18504; args=(--workcell-demo "$W/tools/resources/workcell.json") ;;
  hundred) port=18506; args=(--shared-vehicles 100) ;;
  *) echo "Usage: bash $0 {gazebo|stations|traffic|transfer|map|field|sim|editor|hundred}"; exit 2 ;;
esac
exec python3 console/app.py --mode sim --lightweight --db "$run/web.db" --port "$port" "${args[@]}"
