#!/bin/zsh
# Every analysis that reads the simulator runs, in order (after scripts/rerun_all.sh).
set -e
cd "$(dirname "$0")/.."
PY=${PYTHON:-python}
$PY scripts/baselines_tables.py
$PY scripts/leakage.py --split test --scenario steady
$PY scripts/failsafe_eval.py
$PY scripts/equity.py
$PY scripts/costs_energy.py --run runs/baselines/test/steady
$PY scripts/costs_energy.py --run runs/baselines/test/burst
$PY scripts/rq1_tier_mix.py
$PY scripts/escalation_signals.py --split test
$PY scripts/latency_calibration.py > runs/sim/latency_calibration.txt
$PY scripts/audit_out_of_sample.py > runs/quality/audit_out_of_sample.txt
$PY scripts/label_agreement_unseen.py
echo "analyses done"
