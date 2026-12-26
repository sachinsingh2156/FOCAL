#!/bin/zsh
# Cloud-model comparison: refit, rebuild the replay and rerun
# the steady and burst days with each cheaper cloud model in place of gemini-4-carbon.
# Usage: zsh scripts/variants_sim.sh haiku luna lite flash
set -e
cd "$(dirname "$0")/.."
PY=${PYTHON:-python}
S10=(0 1 2 3 4 5 6 7 8 9)
P=(focal oracle cloud_only tools_first edge_only privacy_gate learned_router learned_router_gate)
for v in "$@"; do
  export FOCAL_CLOUD=$v
  mkdir -p runs/variants/$v
  $PY scripts/fit_estimates.py > runs/variants/$v/fit.log 2>&1
  $PY scripts/build_replay.py --split dev test > runs/variants/$v/replay.log 2>&1
  $PY scripts/run_baselines.py --split test --scenario steady burst --seeds $S10 --only $P --out runs/variants/$v/baselines > runs/variants/$v/baselines.log 2>&1
done
