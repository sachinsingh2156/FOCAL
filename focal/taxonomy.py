"""Education task taxonomy. Defaults per task type."""
from __future__ import annotations

from dataclasses import dataclass

from .types import DataClass as D, LatencyClass as L, Stakes as S


@dataclass(frozen=True)
class TaskSpec:
    row: str
    roles: tuple[str, ...]
    data_class: D
    identity_coupled: bool
    stakes: S
    latency: L
    family: str          # quality family
    t0_default: str | None = None


TASKS: dict[str, TaskSpec] = {
    "arith_check":         TaskSpec("1",   ("student",), D.PUBLIC, False, S.LOW, L.INTERACTIVE, "exact", "math"),
    "code_debug":          TaskSpec("2",   ("student",), D.PUBLIC, False, S.LOW, L.INTERACTIVE, "explanation", "sandbox"),
    "concept_explain":     TaskSpec("3",   ("student",), D.PUBLIC, False, S.LOW, L.INTERACTIVE, "explanation"),
    "socratic_hint":       TaskSpec("4",   ("student",), D.PUBLIC, False, S.LOW, L.INTERACTIVE, "explanation"),
    "mcq_check":           TaskSpec("5",   ("student",), D.PUBLIC, False, S.MEDIUM, L.INTERACTIVE, "exact", "answer_key"),
    "essay_feedback":      TaskSpec("6",   ("student",), D.PERSONAL, False, S.MEDIUM, L.NEAR, "writing"),
    "study_plan":          TaskSpec("8",   ("student",), D.PERSONAL, True, S.LOW, L.NEAR, "study_plan", "sis"),
    "wellbeing":           TaskSpec("9",   ("student",), D.SENSITIVE, True, S.HIGH, L.INTERACTIVE, "routing", "template"),
    "lesson_gen":          TaskSpec("10",  ("teacher",), D.PUBLIC, False, S.LOW, L.BATCH, "generation"),
    "rubric_gen":          TaskSpec("11",  ("teacher",), D.PUBLIC, False, S.LOW, L.BATCH, "generation"),
    "short_answer_grading": TaskSpec("12", ("teacher",), D.PERSONAL, False, S.HIGH, L.BATCH, "grading", "answer_key"),
    "essay_grading":       TaskSpec("13",  ("teacher",), D.PERSONAL, False, S.HIGH, L.BATCH, "grading"),
    "report_comments":     TaskSpec("14",  ("teacher",), D.PERSONAL, True, S.MEDIUM, L.BATCH, "generation", "sis"),
    "iep_notes":           TaskSpec("15",  ("teacher",), D.SENSITIVE, True, S.HIGH, L.BATCH, "routing"),
    "admin_query":         TaskSpec("16",  ("admin", "student", "teacher"), D.PERSONAL, True, S.LOW, L.INTERACTIVE, "exact", "sis"),
    "notice_public":       TaskSpec("17a", ("admin",), D.PUBLIC, False, S.LOW, L.BATCH, "generation"),
    "memo_internal":       TaskSpec("17b", ("admin",), D.INSTITUTIONAL, False, S.LOW, L.BATCH, "generation"),
    "transcribe_lecture":  TaskSpec("19a", ("teacher", "student", "admin"), D.INSTITUTIONAL, False, S.LOW, L.BATCH, "transcription"),
    "transcribe_meeting":  TaskSpec("19b", ("teacher", "student", "admin"), D.PERSONAL, False, S.LOW, L.BATCH, "transcription"),
    "doc_qa":              TaskSpec("20",  ("student", "teacher"), D.INSTITUTIONAL, False, S.LOW, L.INTERACTIVE, "explanation"),
}

# Visual tasks: a model writes code (Chart.js JSON, Mermaid, SVG or a three.js
# scene) and a deterministic renderer draws it (focal/visual.py). Kept apart from TASKS because the
# synthetic workload and the simulator do not include them yet; spec() knows both.
VISUAL_TASKS: dict[str, TaskSpec] = {
    "chart_gen":     TaskSpec("V1", ("student", "teacher", "admin"), D.PUBLIC, False, S.LOW, L.NEAR, "visual", "chart"),
    "flowchart_gen": TaskSpec("V2", ("student", "teacher", "admin"), D.PUBLIC, False, S.LOW, L.NEAR, "visual", "mermaid"),
    "diagram_gen":   TaskSpec("V3", ("student", "teacher"), D.PUBLIC, False, S.LOW, L.NEAR, "visual", "svg"),
    "model3d_gen":   TaskSpec("V4", ("student", "teacher"), D.PUBLIC, False, S.LOW, L.BATCH, "visual", "threejs"),
}
RENDERER = {t: s.t0_default for t, s in VISUAL_TASKS.items()}

# Used when the classifier cannot name a task; the label safety rules then apply.
UNKNOWN = TaskSpec("?", ("student", "teacher", "admin"), D.PUBLIC, False, S.MEDIUM, L.INTERACTIVE, "explanation")


def spec(task: str) -> TaskSpec:
    return TASKS.get(task) or VISUAL_TASKS.get(task, UNKNOWN)
