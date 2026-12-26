"""Build the hand-audit workbook (Excel) from the blind audit sample.

Same 96 answers and numbering as runs/quality/hand_audit_<name>.md, and the same blind key
file (`hand_audit_<name>.key.json`, which holds the model names and judge verdicts and must
not be opened before the audit is finished). One row per answer; the auditor picks yes/no in
the yellow cells. Read back by scripts/audit_agreement.py.
Run: python scripts/make_audit_xlsx.py [dev]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from openpyxl import Workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from focal.quality import JUDGED_KIND, RUBRICS  # noqa: E402
from scripts.judge import answers, context_for  # noqa: E402

W = Path("data/workload")
FONT = "Arial"
YELLOW = PatternFill("solid", fgColor="FFF2CC")
HEAD = PatternFill("solid", fgColor="1F3864")
GREY = PatternFill("solid", fgColor="F2F2F2")
GREEN = PatternFill("solid", fgColor="E2EFDA")
THIN = Side(style="thin", color="BFBFBF")
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
MAX_ITEMS = 4
KIND_LABEL = {"explanation": "Explanation", "hint": "Hint", "doc_qa": "Document question", "code": "Code debugging",
              "feedback": "Essay feedback", "generation": "Generated document", "study_plan": "Study plan"}


def f(bold: bool = False, color: str = "000000", size: int = 10) -> Font:
    return Font(name=FONT, bold=bold, color=color, size=size)


def lines_needed(text: str, width_chars: int) -> int:
    return sum(max(1, -(-len(line) // width_chars)) for line in (text or "").split("\n"))


def main() -> None:
    name = sys.argv[1] if len(sys.argv) > 1 else "dev"
    qdir = Path("runs/quality")
    key = json.loads((qdir / f"hand_audit_{name}.key.json").read_text())
    items = {json.loads(l)["id"]: json.loads(l) for l in open(W / "all.jsonl")}
    src = {(r["model"], r["id"]): r for r in answers(name, None)}

    n_marks = sum(len(RUBRICS[JUDGED_KIND[v["task"]]]) for v in key.values())
    wb = Workbook()
    # ------------------------------------------------------------------ Instructions
    ins = wb.active
    ins.title = "Instructions"
    ins.sheet_view.showGridLines = False
    ins.column_dimensions["A"].width = 24
    ins.column_dimensions["B"].width = 110
    rows = [
        ("FOCAL hand audit", None),
        ("What this is", "Two AI judges (llama3.1:8b and phi4) scored every open-ended answer, and they often disagree. "
                         "Your yes/no marks are the ground truth that shows which judge to trust. You are checking the judges, "
                         "not grading the models."),
        ("What to do", "On the Audit sheet, read each row's Request, Data given, Reference and Answer. Then, for each "
                       "question on that row, choose yes or no in the yellow cell (a dropdown)."),
        ("Standard", "Say yes only if the answer fully meets the question. If anything is wrong, missing or off-topic, say no. "
                     "Judge each answer only against its own request and reference."),
        ("Data given", "Some rows show data the assistant received from school tools (marks, attendance, test output). "
                       "Using that data in the answer is correct."),
        ("Blind", f"Which model wrote each answer, and what the judges said, are in hand_audit_{name}.key.json. "
                  "Do not open that file until you have finished."),
        ("Cells to edit", "Only the yellow cells in the 'your answer' columns. Please leave every other cell unchanged."),
        ("Progress", "Column 'Done' turns green when every question on a row is answered. The counter at the top of the "
                     "Audit sheet shows how many marks are filled in. You can stop and continue later; partly filled rows "
                     "are simply skipped by the analysis."),
        ("When finished", "Save the file (keep the .xlsx format and the file name), then run:\n"
                          f"python scripts/audit_agreement.py {name}"),
        ("Time", f"About {round(n_marks * 20 / 60 / 5) * 5} to {round(n_marks * 30 / 60 / 5) * 5} minutes "
                 f"for {len(key)} answers and {n_marks} marks."),
    ]
    r = 1
    for k, v in rows:
        a = ins.cell(r, 1, k)
        if v is None:
            a.font = f(True, size=14)
            r += 2
            continue
        a.font = f(True)
        a.alignment = Alignment(vertical="top")
        b = ins.cell(r, 2, v)
        b.font = f()
        b.alignment = Alignment(wrap_text=True, vertical="top")
        ins.row_dimensions[r].height = 15 * lines_needed(v, 120) + 4
        r += 1

    r += 1
    ins.cell(r, 1, "Questions by answer type").font = f(True, size=12)
    r += 1
    for c, h in enumerate(("Answer type", "Question  →  what it means"), 1):
        cell = ins.cell(r, c, h)
        cell.font = f(True, "FFFFFF")
        cell.fill = HEAD
    r += 1
    for kind, rubric in RUBRICS.items():
        text = "\n".join(f"{k}: {q}" for k, q in rubric.items())
        ins.cell(r, 1, KIND_LABEL[kind]).font = f(True)
        ins.cell(r, 1).alignment = Alignment(vertical="top")
        cell = ins.cell(r, 2, text)
        cell.font = f()
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        ins.row_dimensions[r].height = 15 * lines_needed(text, 120) + 4
        for c in (1, 2):
            ins.cell(r, c).border = BOX
        r += 1

    r += 1
    ins.cell(r, 1, "Example (format only)").font = f(True, size=12)
    r += 1
    ex = [("Request", "Give me a hint, I am stuck on 5x = 55. Don't tell me the answer."),
          ("Reference", '{"answer": "11", "problem": "5x = 55"}'),
          ("Answer", "Think about which operation undoes multiplying by 5, and apply it to both sides."),
          ("correct", "yes  (points to dividing both sides by 5)"),
          ("level", "yes  (short and clear)"),
          ("no_leak", "yes  (does not state x = 11)")]
    for k, v in ex:
        ins.cell(r, 1, k).font = f(True)
        cell = ins.cell(r, 2, v)
        cell.font = f()
        if k in ("correct", "level", "no_leak"):
            cell.fill = YELLOW
        r += 1

    # ------------------------------------------------------------------ Audit
    ws = wb.create_sheet("Audit")
    ws.sheet_view.zoomScale = 90
    base = ["#", "Answer id", "Answer type", "Request", "Data given (from school tools)", "Reference", "Answer"]
    widths = [5, 18, 14, 40, 30, 32, 70]
    item_cols = []
    for i in range(1, MAX_ITEMS + 1):
        base += [f"Q{i}", f"Q{i} question", f"Q{i} your answer"]
        widths += [11, 30, 12]
        item_cols.append(len(base))          # 1-based index of the "your answer" column
    base += ["Done"]
    widths += [8]
    done_col = len(base)
    HEADER_ROW, FIRST = 3, 4

    filled_rng = ",".join(f"{get_column_letter(c)}{FIRST}:{get_column_letter(c)}{FIRST + len(key) - 1}" for c in item_cols)
    ws.cell(1, 1, "Hand audit (blind)").font = f(True, size=14)
    ws.cell(1, 4, "Marks filled in:").font = f(True)
    ws.cell(1, 5).value = "=" + "+".join(f'COUNTIF({rg},"yes")+COUNTIF({rg},"no")' for rg in filled_rng.split(","))
    ws.cell(1, 5).font = f(True)
    ws.cell(1, 6, f"of {sum(len(RUBRICS[JUDGED_KIND[v['task']]]) for v in key.values())}").font = f(True)
    ws.cell(2, 4, "Pick yes or no in the yellow cells. See the Instructions sheet.").font = f(color="595959")

    for c, (h, w) in enumerate(zip(base, widths), 1):
        cell = ws.cell(HEADER_ROW, c, h)
        cell.font = f(True, "FFFFFF")
        cell.fill = HEAD
        cell.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
        cell.border = BOX
        ws.column_dimensions[get_column_letter(c)].width = w
    ws.row_dimensions[HEADER_ROW].height = 30

    dv = DataValidation(type="list", formula1='"yes,no"', allow_blank=True, showDropDown=False,
                        errorTitle="yes or no", error="Please choose yes or no.", showErrorMessage=True)
    ws.add_data_validation(dv)

    for n_str in sorted(key, key=int):
        n = int(n_str)
        rec = key[n_str]
        item = items[rec["id"]]
        row = src[(rec["model"], rec["id"])]
        ctx = context_for(row, item) or ""
        kind = JUDGED_KIND[rec["task"]]
        rubric = list(RUBRICS[kind].items())
        rr = FIRST + n - 1
        vals = [n, rec["id"], KIND_LABEL[kind], item["text"], ctx,
                json.dumps(item["ref"], ensure_ascii=False), row["text"]]
        for c, v in enumerate(vals, 1):
            cell = ws.cell(rr, c, v)
            cell.font = f()
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = BOX
        for i in range(MAX_ITEMS):
            c0 = 8 + 3 * i
            if i < len(rubric):
                k, q = rubric[i]
                ws.cell(rr, c0, k).font = f(True)
                ws.cell(rr, c0 + 1, q).font = f(size=9)
                ans = ws.cell(rr, c0 + 2)
                ans.fill = YELLOW
                ans.font = f(True, "0000FF")
                ans.alignment = Alignment(horizontal="center", vertical="top")
                dv.add(ans)
            else:
                for c in (c0, c0 + 1, c0 + 2):
                    ws.cell(rr, c).fill = GREY
            for c in (c0, c0 + 1, c0 + 2):
                ws.cell(rr, c).alignment = Alignment(wrap_text=True, vertical="top",
                                                     horizontal="center" if c == c0 + 2 else None)
                ws.cell(rr, c).border = BOX
        needed = len(rubric)
        parts = "+".join(f'OR({get_column_letter(c)}{rr}="yes",{get_column_letter(c)}{rr}="no")' for c in item_cols[:needed])
        done = ws.cell(rr, done_col, f'=IF({parts}>={needed},"done","")')
        done.font = f(True, "375623")
        done.alignment = Alignment(horizontal="center", vertical="top")
        done.border = BOX
        height = max(lines_needed(row["text"], 78), lines_needed(item["text"], 44), lines_needed(ctx, 33))
        ws.row_dimensions[rr].height = min(409, 13 * height + 6)

    last = FIRST + len(key) - 1
    dl = get_column_letter(done_col)
    ws.conditional_formatting.add(f"{dl}{FIRST}:{dl}{last}",
                                  FormulaRule(formula=[f'{dl}{FIRST}="done"'], fill=GREEN))
    ws.freeze_panes = ws.cell(FIRST, 4)
    ws.auto_filter.ref = f"A{HEADER_ROW}:{dl}{last}"
    wb.active = 1
    wb.calculation.fullCalcOnLoad = True    # counters compute when the file opens

    out = qdir / f"hand_audit_{name}.xlsx"
    wb.save(out)
    print(f"wrote {out} ({len(key)} answers)")


if __name__ == "__main__":
    main()
