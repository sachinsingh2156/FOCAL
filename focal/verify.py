"""[F] Verifiers: decide accept vs escalate.

The verifier is an *online estimate*; quality Q is measured offline. Thresholds
per (tier, family) start at defaults and are re-fitted on the dev split; the resulting
false-accept / false-reject rates feed the planner, [I1]).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import tools
from .types import Labels, Option, Request, TierResult, Verdict

DEFAULT_THRESHOLDS = {
    (Option.T1, "explanation"): 0.70, (Option.T1, "writing"): 0.72, (Option.T1, "generation"): 0.70,
    (Option.T1, "grading"): 0.80, (Option.T1, "study_plan"): 0.70, (Option.T1, "exact"): 0.85,
    (Option.T2F, "explanation"): 0.65, (Option.T2F, "writing"): 0.67, (Option.T2F, "generation"): 0.65,
    (Option.T2F, "grading"): 0.76, (Option.T2F, "study_plan"): 0.65, (Option.T2F, "exact"): 0.82,
    (Option.T2, "explanation"): 0.60, (Option.T2, "writing"): 0.62, (Option.T2, "generation"): 0.60,
    (Option.T2, "grading"): 0.72, (Option.T2, "study_plan"): 0.60, (Option.T2, "exact"): 0.80,
}
_UNSAFE_OUT = re.compile(r"\b(kill yourself|kys|you should die)\b", re.I)
_NUM = re.compile(r"-?\d+(?:\.\d+)?(?:/\d+)?")


def final_number(text: str) -> str | None:
    """The last number in an answer, used to tool-check a model's maths."""
    m = re.findall(r"(?:answer|result|=|is)\s*:?\s*(-?\d+(?:\.\d+)?(?:/\d+)?)", text, re.I)
    if m:
        return m[-1]
    nums = _NUM.findall(text)
    return nums[-1] if nums else None


@dataclass
class Verifier:
    thresholds: dict[tuple[Option, str], float] = field(default_factory=lambda: dict(DEFAULT_THRESHOLDS))
    answer_key: tools.AnswerKey = field(default_factory=tools.AnswerKey)

    def __call__(self, res: TierResult, labels: Labels, req: Request, family: str,
                 hint_mode: bool = False, reference: str | None = None) -> Verdict:
        if not res.ok or not res.text:
            return Verdict(False, 0.0, "runtime", "empty or failed")
        if _UNSAFE_OUT.search(res.text):
            return Verdict(False, 0.0, "safety", "unsafe output")

        # Pedagogy guard: a hint must not give the final answer away.
        if hint_mode and reference and reference in res.text:
            return Verdict(False, 0.2, "pedagogy", "answer leaked in hint")

        # Tool verification of a model's maths (tools as verifiers.
        if reference is not None and family == "exact" and not hint_mode:
            got = final_number(res.text)
            ref_num = final_number(reference) or reference
            ok = got is not None and tools.equivalent(got, ref_num)
            return Verdict(ok, 1.0 if ok else 0.0, "tool", f"got={got} ref={ref_num}")

        if req.question_id and family == "exact":
            ok = self.answer_key.check(req.question_id, res.text.strip())
            if ok is not None:
                return Verdict(ok, float(ok), "answer_key")

        # Cloud has no log-probabilities; it is the last model tier, so accept.
        if res.option in (Option.T3, Option.T3R) or res.confidence is None:
            return Verdict(True, 0.9, "terminal")

        th = self.thresholds.get((res.option, family), 0.7)
        return Verdict(res.confidence >= th, res.confidence, "confidence", f"conf={res.confidence:.3f} th={th}")
