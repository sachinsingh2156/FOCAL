"""Router spans are found in the request text; the egress guard must apply them where the request sits
in the prompt when school-tool data comes first."""
from focal.egress import redact, spans_in
from focal.prompts import user_prompt


def test_spans_shift_past_tool_context():
    text = "Write a report-card comment for Mei Reddy (S1022)."
    spans = [(text.index("Mei Reddy"), text.index("Mei Reddy") + 9, "PERSON"),
             (text.index("S1022"), text.index("S1022") + 5, "STUDENT_ID")]
    prompt = user_prompt(text, "Marks: maths 96, science 37\nAttendance: 72/100 days (72.0%)")
    red = redact(prompt, spans_in(prompt, text, spans)).text
    assert "Mei Reddy" not in red and "S1022" not in red and "[PERSON_1]" in red


def test_spans_unchanged_without_context():
    text = "My name is Sofia Kapoor."
    spans = [(11, 23, "PERSON")]
    assert spans_in(text, text, spans) == spans
