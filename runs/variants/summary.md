# Cloud-model comparison (test split)

## The cloud model alone (520 test cloud-eligible requests)

| Cloud model | P(good) of its answers | First text, median s | Done, median s | $ per call |
|---|---|---|---|---|
| gemini-4-carbon | 0.546 | 11.83 | 15.72 | 0.0161 |
| gemini-3.8-flash | 0.543 | 5.93 | 7.81 | 0.0029 |
| gemini-3.5-flash-lite | 0.575 | 3.37 | 5.07 | 0.0016 |
| claude-haiku-5.5 | 0.515 | 2.26 | 2.9 | 0.0003 |
| gpt-6-luna | 0.540 | 2.97 | 3.19 | 0.0001 |

## Steady day, 10 seeds: FOCAL and cloud-only with each cloud model

| Cloud model | FOCAL P(good) | FOCAL cloud $ | FOCAL SLA-I | FOCAL cloud share | Cloud-only P(good) | Cloud-only $ | Cloud-only SLA-I | Δ FOCAL − cloud-only | Δ FOCAL − tools-first | Δ FOCAL − learned router + gate |
|---|---|---|---|---|---|---|---|---|---|---|
| gemini-4-carbon | 0.584 | 1.48 | 0.762 | 0.162 | 0.522 | 10.64 | 0.000 | +0.055 [+0.031, +0.079] | +0.044 [+0.027, +0.061] | +0.113 [+0.088, +0.140] |
| gemini-3.8-flash | 0.588 | 0.24 | 0.763 | 0.162 | 0.518 | 2.00 | 0.003 | +0.063 [+0.039, +0.088] | +0.048 [+0.032, +0.065] | +0.111 [+0.085, +0.137] |
| gemini-3.5-flash-lite | 0.612 | 0.16 | 0.763 | 0.178 | 0.545 | 1.10 | 0.043 | +0.059 [+0.035, +0.083] | +0.072 [+0.053, +0.091] | +0.106 [+0.080, +0.132] |
| claude-haiku-5.5 | 0.565 | 0.04 | 0.784 | 0.241 | 0.496 | 0.20 | 0.591 | +0.063 [+0.039, +0.088] | +0.024 [+0.011, +0.038] | +0.105 [+0.079, +0.131] |
| gpt-6-luna | 0.577 | 0.02 | 0.764 | 0.288 | 0.517 | 0.08 | 0.151 | +0.054 [+0.031, +0.077] | +0.037 [+0.022, +0.052] | +0.106 [+0.080, +0.132] |

## Burst day, 10 seeds

| Cloud model | FOCAL P(good) | FOCAL burst SLA | Cloud-only P(good) | Cloud-only burst SLA | Δ FOCAL − cloud-only |
|---|---|---|---|---|---|
| gemini-4-carbon | 0.622 | 0.798 | 0.540 | 0 | +0.074 [+0.045, +0.103] |
| gemini-3.8-flash | 0.626 | 0.786 | 0.532 | 0.002 | +0.085 [+0.056, +0.115] |
| gemini-3.5-flash-lite | 0.645 | 0.785 | 0.556 | 0.055 | +0.080 [+0.051, +0.109] |
| claude-haiku-5.5 | 0.609 | 0.821 | 0.521 | 0.72 | +0.081 [+0.053, +0.110] |
| gpt-6-luna | 0.619 | 0.808 | 0.536 | 0.203 | +0.075 [+0.048, +0.104] |
