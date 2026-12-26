"""Tier runtimes.

- OllamaClient: T1 device and T2 edge models (local), with token log-probabilities for
  confidence and Ollama's own timings for time-to-first-token.
- CloudClient: T3/T3R via the Gemini API (google-genai SDK, gemini-4-carbon). Responses are cached on
  disk by (system, prompt, model, effort), so reruns and ablations cost nothing. Live calls
  need allow_spend=True; otherwise a cache miss raises CloudSpendBlocked.
- MockClient: deterministic stand-in for tests.
Only synthetic workload data may be sent to the cloud data rule).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx

from .config import load_dotenv
from .types import Option, TierResult

# FOCAL_OLLAMA: where Ollama runs; in Docker on a Mac, http://host.docker.internal:11434 (docker-compose.yml)
OLLAMA_URL = os.environ.get("FOCAL_OLLAMA", "http://localhost:11434").rstrip("/")


def _mean_prob(logprobs: list[dict[str, Any]] | None) -> float | None:
    if not logprobs:
        return None
    lps = [t["logprob"] for t in logprobs if "logprob" in t]
    if not lps:
        return None
    return math.exp(sum(lps) / len(lps))


@dataclass
class OllamaClient:
    model: str
    option: Option
    base_url: str = OLLAMA_URL
    num_ctx: int = 4096
    temperature: float = 0.2
    think_budget: int = 2048      # extra tokens for reasoning; 1024 left 3/40 answers empty in the pilot
    timeout_s: float = 300.0

    @property
    def reasoning(self) -> bool:
        # In this Ollama build qwen3 reasons even with think=false (into the answer text) and
        # ignores /no_think, so reasoning is kept on and separated into its own field.
        return self.model.startswith("qwen3")

    def __call__(self, system: str, user: str, max_tokens: int = 512,
                 on_token: Callable[[str, str], None] | None = None, think: bool | None = None) -> TierResult:
        """on_token(kind, delta), kind "text" or "think": stream the answer as it is written (the
        live dashboard). Timings, log-probabilities and the result are the same as without it.
        `think` is accepted for interface compatibility; qwen3 in this Ollama build reasons anyway."""
        n_pred = max_tokens + (self.think_budget if self.reasoning else 0)
        if on_token is not None:
            return self._stream(system, user, n_pred, on_token)
        body = {"model": self.model, "stream": False, "logprobs": True,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "options": {"num_predict": n_pred, "temperature": self.temperature, "num_ctx": self.num_ctx}}
        if self.reasoning:
            body["think"] = True
        t0 = time.perf_counter()
        try:
            r = httpx.post(f"{self.base_url}/api/chat", json=body, timeout=self.timeout_s)
            if r.status_code >= 400:
                # Keep Ollama's own message: e.g. "token repeat limit reached" is a model
                # failure (a repetition loop), not an infrastructure error.
                raise RuntimeError(f"ollama {r.status_code}: {r.text[:200]}")
            d = r.json()
        except Exception as e:  # network/model errors are runtime failures, not quality
            return TierResult(self.option, "", ok=False, total_ms=(time.perf_counter() - t0) * 1000,
                              served_model=self.model, meta={"error": str(e)[:200]})
        wall_ms = (time.perf_counter() - t0) * 1000
        ns = 1e6
        n_out = d.get("eval_count", 0) or 0
        per_tok = (d.get("eval_duration", 0) / max(1, n_out)) / ns
        load_ms = d.get("load_duration", 0) / ns
        prompt_ms = d.get("prompt_eval_duration", 0) / ns
        content = d["message"].get("content", "")
        thinking = d["message"].get("thinking", "") or ""
        # Visible first token comes after the reasoning. Ollama does not report the split,
        # so reasoning tokens are estimated from the character share.
        share = len(thinking) / max(1, len(thinking) + len(content))
        think_tok = int(round(n_out * share))
        lps = d.get("logprobs") or []
        answer_lps = lps[think_tok:] if think_tok < len(lps) else lps
        return TierResult(
            option=self.option, text=content.strip(),
            ttft_ms=load_ms + prompt_ms + per_tok * (think_tok + 1), total_ms=wall_ms,
            in_tokens=d.get("prompt_eval_count", 0) or 0, out_tokens=n_out,
            confidence=_mean_prob(answer_lps), served_model=self.model,
            ok=bool(content.strip()),
            meta={"load_ms": load_ms, "prompt_ms": prompt_ms, "eval_ms": d.get("eval_duration", 0) / ns,
                  "think_tokens": think_tok, "done_reason": d.get("done_reason"),
                  "busy_s": (prompt_ms + d.get("eval_duration", 0) / ns) / 1000})


    def _stream(self, system: str, user: str, n_pred: int, on_token: Callable[[str, str], None]) -> TierResult:
        body = {"model": self.model, "stream": True, "logprobs": True,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "options": {"num_predict": n_pred, "temperature": self.temperature, "num_ctx": self.num_ctx}}
        if self.reasoning:
            body["think"] = True
        t0 = time.perf_counter()
        content, thinking, lps, last, ttft = [], [], [], {}, None
        try:
            with httpx.stream("POST", f"{self.base_url}/api/chat", json=body, timeout=self.timeout_s) as r:
                if r.status_code >= 400:
                    raise RuntimeError(f"ollama {r.status_code}: {r.read()[:200]!r}")
                for line in r.iter_lines():
                    if not line:
                        continue
                    d = json.loads(line)
                    msg = d.get("message") or {}
                    if msg.get("thinking"):
                        thinking.append(msg["thinking"])
                        on_token("think", msg["thinking"])
                    if msg.get("content"):
                        if ttft is None:
                            ttft = (time.perf_counter() - t0) * 1000
                        content.append(msg["content"])
                        lps.extend(d.get("logprobs") or [])
                        on_token("text", msg["content"])
                    if d.get("done"):
                        last = d
        except Exception as e:  # noqa: BLE001
            return TierResult(self.option, "".join(content).strip(), ok=False, total_ms=(time.perf_counter() - t0) * 1000,
                              served_model=self.model, meta={"error": str(e)[:200]})
        wall_ms = (time.perf_counter() - t0) * 1000
        text = "".join(content).strip()
        ns = 1e6
        return TierResult(
            option=self.option, text=text, ttft_ms=ttft or wall_ms, total_ms=wall_ms,
            in_tokens=last.get("prompt_eval_count", 0) or 0, out_tokens=last.get("eval_count", 0) or 0,
            confidence=_mean_prob(lps), served_model=self.model, ok=bool(text),
            meta={"load_ms": last.get("load_duration", 0) / ns, "prompt_ms": last.get("prompt_eval_duration", 0) / ns,
                  "eval_ms": last.get("eval_duration", 0) / ns, "think_chars": len("".join(thinking)),
                  "done_reason": last.get("done_reason"), "streamed": True,
                  "busy_s": (last.get("prompt_eval_duration", 0) + last.get("eval_duration", 0)) / ns / 1000})


class CloudSpendBlocked(RuntimeError):
    pass


@dataclass
class CloudClient:
    """T3/T3R via the Google Gemini Interactions API (google-genai SDK), called directly.

    Field names were checked against google-genai 3.6.1: `client.interactions.create(model,
    input, system_instruction, generation_config={"thinking_level", "max_output_tokens"},
    stream=True)`, `step.delta` events with text deltas, and an `interaction.completed`
    event carrying `model` and `usage` (total_input/output/thought/cached_tokens).
    The key is read from `.env` (`GEMINI_API_KEY`) or the environment by `genai.Client()`;
    it is never logged.
    """
    model: str = "gemini-4-carbon"
    option: Option = Option.T3
    effort: str = "medium"              # Gemini thinking_level
    cache_dir: Path = Path("runs/cloud_cache")
    allow_spend: bool = False
    price_in: float = 4.0               # $ per MTok, from configs/costs.yaml
    price_out: float = 20.0             # includes thinking tokens (Gemini pricing page)
    price_cache_read: float = 0.2
    timeout_s: float = 120.0
    attempts: int = 1                   # no SDK retries: a 429 waits for Retry-After; FOCAL falls back instead
    _client: Any = field(default=None, repr=False)
    _init_lock: Any = field(default_factory=threading.Lock, repr=False)

    def _key(self, system: str, user: str, max_tokens: int) -> str:
        blob = json.dumps([self.model, self.effort, system, user, max_tokens], sort_keys=True)
        return hashlib.sha256(blob.encode()).hexdigest()

    def __call__(self, system: str, user: str, max_tokens: int = 2048,
                 on_token: Callable[[str, str], None] | None = None) -> TierResult:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        path = self.cache_dir / f"{self._key(system, user, max_tokens)}.json"
        if path.exists():
            rec = json.loads(path.read_text())
            if on_token is not None:
                for i in range(0, len(rec["text"]), 24):
                    on_token("text", rec["text"][i:i + 24])
            return self._result(rec, cached=True)
        if not self.allow_spend:
            raise CloudSpendBlocked("cloud cache miss and allow_spend=False")
        t0 = time.perf_counter()
        try:
            rec = self._live(system, user, max_tokens, on_token)
        except Exception as e:  # quota, network, server errors: a runtime failure, never cached
            return TierResult(self.option, "", ok=False, total_ms=(time.perf_counter() - t0) * 1000,
                              served_model=self.model, meta={"error": f"{type(e).__name__}: {str(e)[:200]}"})
        path.write_text(json.dumps(rec))
        return self._result(rec, cached=False)

    def _live(self, system: str, user: str, max_tokens: int,
              on_token: Callable[[str, str], None] | None = None) -> dict[str, Any]:
        from google import genai
        from google.genai import types as gtypes
        load_dotenv()
        with self._init_lock:     # one SDK client per CloudClient; a replaced client gets closed under other threads
            if self._client is None:
                # Fail fast: the SDK's default (5 attempts, up to 60 s apart) turned a quota error
                # into a silent multi-minute stall. FOCAL falls back on failure instead.
                self._client = genai.Client(http_options=gtypes.HttpOptions(
                    timeout=int(self.timeout_s * 1000),
                    retry_options=gtypes.HttpRetryOptions(attempts=self.attempts, max_delay=4.0)))
        t0 = time.perf_counter()
        ttft = None
        parts: list[str] = []
        served, usage, status = self.model, None, None
        stream = self._client.interactions.create(
            model=self.model, input=user, system_instruction=system, stream=True,
            generation_config={"thinking_level": self.effort, "max_output_tokens": max_tokens})
        for event in stream:
            et = getattr(event, "event_type", "")
            if et == "step.delta" and getattr(event.delta, "type", "") == "text":
                if ttft is None:
                    ttft = (time.perf_counter() - t0) * 1000
                parts.append(event.delta.text)
                if on_token is not None:
                    on_token("text", event.delta.text)
            elif et == "interaction.completed":
                it = event.interaction
                served = it.model or self.model
                usage = it.usage
                status = str(it.status)
        total = (time.perf_counter() - t0) * 1000
        u = usage

        def n(attr: str) -> int:
            return int(getattr(u, attr, 0) or 0) if u is not None else 0

        try:   # raw usage kept so the billing assumptions in cost() can be checked
            usage_raw = u.model_dump(exclude_none=True) if u is not None else None
        except Exception:
            usage_raw = str(u)
        return {"text": "".join(parts), "ttft_ms": ttft or total, "total_ms": total, "model": served,
                "status": status, "in": n("total_input_tokens"), "out": n("total_output_tokens"),
                "thought": n("total_thought_tokens"), "cache_read": n("total_cached_tokens"),
                "effort": self.effort, "provider": "gemini", "usage_raw": usage_raw}

    def cost(self, rec: dict[str, Any]) -> float:
        # Assumes total_input_tokens includes cached tokens and that thought tokens are billed
        # as output in addition to total_output_tokens. Both assumptions are checked against
        # the billing console in the 20-request pilot before any full run.
        cached = rec.get("cache_read", 0)
        return ((rec["in"] - cached) * self.price_in + cached * self.price_cache_read
                + (rec["out"] + rec.get("thought", 0)) * self.price_out) / 1e6

    def _result(self, rec: dict[str, Any], cached: bool) -> TierResult:
        ok = bool(rec["text"].strip()) and "fail" not in str(rec.get("status", "")).lower()
        return TierResult(self.option, rec["text"].strip(), ok=ok,
                          ttft_ms=rec["ttft_ms"], total_ms=rec["total_ms"], in_tokens=rec["in"],
                          out_tokens=rec["out"] + rec.get("thought", 0), confidence=None,
                          served_model=rec["model"], cloud_usd=self.cost(rec),
                          meta={"cached_response": cached, "served_by_other_model": rec["model"] != self.model,
                                "thought_tokens": rec.get("thought", 0), "effort": rec.get("effort")})


@dataclass
class OpenRouterClient(CloudClient):
    """T3/T3R through OpenRouter's OpenAI-compatible chat API (used for
    claude-haiku-5.5 and gpt-6-luna). Same cache, spending
    switch and result format as CloudClient. Streams, so time to first visible text is measured
    the same way (reasoning deltas do not count). Billed $ is OpenRouter's own `usage.cost` when
    returned, else tokens × the configured prices. The key is read from `.env`
    (`OPENROUTER_API_KEY`) and never logged. OpenRouter adds a routing hop, so its latency is a
    slight overestimate of calling the provider directly.
    """
    url: str = "https://openrouter.ai/api/v1/chat/completions"

    def _live(self, system: str, user: str, max_tokens: int,
              on_token: Callable[[str, str], None] | None = None) -> dict[str, Any]:
        load_dotenv()
        key = os.environ["OPENROUTER_API_KEY"]
        body = {"model": self.model, "stream": True, "max_tokens": max_tokens,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "reasoning": {"effort": self.effort}, "usage": {"include": True}}
        t0 = time.perf_counter()
        ttft, parts, usage, served, finish = None, [], None, self.model, None
        with httpx.stream("POST", self.url, json=body, timeout=self.timeout_s,
                          headers={"Authorization": f"Bearer {key}", "X-Title": "FOCAL research"}) as r:
            if r.status_code >= 400:
                raise RuntimeError(f"openrouter {r.status_code}: {r.read()[:200]!r}")
            for line in r.iter_lines():
                if not line.startswith("data: "):
                    continue
                data = line[6:].strip()
                if data == "[DONE]":
                    break
                try:
                    ev = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if ev.get("error"):
                    raise RuntimeError(f"openrouter error: {str(ev['error'])[:200]}")
                served = ev.get("model") or served
                for ch in ev.get("choices") or []:
                    txt = (ch.get("delta") or {}).get("content")
                    if txt:
                        if ttft is None:
                            ttft = (time.perf_counter() - t0) * 1000
                        parts.append(txt)
                        if on_token is not None:
                            on_token("text", txt)
                    finish = ch.get("finish_reason") or finish
                if ev.get("usage"):
                    usage = ev["usage"]
        total = (time.perf_counter() - t0) * 1000
        u = usage or {}
        out = int(u.get("completion_tokens") or 0)
        thought = int((u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
        cached = int((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
        # OpenAI-style completion_tokens already include reasoning tokens: keep "out" as the
        # visible part so cost() (out + thought) is not double counted.
        return {"text": "".join(parts), "ttft_ms": ttft or total, "total_ms": total,
                "model": self.model if served and served.split("/")[-1].startswith(self.model.split("/")[-1]) else served,
                "served_raw": served, "status": f"finish={finish}", "in": int(u.get("prompt_tokens") or 0),
                "out": max(0, out - thought), "thought": thought, "cache_read": cached, "effort": self.effort,
                "provider": "openrouter", "billed_usd": u.get("cost"), "usage_raw": u}

    def cost(self, rec: dict[str, Any]) -> float:
        if rec.get("billed_usd") is not None:
            return float(rec["billed_usd"])
        return super().cost(rec)


@dataclass
class MockClient:
    """Deterministic client for tests: `answer(system, user)` returns (text, confidence)."""
    option: Option
    answer: Callable[[str, str], tuple[str, float]]
    ttft_ms: float = 100.0
    total_ms: float = 500.0
    usd: float = 0.0
    calls: list[str] = field(default_factory=list)

    def __call__(self, system: str, user: str, max_tokens: int = 512,
                 on_token: Callable[[str, str], None] | None = None, think: bool | None = None) -> TierResult:
        self.calls.append(user)
        text, conf = self.answer(system, user)
        if on_token is not None:
            on_token("text", text)
        return TierResult(self.option, text, ttft_ms=self.ttft_ms, total_ms=self.total_ms,
                          in_tokens=len(user) // 4, out_tokens=len(text) // 4, confidence=conf,
                          served_model=f"mock-{self.option.value}", cloud_usd=self.usd,
                          meta={"busy_s": self.total_ms / 1000})
