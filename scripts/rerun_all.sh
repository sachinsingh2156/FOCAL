#!/bin/zsh
# Regenerate every simulator result with the sourced configuration.
# 10 seeds everywhere since the template-disjoint re-split (scripts/resplit.py, 8 Dec 2026).
# Three groups run in parallel; logs in runs/rerun_*.log.
set -e
cd "$(dirname "$0")/.."
PY=${PYTHON:-python}
S10=(0 1 2 3 4 5 6 7 8 9)

headline() {
  $PY scripts/simulate.py --split dev --scenario steady burst --seeds $S10
  $PY scripts/simulate.py --split test --scenario steady burst --seeds $S10
  $PY scripts/run_baselines.py --split test --scenario steady burst exam_week --seeds $S10 --ablations
  $PY scripts/run_baselines.py --split test --scenario steady burst --slots 4 --seeds $S10 --ablations   # what-if: batching server
  $PY scripts/run_baselines.py --split test --scenario burst --slots 1 --seeds $S10 --ablations
  $PY scripts/run_baselines.py --split test --scenario burst --edge edge_cpu --slots 2 --seeds $S10 --ablations
}

rq2() {
  local P=(focal abl_no_defer tools_first cloud_only edge_only privacy_gate edurouter_gate conf_cascade_gate consroute_gate fairtutor_gate learned_router_gate routellm_gate frugalgpt_gate)
  for f in edge_outage cloud_outage wan_outage compound; do
    $PY scripts/run_baselines.py --split test --scenario steady --faults $f --seeds $S10 --ablations --only $P
  done
  for p in 0.05 0.1 0.2; do
    $PY scripts/run_baselines.py --split test --scenario steady --label_noise $p --seeds $S10 --only focal privacy_gate edurouter_gate conf_cascade_gate consroute_gate fairtutor_gate learned_router_gate routellm_gate frugalgpt_gate tools_first
  done
}

rq3() {
  local S=($S10)
  local P=(focal abl_no_cache abl_no_defer tools_first device_only edge_only cloud_only privacy_gate focal_equity focal_equity_audit1)
  for pop in connected_school low_connectivity very_low_connectivity; do
    $PY scripts/run_baselines.py --split test --scenario steady --population $pop --seeds $S --ablations --only $P
    $PY scripts/run_baselines.py --split test --scenario steady --population $pop --seeds $S --no_packs --only focal
    $PY scripts/run_baselines.py --split test --scenario steady --population $pop --seeds $S --outages stress --ablations --only focal abl_no_cache abl_no_defer
  done
  for c in 0.25 1.0; do
    $PY scripts/run_baselines.py --split test --scenario steady --population low_connectivity --seeds $S --pack_coverage $c --only focal
  done
}

headline > runs/rerun_headline.log 2>&1 &
rq2 > runs/rerun_rq2.log 2>&1 &
rq3 > runs/rerun_rq3.log 2>&1 &
wait
echo "all done"
