#!/bin/zsh
# Repeat every calculation from the recorded model answers. No model, API key or internet is needed.
#   zsh reproduce.sh          everything, about 15-20 minutes on a recent desktop
#   zsh reproduce.sh quick    the normal and burst days only
# Use another Python with PYTHON=/path/to/python zsh reproduce.sh
set -e
cd "$(dirname "$0")"
export PYTHON=${PYTHON:-python}
S10=(0 1 2 3 4 5 6 7 8 9)
mkdir -p runs/logs
step() { echo "$(date +%H:%M:%S)  $1"; }

step "1/5 score the recorded answers, fit the estimates on the development part"
for s in dev test; do
  $PYTHON scripts/score.py --split $s
  $PYTHON scripts/score.py --split $s --cloud runs/cloud/$s.jsonl
  for v in flash lite haiku luna; do $PYTHON scripts/score.py --split $s --cloud runs/cloud_$v/$s.jsonl; done
done > runs/logs/score.log 2>&1
$PYTHON scripts/fit_estimates.py > runs/logs/fit.log 2>&1
$PYTHON scripts/build_replay.py --split dev test > runs/logs/replay.log 2>&1

if [[ $1 == quick ]]; then
  step "2/5 simulate the normal and burst days"
  $PYTHON scripts/run_baselines.py --split test --scenario steady --seeds $S10 --ablations > runs/logs/steady.log 2>&1 & a=$!
  $PYTHON scripts/run_baselines.py --split test --scenario burst --seeds $S10 --ablations > runs/logs/burst.log 2>&1 & b=$!
  wait $a; wait $b
else
  step "2/5 simulate all school days"
  zsh scripts/rerun_all.sh > runs/logs/simulate.log 2>&1
  step "3/5 other cloud models, and one simulator setting at a time"
  rm -f runs/sensitivity/raw/*.json runs/sensitivity/raw/*.txt
  zsh scripts/variants_sim.sh flash haiku lite luna > runs/logs/variants.log 2>&1 & a=$!
  $PYTHON scripts/sensitivity.py --jobs 4 > runs/logs/sensitivity.log 2>&1 & b=$!
  wait $a; wait $b
  $PYTHON scripts/variants_summary.py > runs/logs/variants_summary.log 2>&1
  step "4/5 privacy, outages, access and cost analyses"
  zsh scripts/analyses_all.sh > runs/logs/analyses.log 2>&1
  $PYTHON scripts/pii_compare.py score > runs/logs/pii.log 2>&1
fi

step "5/5 comparisons"
$PYTHON scripts/compare_shared.py steady > runs/logs/compare_shared.log 2>&1
$PYTHON scripts/compare_ablations.py > runs/logs/compare_ablations.log 2>&1
$PYTHON scripts/compare_models.py > runs/logs/compare_models.log 2>&1
$PYTHON scripts/show_results.py --check
