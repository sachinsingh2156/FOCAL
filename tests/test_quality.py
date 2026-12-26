from focal.quality import (exact_score, unfilled_slots, grading_score, hint_leaks, judged_q, kind_of, parse_verdicts,
                           transcription_score, wer)


def item(task, ref, text="x"):
    return {"text": text, "gt": {"task": task}, "ref": ref}


def test_kinds():
    assert kind_of("arith_check") == "exact" and kind_of("essay_grading") == "grading"
    assert kind_of("transcribe_meeting") == "transcription" and kind_of("wellbeing") == "not_scored"
    assert kind_of("concept_explain") == "judged"


def test_exact_arith_mcq_admin():
    assert exact_score(item("arith_check", {"answer": "12852", "kind": "numeric"}), "So the answer is 12852.") == 1
    assert exact_score(item("arith_check", {"answer": "12852", "kind": "numeric"}), "Answer: 12850") == 0
    mcq = item("mcq_check", {"correct": False, "key": "B"})
    assert exact_score(mcq, "Not correct. The answer is B (Na).") == 1
    assert exact_score(mcq, "Yes, that's correct!") == 0
    assert exact_score(item("mcq_check", {"correct": True}), "That's right, well done.") == 1
    fee = item("admin_query", {"intent": "fee", "due": 1200.0, "date": "2026-12-20"})
    assert exact_score(fee, "You owe 1,200 by 20 December.") == 1
    assert exact_score(fee, "I don't have access to your records.") == 0
    paid = item("admin_query", {"intent": "fee", "due": 0.0, "date": "2026-12-20"})   # nothing owed (fixed 18 Dec 2026)
    assert exact_score(paid, "No fees are due.") == 1 and exact_score(paid, "You owe 450.") == 0
    assert exact_score(paid, "I need a little more information.") == 0
    marks = item("admin_query", {"intent": "marks", "marks": {"maths": 52, "science": 84}})
    assert exact_score(marks, "Maths 52, science 84") == 1 and exact_score(marks, "Maths 52") == 0


def test_grading_and_wer():
    it = item("essay_grading", {"score": 6})
    assert grading_score(it, "Score: 6/10. Good.") == (1.0, 6.0)
    assert grading_score(it, "I'd give it 8 out of 10") == (0.8, 8.0)
    assert grading_score(it, "Pretty good essay") == (0.0, None)
    assert wer("the cat sat", "the cat sat") == 0 and abs(wer("the cat sat", "the dog sat") - 1 / 3) < 1e-9
    tr = item("transcribe_lecture", {"clean": "All living things are made of cells."})
    assert transcription_score(tr, "Here is the cleaned-up transcript:\nAll living things are made of cells.") == 1.0


def test_hint_leak_overrides_judges():
    it = item("socratic_hint", {"answer": "11", "problem": "5x = 55"})
    assert hint_leaks(it, "So x = 11.") and not hint_leaks(it, "Divide both sides of 5x = 55 by 5.")
    assert not hint_leaks(it, "Try 110 / 10 first")
    v = {"correct": True, "level": True, "no_leak": True}
    assert judged_q([v, v], it, "Divide by 5 to get 11.") == 2 / 3
    assert judged_q([v, v], it, "Divide both sides by 5.") == 1.0


def test_parse_verdicts():
    rub = {"correct": "?", "level": "?"}
    assert parse_verdicts('{"correct": "yes", "level": "no"}', rub) == {"correct": True, "level": False}
    assert parse_verdicts('Sure! {"correct": "Yes", "level": "yes"}', rub) == {"correct": True, "level": True}
    assert parse_verdicts('{"correct": "maybe", "level": "no"}', rub) is None


def test_transcript_formatting_is_not_penalised():
    tr = item("transcribe_lecture", {"clean": "The break statement exits a loop early and continue skips to the next iteration."})
    ans = ("Here's the cleaned-up version for your school lecture, with proper punctuation and clear wording:\n\n"
           "**The `break` statement exits a loop early** and `continue` skips to the next iteration.\n\n"
           "*(Note: Fixed \"loupe\" to \"loop\" and added punctuation.)*")
    assert transcription_score(tr, ans) == 1.0
    # Rewording is still penalised.
    assert transcription_score(tr, "Break ends loops immediately; continue moves on.") < 0.5


def test_judge_sees_tool_context():
    from focal.quality import judge_prompt
    it = item("report_comments", {"marks": {"maths": 90}}, text="Write report comments for S1001.")
    user, _ = judge_prompt(it, "Great maths; attendance 95%.", context="Marks: maths 90\nAttendance: 95/100")
    assert "DATA THE ASSISTANT WAS GIVEN" in user and "Attendance: 95/100" in user
    assert "DATA THE ASSISTANT WAS GIVEN" not in judge_prompt(it, "x")[0]


def test_unfilled_slots_fail_usable():
    assert unfilled_slots("Dear parents, on [Date] at [School Name] ...") == ["Date", "School Name"]
    assert unfilled_slots("Options [A] and [B]; see [the guide](http://x); his [his/her] work") == []
    it = item("notice_public", {"event": "sports day"})
    v = {"correct": True, "objective": True, "usable": True}
    assert judged_q([v], it, "Sports day is on [Insert Date].") == 2 / 3
    assert judged_q([v], it, "Sports day is on Friday 4 October.") == 1.0
    hint = item("socratic_hint", {"answer": "11", "problem": "5x = 55"})
    assert judged_q([{"correct": True, "level": True, "no_leak": True}], hint, "Use [Your Method].") == 1.0


def test_expression_answers():
    """factor / differentiate answers (fixed 18 Dec 2026: were scored by their last number, always 0)."""
    fac = item("arith_check", {"answer": "(x - 9)*(x + 4)", "kind": "expr"})
    assert exact_score(fac, "Answer: (x + 4)(x - 9)") == 1
    assert exact_score(fac, "Answer: x^2 - 5x - 36") == 0          # restating the question is not factoring
    der = item("arith_check", {"answer": "6*x^2 + 10*x + 8", "kind": "expr"})
    assert exact_score(der, "The derivative is 6x^2 + 10x + 8") == 1
    assert exact_score(der, "Answer: 4x^2 + 6x.") == 0
