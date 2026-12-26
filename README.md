# FOCAL: Feasibility-first Orchestration for Classroom AI Load

FOCAL decides who should answer each AI request in a school: an exact tool, a small model on the
student's device, a larger model on the school's own server, a cloud model, or a member of staff.
It applies the school's rules first, then quality and time, and cost last.

This repository holds the code, the synthetic requests and the recorded model answers, so that
anyone can repeat the results. **All students, names and records are invented.**

> This is a research prototype. It has been tested only with synthetic requests and simulated
> school days. Do not use it with real students before independent safety and privacy testing.

## Repeat the results

No API key, internet connection or language model is needed: the simulator replays recorded answers.
You need Python 3.13 and zsh.

```bash
python3.13 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

python -m pytest -q              # the tests
python scripts/show_results.py   # the results as recorded
zsh reproduce.sh                 # calculate everything again and compare
```

`reproduce.sh` scores the recorded answers, fits the estimates on the development requests, runs all
simulated days and analyses, and compares the outcome with `results_expected.json`. It takes about
RUNTIME on an Apple M4 Pro. `zsh reproduce.sh quick` repeats only the normal and burst days. Logs are in `runs/logs`.

## Main results

Normal school day, 702 test requests, mean of 10 simulated days:

| Method | P(good) | Cloud $/day | Interactive answers on time | Requests sent to a forbidden place |
|---|---|---|---|---|
| **FOCAL** | **0.584** | **1.48** | **76%** | **0** by its own labels, 2 by the true labels |
| Tools first, no cloud | 0.540 | 0.00 | 72% | 0 |
| Trained router with FOCAL's policy | 0.471 | 5.05 | 21% | 0 by its own labels, 2 by the true labels |
| Cloud only | 0.529 | 10.64 | 0% | 324 |

P(good) is the estimated chance that a person would find an answer good enough. Without the requests
that need school data, FOCAL and the cloud model are about equal on measured answers (0.586 and 0.590).
`python scripts/show_results.py` prints every method.

## What is where

| Path | Contents |
|---|---|
| `focal/` | The system: understanding (`understand.py`), school policy (`policy.py`), planner (`planner.py`), tools (`tools.py`), models (`tiers.py`), privacy guard (`egress.py`), checks (`verify.py`), the whole pipeline (`orchestrator.py`) |
| `focal/sim.py`, `focal/baselines.py`, `focal/learned.py` | The school-day simulator and the methods compared |
| `focal/dashboard/` | The chat app |
| `configs/` | School policy, costs, simulator settings, fitted estimates |
| `data/workload/` | Synthetic requests: `dev.jsonl` (373), `test.jsonl` (702), `adversarial_holdout.jsonl` (40 difficult privacy requests), invented students and answer key |
| `scripts/` | One script for each step or analysis |
| `runs/` | Recorded answers and results |
| `tests/` | Automatic tests |

| Question | Script | Result |
|---|---|---|
| Who answers, and how well? | `run_baselines.py`, `compare_shared.py`, `compare_ablations.py`, `rq1_tier_mix.py` | `runs/baselines`, `runs/extra_*.json`, `runs/rq1` |
| Other cloud models | `variants_sim.sh`, `variants_summary.py` | `runs/variants/summary.md` |
| Can students be identified? | `leakage.py`, `records_quality.py` | `runs/leakage` |
| Finding personal data, against Presidio and GLiNER | `pii_compare.py` | `runs/pii_compare/summary.txt` |
| Outages, label errors, weak connections | `run_baselines.py --faults / --label_noise / --population`, `equity.py` | `runs/baselines`, `runs/equity` |
| Simulator settings | `sensitivity.py` | `runs/sensitivity/summary.txt` |
| Does the automatic judge agree with a person? | `audit_agreement.py`, `audit_out_of_sample.py` | `runs/quality` |

## Collect new model answers (optional)

This replaces the recorded answers, so results will differ. Local models run in
[Ollama](https://ollama.com): `qwen2.5:1.5b`, `qwen2.5:3b`, `gemma3:12b`, `qwen3:30b-a3b`, and the judges
`phi4` and `llama3.1:8b`. We used a computer with 64 GB of memory.

```bash
python scripts/measure.py --help      # local answers
python scripts/cloud_pass.py --help   # cloud answers: costs money, needs a key in .env
python scripts/judge.py --help        # judge the answers
zsh reproduce.sh
```

Copy `.env.example` to `.env` for the keys. Git ignores `.env`; never commit it.
To detect personal data again with the other tools, install Presidio and GLiNER in a separate
environment and follow the steps at the top of `scripts/pii_compare.py`.

## Chat app (optional)

With Ollama running and the local models above installed:

```bash
python -m focal.dashboard.server --host 127.0.0.1 --port 8765
```

Open <http://localhost:8765>. The cloud is off until a user turns it on, and it needs `OPENROUTER_API_KEY`.
Messages that show distress go to a staff page at `/staff`; its password is created in
`runs/dashboard/staff_password.txt` on the first start. `docker compose up -d --build` also works.
The page loads its drawing and maths libraries from jsDelivr.

An answer that fails its final check is withheld in the app. The recorded results use the simulator, where such
an answer is returned and marked as unverified.

## Limits

- All requests are synthetic and in English, and the school days are simulated.
- Quality comes from an automatic judge that one person checked on 160 answers; agreement was moderate.
- The methods named after published systems are our own versions of their routing ideas.
- The scanner's rules were improved after misses on development requests, and one rule (names written as
  "S. Kaya") after a miss in the test requests. The 40 difficult requests were frozen first and never used for this;
  there FOCAL protected 14 of 29 requests with personal data.

## Licence

The code and the synthetic data are under the [MIT licence](LICENSE). The recorded answers in `runs/` were written by
third-party models (Gemini, Claude, GPT, Gemma, Llama, Phi and Qwen); their providers' terms may also apply to that text.
