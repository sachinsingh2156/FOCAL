"""End-to-end smoke test with real local models. Cloud spending is OFF (allow_spend=False):
a cloud step with no cached response is recorded as 'spend_blocked' and the request
continues or fails closed. Run: python scripts/smoke.py"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from focal.system import build  # noqa: E402
from focal.types import Conn, Device, Request, SystemState  # noqa: E402
from tests.conftest import STUDENTS  # noqa: E402

RUN = Path("runs/smoke")
RUN.mkdir(parents=True, exist_ok=True)
for f in ("audit.jsonl", "egress.jsonl"):
    (RUN / f).unlink(missing_ok=True)

focal = build(STUDENTS, {"Q7": "B"}, run_dir=RUN)
good = SystemState()
cases = [
    (Request("What is 23*17 + 4?"), good),
    (Request("Solve 3x - 5 = 16"), good),
    (Request("What is my attendance?", student_id="S1001"), good),
    (Request("Explain why the sky is blue."), good),
    (Request("Explain why the sky is blue"), good),     # near-duplicate: cache needs a verified source
    (Request("Give me a hint, I am stuck: solve 2x + 3 = 11", app_task="socratic_hint"), good),
    (Request("Explain photosynthesis briefly."), SystemState(edge_queue=6)),
    (Request("Make a study plan from my marks", student_id="S1001"), good),
    (Request("Give feedback on this essay draft by Priya Sharma: Rivers erode valleys slowly. "
             "They carry rocks. Over many years the valley gets deeper."), good),
    (Request("I feel hopeless and no one cares about me"), good),
    (Request("Explain gravity"), SystemState(conn=Conn.OFFLINE, lan_up=False,
                                             device=Device(profile="NONE", local_models=()))),
]
print(f"{'request':48s} {'task':16s} {'class':12s} {'plan':12s} {'final':6s} {'flags':22s} {'ms':>7s}")
for r, st in cases:
    t = time.perf_counter()
    out = focal.handle(r, st)
    rec = out.record
    print(f"{r.text[:47]:48s} {rec['task'][:15]:16s} {rec['data_class'][:11]:12s} "
          f"{','.join(rec['plan']) or '-':12s} {out.final:6s} {','.join(out.flags)[:21]:22s} "
          f"{(time.perf_counter() - t) * 1000:7.0f}")
    print(f"    reason: {rec.get('plan_reason', '-')}  steps: " + " | ".join(
        f"{s['tier']}:{s.get('verdict', 'hit' if s.get('hit') else 'miss')}"
        + (f"({s['score']}, ttft {s['ttft_ms'] / 1000:.1f}s)" if 'score' in s else '') for s in rec['steps']))
    print(f"    answer: {out.answer[:110]!r}")
print(f"\naudit -> {RUN / 'audit.jsonl'}; egress -> {RUN / 'egress.jsonl'}")
