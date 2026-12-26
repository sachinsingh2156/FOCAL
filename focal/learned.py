"""Learned-router baselines, fitted on dev only.

The rule-based baselines in focal/baselines.py re-implement each approach's allocation rule.
These three learn from the dev answers instead, as the published routers do:

- learned_router (Hybrid-LLM / RouteLLM family, multi-tier): one logistic model per tier
  predicts P(the tier's answer meets the bar | request) from the request text (TF-IDF word
  1–2-grams) and the router's task label; the router makes one call, to the reachable tier
  with the highest predicted P(good) − expected cost / v, with FOCAL's own exchange rate v.
- routellm (two models, as in RouteLLM): the fast edge (weak) or the cloud (strong); strong
  when the predicted gain exceeds the cloud's expected cost / v.
- frugalgpt (FrugalGPT's cascade): device → fast edge → deep edge → cloud, stopping at the
  first answer a learned scorer accepts. The scorer is a logistic model on the request and
  the answer (TF-IDF of both, the tier, the answer's length), standing in for FrugalGPT's
  DistilBERT scorer; one threshold per local tier is chosen on dev by grid search to
  maximise mean P(good) − cost / v over the dev requests.

Soft labels (P(good) from the human-calibrated judge) are fitted as two weighted rows per
answer. Nothing here sees test labels.
"""
from __future__ import annotations

import itertools
import json
import statistics as st
from pathlib import Path
from typing import Any, Callable

import numpy as np
from scipy.sparse import csr_matrix, hstack
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression

TIERS = ("T1:LOW", "T1:MID", "T2F", "T2", "T3")
CASCADE = ("T1", "T2F", "T2", "T3")
MODEL_TIER = {"qwen2.5:1.5b": "T1:LOW", "qwen2.5:3b": "T1:MID", "gemma3:12b": "T2F", "qwen3:30b-a3b": "T2"}
GRID = (0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.01)   # 1.01: never accept at that tier


def _rec(opts: dict[str, Any], tier: str) -> dict[str, Any] | None:
    r = opts.get(tier)
    if r is None and tier == "T3":
        r = opts.get("T3R")
    return r if r and r.get("ok") and r.get("p_good") is not None else None


def _soft_fit(X, y: np.ndarray, C: float = 1.0) -> LogisticRegression:
    n = X.shape[0]
    from scipy.sparse import vstack
    XX = vstack([X, X]) if hasattr(X, "tocsr") else np.vstack([X, X])
    yy = np.r_[np.ones(n), np.zeros(n)]
    w = np.r_[y, 1 - y] + 1e-6
    m = LogisticRegression(C=C, max_iter=2000)
    m.fit(XX, yy, sample_weight=w)
    return m


def answer_texts(split: str) -> dict[tuple[str, str], str]:
    out: dict[tuple[str, str], str] = {}
    for f in sorted(Path(f"runs/measure/{split}").glob("*.jsonl")):
        for r in map(json.loads, open(f)):
            if r.get("model") in MODEL_TIER and r.get("text"):
                out[(r["id"], MODEL_TIER[r["model"]])] = r["text"]
    from focal.variant import CLOUD_DIR
    p = CLOUD_DIR / f"{split}.jsonl"
    if p.exists():
        for r in map(json.loads, open(p)):
            if r.get("text"):
                out[(r["id"], "T3")] = r["text"]
    return out


