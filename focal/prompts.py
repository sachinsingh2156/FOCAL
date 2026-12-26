"""System prompts per task family. Fixed text, so cloud prompt caching applies."""
from __future__ import annotations

BASE = "You are an assistant for a school. Be correct, clear and age-appropriate. "

SYSTEM = {
    "explanation": BASE + "Explain the idea clearly for a school student in at most 150 words.",
    "hint": BASE + "Give exactly ONE short Socratic hint that helps the student take the next step. "
                   "Never state the final answer.",
    "exact": BASE + "Solve the problem. Show brief working, then end with a line 'Answer: <value>'.",
    "writing": BASE + "Give feedback on the student's writing: two strengths, two specific improvements, "
                      "and one example rewrite. At most 200 words.",
    "grading": BASE + "Grade the answer against the reference or rubric. Output 'Score: <n>/10' on the "
                      "first line, then one sentence of justification.",
    "generation": BASE + "Produce the requested teaching or administrative material, ready to use.",
    "study_plan": BASE + "Write a one-week study plan using only the student data provided.",
    "transcription": BASE + "Clean up the transcript: fix punctuation, keep the wording.",
}


# Chat mode : the same rules for hints, exact answers and grading, but no
# word limits, Markdown output, and the answer's length follows the request.
CHAT_BASE = ("You are FOCAL, a helpful AI assistant for a school. Be accurate, clear and age-appropriate. "
             "Format answers in Markdown: headings, lists, tables, fenced code blocks with a language tag, and "
             "LaTeX maths between $...$ or $$...$$. Match the length to the request: answer simple questions "
             "briefly; when asked for detail, a long explanation, an essay, a plan or a document, give a "
             "complete, well-structured answer. If earlier messages are included, use them as context and "
             "reply to the current message only. ")
CHAT = {
    "hint": SYSTEM["hint"],
    "exact": CHAT_BASE + "Solve the problem step by step, then end with a final line 'Answer: <value>'.",
    "writing": CHAT_BASE + "For feedback on writing: name the strengths, give specific improvements, and show "
                           "an example rewrite.",
    "grading": BASE + "Grade the answer against the reference or rubric. Output 'Score: <n>/10' on the "
                      "first line, then explain the grade.",
    "study_plan": CHAT_BASE + "Write the study plan using only the student data provided.",
    "transcription": BASE + "Clean up the transcript: fix punctuation, keep the wording.",
}


def system_for(family: str, hint_mode: bool, chat: bool = False) -> str:
    if hint_mode:
        return SYSTEM["hint"]
    if chat:
        return CHAT.get(family, CHAT_BASE.strip())
    return SYSTEM.get(family, SYSTEM["explanation"])


def chat_prompt(current: str, history: list[dict[str, str]], budget_chars: int) -> tuple[str, int, int]:
    """The current message with as many recent turns as fit in `budget_chars`, newest kept first.
    Returns (prompt, turns included, turns left out)."""
    if not history:
        return current, 0, 0
    turns: list[str] = []
    used = 0
    for m in reversed(history):
        line = f"{'User' if m.get('role') == 'user' else 'Assistant'}: {m.get('content', '')}"
        if turns and used + len(line) > budget_chars:
            break
        if not turns and len(line) > budget_chars:     # one huge turn: keep its end
            line = line[:40] + " … " + line[-(budget_chars - 60):]
        turns.append(line)
        used += len(line)
    turns.reverse()
    left_out = len(history) - len(turns)
    head = "Conversation so far" + (f" ({left_out} earlier messages left out)" if left_out else "") + ":"
    return f"{head}\n\n" + "\n\n".join(turns) + f"\n\nCurrent message (reply to this):\n{current}", len(turns), left_out


def user_prompt(text: str, context: str | None, label: str = "Data from school tools") -> str:
    if context:
        return f"{label}:\n{context}\n\nRequest:\n{text}"
    return text