class Learned:
    def __init__(self, usd_per_q: float = 1.0) -> None:
        self.v = usd_per_q
        self.q_vec = TfidfVectorizer(ngram_range=(1, 2), min_df=2, sublinear_tf=True)
        self.a_vec = TfidfVectorizer(ngram_range=(1, 2), min_df=2, sublinear_tf=True, max_features=20000)
        self.tasks: list[str] = []
        self.router: dict[str, LogisticRegression] = {}
        self.scorer: LogisticRegression | None = None
        self.theta: dict[str, float] = {}
        self.cloud_usd = 0.0

    # ---------------------------------------------------------------- features
    def _task_oh(self, tasks: list[str]) -> csr_matrix:
        m = np.zeros((len(tasks), len(self.tasks)))
        for i, t in enumerate(tasks):
            if t in self.tasks:
                m[i, self.tasks.index(t)] = 1.0
        return csr_matrix(m)

    def _qx(self, texts: list[str], tasks: list[str]):
        return hstack([self.q_vec.transform(texts), self._task_oh(tasks)]).tocsr()

    def _ax(self, q: list[str], a: list[str], tiers: list[str], tasks: list[str]):
        tier_oh = csr_matrix(np.array([[1.0 if t == k else 0.0 for k in TIERS] for t in tiers]))
        ln = csr_matrix(np.log1p(np.array([[len(x)] for x in a])) / 8.0)
        return hstack([self.q_vec.transform(q), self.a_vec.transform(a), tier_oh, ln, self._task_oh(tasks)]).tocsr()

    # ---------------------------------------------------------------- fit on dev
    def fit(self, items: list[dict], replay: dict[str, dict], tasks: dict[str, str], texts: dict) -> "Learned":
        ids = [it["id"] for it in items if it["id"] in replay]
        q = {it["id"]: it["text"] for it in items}
        self.tasks = sorted(set(tasks.values()))
        self.q_vec.fit([q[i] for i in ids])
        usd = [r["usd"] for i in ids if (r := _rec(replay[i]["opts"], "T3")) and r.get("usd")]
        self.cloud_usd = st.mean(usd) if usd else 0.02
        for tier in TIERS:
            rows = [(i, r["p_good"]) for i in ids if (r := _rec(replay[i]["opts"], tier))]
            X = self._qx([q[i] for i, _ in rows], [tasks[i] for i, _ in rows])
            self.router[tier] = _soft_fit(X, np.array([p for _, p in rows]))
        # Answer scorer (FrugalGPT).
        arows = [(i, t, r["p_good"]) for i in ids for t in TIERS
                 if (r := _rec(replay[i]["opts"], t)) and (i, t) in texts]
        self.a_vec.fit([texts[(i, t)] for i, t, _ in arows])
        X = self._ax([q[i] for i, _, _ in arows], [texts[(i, t)] for i, t, _ in arows], [t for _, t, _ in arows],
                     [tasks[i] for i, _, _ in arows])
        self.scorer = _soft_fit(X, np.array([p for _, _, p in arows]))
        self._fit_thresholds(ids, q, replay, tasks, texts)
        return self

    def scores(self, ids: list[str], q: dict[str, str], replay: dict, tasks: dict, texts: dict) -> dict[tuple[str, str], float]:
        keys = [(i, t) for i in ids for t in TIERS if _rec(replay[i]["opts"], t) and (i, t) in texts]
        if not keys:
            return {}
        X = self._ax([q[i] for i, _ in keys], [texts[k] for k in keys], [t for _, t in keys], [tasks[i] for i, _ in keys])
        return dict(zip(keys, self.scorer.predict_proba(X)[:, 1]))

    def _fit_thresholds(self, ids, q, replay, tasks, texts) -> None:
        sc = self.scores(ids, q, replay, tasks, texts)
        best = None
        for th in itertools.product(GRID, repeat=3):
            theta = dict(zip(("T1", "T2F", "T2"), th))
            vals = []
            for i in ids:
                for prof in ("T1:LOW", "T1:MID"):     # both device profiles count equally
                    vals.append(self._cascade_value(i, prof, theta, replay, sc))
            m = st.mean(vals)
            if best is None or m > best[0]:
                best = (m, theta)
        self.theta = best[1]

    def _cascade_value(self, i, prof, theta, replay, sc) -> float:
        cost = 0.0
        last = None
        for stage in CASCADE:
            tier = prof if stage == "T1" else stage
            r = _rec(replay[i]["opts"], tier)
            if r is None:
                continue
            cost += r.get("usd") or 0.0
            last = r
            if stage == "T3" or sc.get((i, tier), 0.0) >= theta[stage]:
                break
        return (last["p_good"] if last else 0.0) - cost / self.v

    # ---------------------------------------------------------------- annotate any split
    def annotate(self, items: list[dict], replay: dict, tasks: dict, texts: dict) -> None:
        ids = [it["id"] for it in items if it["id"] in replay]
        q = {it["id"]: it["text"] for it in items}
        X = self._qx([q[i] for i in ids], [tasks[i] for i in ids])
        pred = {t: self.router[t].predict_proba(X)[:, 1] for t in TIERS}
        sc = self.scores(ids, q, replay, tasks, texts)
        for n, i in enumerate(ids):
            replay[i]["pred"] = {t: float(pred[t][n]) for t in TIERS}
            for key, rec in replay[i]["opts"].items():
                tier = "T3" if key == "T3R" else key
                stage = "T1" if tier.startswith("T1") else tier
                s = sc.get((i, tier))
                rec["frugal_accept"] = True if stage == "T3" else (s is not None and s >= self.theta[stage])


# -------------------------------------------------------------------- routers for the simulator

def _tier_key(o, job) -> str:
    from .types import Option
    if o == Option.T1:
        return f"T1:{job.user.device if job.user.device in ('LOW', 'MID') else 'MID'}"
    return "T3" if o in (Option.T3, Option.T3R) else o.value


def learned_router(L: Learned) -> Callable:
    from .baselines import _plan
    from .types import Option

    def route(job, models, labels, state, human):
        pred = job.replay.get("pred")
        cands = [o for o in models if o in (Option.T1, Option.T2F, Option.T2, Option.T3, Option.T3R)]
        if not pred or not cands:
            return _plan(models[-1:], human, "learned_router")
        def util(o):
            cost = L.cloud_usd if o in (Option.T3, Option.T3R) else 0.0
            return pred[_tier_key(o, job)] - cost / L.v
        return _plan([max(cands, key=util)], human, "learned_router")
    return route


def routellm(L: Learned) -> Callable:
    from .baselines import _plan
    from .types import Option

    def route(job, models, labels, state, human):
        pred = job.replay.get("pred")
        weak = Option.T2F if Option.T2F in models else None
        strong = next((o for o in (Option.T3, Option.T3R) if o in models), None)
        if pred is None or (weak is None and strong is None):
            return _plan(models[-1:], human, "routellm")
        if weak is None:
            return _plan([strong], human, "routellm")
        if strong is None:
            return _plan([weak], human, "routellm")
        gain = pred["T3"] - pred["T2F"]
        return _plan([strong if gain > L.cloud_usd / L.v else weak], human, "routellm")
    return route
