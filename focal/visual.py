"""Visual answers: a model writes code, a deterministic renderer draws it.

Four renderers, chosen by the visual task (focal/taxonomy.py VISUAL_TASKS):
  CHART_RENDERER    chart_gen      Chart.js configuration as JSON (data visualisation)
  MERMAID_RENDERER  flowchart_gen  Mermaid source (flowcharts, cycles, processes, timelines)
  SVG_RENDERER      diagram_gen    a standalone SVG document (labelled diagrams, illustrations)
  THREEJS_RENDERER  model3d_gen    a JavaScript `build(THREE, scene, camera)` function (3D models)

This follows FOCAL's rule "tools before models": the model only writes a specification; the
renderer is deterministic, so the output can be checked before anyone sees it:
  1. extract the one code block and strip what is unsafe (scripts, event handlers, links,
     network access);
  2. deterministic checks: it parses, it has content, and for charts every number given in the
     request appears in the data;
  3. render (in the browser, in a sandbox for SVG and three.js) and report errors back;
  4. clef looks at the rendered picture: does it show what was asked?
A failed check escalates to the next tier like any other failed verification.
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any

FENCE = {"chart": "chartjs", "mermaid": "mermaid", "svg": "svg", "threejs": "threejs"}
NAMES = {"chart": "CHART_RENDERER", "mermaid": "MERMAID_RENDERER", "svg": "SVG_RENDERER", "threejs": "THREEJS_RENDERER"}

_COMMON = ("You are a friendly school tutor who explains with pictures. First write two or three short sentences "
           "that explain the picture to the student. Then output exactly one fenced code block, tagged {tag}, "
           "containing only the code. Do not write anything after the code block.")

# Design rules: the dashboard also restyles every picture (focal/dashboard/static/visuals.js),
# but a model that already follows the same rules gives a far cleaner result. The palette below is the one
# visuals.js uses: light fill, darker stroke of the same hue.
_PALETTE = ("purple #EEEDFE/#534AB7, teal #E1F5EE/#0F6E56, coral #FAECE7/#993C1D, blue #E6F1FB/#185FA5, "
            "amber #FAEEDA/#854F0B, pink #FBEAF0/#993556, green #EAF3DE/#3B6D11, gray #F4F4F3/#5E5E5E")

_SVG_TEMPLATE = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 680 400">
  <defs><marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M2 1L8 5L2 9" fill="none" stroke="#5E5E5E" stroke-width="1.5"/></marker></defs>
  <text x="340" y="28" text-anchor="middle" font-size="15" font-weight="600" fill="#2C2C2C">Title in sentence case</text>
  <ellipse cx="340" cy="215" rx="150" ry="125" fill="#E1F5EE" stroke="#0F6E56" stroke-width="1.5"/>
  <circle cx="300" cy="190" r="38" fill="#EEEDFE" stroke="#534AB7" stroke-width="1.5"/>
  <line x1="160" y1="110" x2="300" y2="190" stroke="#9A9A96" stroke-width="1"/>
  <text x="154" y="110" text-anchor="end" dominant-baseline="central" font-size="13" fill="#2C2C2C">Part name</text>
  <line x1="520" y1="300" x2="430" y2="270" stroke="#9A9A96" stroke-width="1"/>
  <text x="526" y="300" dominant-baseline="central" font-size="13" fill="#2C2C2C">Another part</text>
</svg>"""

SYSTEM = {
    "chart": _COMMON.format(tag="chartjs") + (
        " The code block is a Chart.js configuration as strict JSON (double quotes, no comments, no functions): "
        '{"type": "bar"|"line"|"pie"|"doughnut"|"scatter"|"radar", "data": {"labels": [...], "datasets": '
        '[{"label": "...", "data": [numbers]}]}, "options": {"plugins": {"title": {"display": true, "text": "..."}}, '
        '"scales": {"x": {"title": {"display": true, "text": "..."}}, "y": {"title": {"display": true, "text": "..."}}}}}. '
        "Use exactly the numbers the student gives; do not invent data unless asked for an example. For a function "
        "such as y = 2x + 1, use a line chart with about 11 x values as labels. Give a short title in sentence case "
        "and axis titles with units (leave out scales for pie and doughnut). Do not set colours, fonts or sizes: the "
        "app styles every chart the same way."),
    "mermaid": _COMMON.format(tag="mermaid") + (
        " The code block is Mermaid source. Use 'flowchart TD' by default; 'flowchart LR' only for a row of up to "
        "4 steps whose labels have at most 4 words; 'timeline' or 'mindmap' only when asked. Rules: short node "
        'ids (A, B, C), every label in double quotes, sentence case, at most 6 words, e.g. A["Water evaporates"] --> '
        'B["Vapour condenses"]. Use rounded ends for the start and end, e.g. S(["Start"]) and E(["End"]), a '
        'diamond for a question, e.g. C{"Is it even?"}, and label the edges that leave a question: C -->|"Yes"| D. '
        'Quote every label, above all ones with brackets, e.g. D["Divide by sqrt(n)"]. Put related steps in a subgraph with a quoted title when there are more '
        "than 6 steps. You may colour key nodes with one line per colour, e.g. 'class A,D accent', using only "
        "these class names: primary, accent, info, good, warn, danger, highlight, muted. No style, classDef, "
        "linkStyle, click or init lines: the app styles the diagram."),
    "svg": _COMMON.format(tag="svg") + (
        " The code block is one standalone SVG document in a clean, flat textbook style. Rules:"
        " (1) viewBox width 680, height 300 to 520; no background rectangle."
        " (2) Draw the parts in their real shape, position and proportion, back to front, with rect (rx 8), "
        "circle, ellipse, polygon and path. Flat colours only, a light fill with a darker stroke of the same hue, "
        f"stroke-width 1 to 1.5: {_PALETTE}. Give different parts different hues. No gradients, shadows, filters or opacity."
        " (3) Keep the drawing in the middle (x 170 to 510) and put every label in a column outside it: left labels "
        "end at x 154 with text-anchor end, right labels start at x 526. Join each label to its part with a thin "
        "gray leader line (#9A9A96, width 1). Labels at least 24 apart vertically, never on top of a shape edge, "
        "another label or a line."
        " (4) Text: font-size 13 for labels and 15 (font-weight 600) for one title at the top, fill #2C2C2C, "
        "sentence case, at most 4 words. A short word may sit inside a large box, centred with text-anchor middle "
        "and dominant-baseline central."
        " (5) Flow or movement: path or line with marker-end=\"url(#arrow)\", coloured by meaning."
        " No scripts, no images, no external links, no foreignObject, no CSS. Follow this pattern:\n" + _SVG_TEMPLATE),
    "threejs": _COMMON.format(tag="threejs") + (
        " The code block is plain JavaScript that defines exactly one function: "
        "function build(THREE, scene, camera) { ... }. Inside it, create meshes with THREE geometries and "
        "MeshStandardMaterial and add them to the scene; the host already provides lights, a renderer, orbit "
        "controls and a camera looking at the origin, so keep the model within about 5 units of the origin. "
        "Optionally return a function update(t) that animates the model (t in seconds). Use soft, distinct colours "
        "(for example 0x7F77DD, 0x1D9E75, 0xD85A30, 0x378ADD, 0xEF9F27) with roughness about 0.6. Label parts with "
        "small coloured spheres and mention the colours in your explanation. No imports, no network, no DOM access, "
        "no text geometry."),
}

ALLOWED_CHART_TYPES = {"bar", "line", "pie", "doughnut", "scatter", "radar", "polarArea", "bubble"}
MERMAID_STARTS = ("flowchart", "graph", "sequenceDiagram", "stateDiagram", "classDiagram", "mindmap", "timeline",
                  "pie", "journey", "erDiagram", "gantt")
SVG_DROP = {"script", "foreignObject", "iframe", "object", "embed", "image", "audio", "video", "use", "animate",
            "set", "animateMotion", "animateTransform", "handler", "listener"}
JS_FORBIDDEN = re.compile(r"\b(fetch|XMLHttpRequest|WebSocket|EventSource|importScripts|import\s*\(|require\s*\(|"
                          r"eval\s*\(|Function\s*\(|localStorage|sessionStorage|indexedDB|document\.|window\.|parent\.|"
                          r"top\.|navigator\.|postMessage|location\.|setInterval\s*\(\s*['\"])")
_NUM = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?![\w.])")


@dataclass
class VisualResult:
    renderer: str
    code: str | None
    explanation: str
    checks: list[dict[str, Any]] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.code is not None and all(c["ok"] for c in self.checks if c.get("required", True))

    def answer(self) -> str:
        """What the student receives: the explanation and one fenced block the dashboard renders."""
        if self.code is None:
            return self.explanation
        return f"{self.explanation.strip()}\n\n```{FENCE[self.renderer]}\n{self.code.strip()}\n```"

    def summary(self) -> dict[str, Any]:
        return {"renderer": NAMES[self.renderer], "ok": self.ok, "checks": self.checks, "removed": self.removed,
                "code_chars": len(self.code or "")}


def system_for(renderer: str) -> str:
    return SYSTEM[renderer]


def extract(text: str, renderer: str) -> tuple[str | None, str]:
    """(code, explanation). Accepts the expected tag and common alternatives (json, js, xml...)."""
    tags = {"chart": r"chartjs|json|javascript|js", "mermaid": r"mermaid", "svg": r"svg|xml|html",
            "threejs": r"threejs|three|javascript|js"}[renderer]
    m = re.search(rf"```(?:{tags})?[ \t]*\n(.*?)```", text, re.S | re.I)
    if not m:
        # an unterminated block (cut off) or bare SVG
        m2 = re.search(r"(<svg\b.*?</svg>)", text, re.S | re.I) if renderer == "svg" else None
        if m2:
            return m2.group(1), text[:m2.start()].strip()
        return None, text.strip()
    return m.group(1).strip(), text[:m.start()].strip()


# ------------------------------------------------------------------ sanitise

def sanitize(code: str, renderer: str) -> tuple[str, list[str]]:
    removed: list[str] = []
    if renderer == "mermaid":
        keep = []
        for line in code.splitlines():
            s = line.strip()
            if s.startswith("%%{") or s.lower().startswith("click ") or s.startswith("<"):
                removed.append(s[:60])
                continue
            keep.append(line)
        code = "\n".join(keep)
        code = re.sub(r"<\s*/?\s*script[^>]*>", "", code, flags=re.I)
    elif renderer == "svg":
        if re.search(r"<!DOCTYPE|<!ENTITY", code, re.I):
            code = re.sub(r"<!DOCTYPE[^>]*(\[.*?\])?\s*>", "", code, flags=re.S | re.I)
            removed.append("DOCTYPE/ENTITY")
        try:
            ET.register_namespace("", "http://www.w3.org/2000/svg")
            ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
            root = ET.fromstring(code)
        except ET.ParseError:
            return code, removed            # the parse check reports it
        for parent in list(root.iter()):
            for child in list(parent):
                tag = child.tag.split("}")[-1]
                if tag in SVG_DROP:
                    parent.remove(child)
                    removed.append(f"<{tag}>")
        for el in root.iter():
            for k in list(el.attrib):
                kl = k.split("}")[-1].lower()
                v = el.attrib[k]
                if kl.startswith("on") or (kl == "href" and not v.startswith("#")) or "javascript:" in v.lower() \
                        or (kl == "style" and ("url(" in v and "#" not in v)):
                    del el.attrib[k]
                    removed.append(f"@{kl}")
        if "viewBox" not in root.attrib:
            w = re.sub(r"[^\d.]", "", root.attrib.get("width", "800")) or "800"
            h = re.sub(r"[^\d.]", "", root.attrib.get("height", "500")) or "500"
            root.set("viewBox", f"0 0 {w} {h}")
        code = ET.tostring(root, encoding="unicode")
    elif renderer == "chart":
        try:
            cfg = json.loads(code)
            if isinstance(cfg, dict):
                cfg.pop("plugins", None)          # inline plugins are code
                code = json.dumps(cfg, indent=1)
        except json.JSONDecodeError:
            pass
    return code, removed


# ------------------------------------------------------------------ deterministic checks

def _check(name: str, ok: bool, detail: str = "", required: bool = True) -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": detail, "required": required}


def _content_words(text: str) -> list[str]:
    stop = {"draw", "show", "make", "create", "diagram", "chart", "graph", "flowchart", "please", "labelled",
            "labeled", "model", "interactive", "simple", "about", "class", "grade", "students", "student", "their",
            "which", "with", "using", "these", "those", "there", "would", "could", "should", "explain", "picture"}
    return [w for w in re.findall(r"[a-zA-Z]{5,}", text.lower()) if w not in stop]


def checks(code: str, renderer: str, request: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if renderer == "chart":
        try:
            cfg = json.loads(code)
        except json.JSONDecodeError as e:
            return [_check("parses as JSON", False, str(e)[:80])]
        out.append(_check("parses as JSON", True))
        typ = cfg.get("type") if isinstance(cfg, dict) else None
        out.append(_check("known chart type", typ in ALLOWED_CHART_TYPES, str(typ)))
        ds = ((cfg.get("data") or {}).get("datasets") or []) if isinstance(cfg, dict) else []
        vals: list[float] = []
        shape_ok = bool(ds)
        for d in ds:
            for v in d.get("data") or []:
                if isinstance(v, (int, float)):
                    vals.append(float(v))
                elif isinstance(v, dict) and isinstance(v.get("y"), (int, float)):
                    vals.append(float(v["y"]))
                else:
                    shape_ok = False
        labels = (cfg.get("data") or {}).get("labels") if isinstance(cfg, dict) else None
        out.append(_check("datasets hold numbers", shape_ok and bool(vals), f"{len(vals)} values"))
        if labels and ds and typ not in ("scatter", "bubble"):
            n = len(ds[0].get("data") or [])
            out.append(_check("one value per label", n == len(labels), f"{n} values, {len(labels)} labels"))
        given = [float(x) for x in _NUM.findall(request)]
        # numbers the student gave (ignore small counts like "3 bars" when there are few numbers)
        if len(given) >= 3:
            have = {round(v, 6) for v in vals}
            missing = [g for g in given if round(g, 6) not in have and not any(abs(g - v) < 1e-9 for v in vals)]
            lab_nums = {float(x) for x in _NUM.findall(json.dumps(labels or []))}
            missing = [g for g in missing if g not in lab_nums]
            out.append(_check("every number given appears", not missing,
                              "all present" if not missing else f"missing {missing[:5]}"))
    elif renderer == "mermaid":
        first = next((l.strip() for l in code.splitlines() if l.strip()), "")
        out.append(_check("known diagram type", first.startswith(MERMAID_STARTS), first[:40]))
        edges = len(re.findall(r"-->|---|-\.->|==>", code))
        lines = [l for l in code.splitlines()[1:] if l.strip()]
        out.append(_check("has steps", (edges >= 1) or len(lines) >= 2, f"{edges} links, {len(lines)} lines"))
        opens, closes = code.count("[") + code.count("(") + code.count("{"), code.count("]") + code.count(")") + code.count("}")
        out.append(_check("brackets balanced", opens == closes, f"{opens} open, {closes} close"))
    elif renderer == "svg":
        try:
            root = ET.fromstring(code)
        except ET.ParseError as e:
            return [_check("valid SVG", False, str(e)[:80])]
        out.append(_check("valid SVG", root.tag.split("}")[-1] == "svg", root.tag.split("}")[-1]))
        shapes = sum(1 for el in root.iter() if el.tag.split("}")[-1] in
                     {"rect", "circle", "ellipse", "line", "polyline", "polygon", "path"})
        texts = [("".join(el.itertext())).strip() for el in root.iter() if el.tag.split("}")[-1] == "text"]
        out.append(_check("has shapes", shapes >= 3, f"{shapes} shapes"))
        wants_labels = bool(re.search(r"\blabel", request, re.I))
        out.append(_check("has text labels", len([t for t in texts if t]) >= (2 if wants_labels else 0),
                          f"{len(texts)} labels", required=wants_labels))
    elif renderer == "threejs":
        out.append(_check("defines build()", bool(re.search(r"function\s+build\s*\(\s*THREE", code)), ""))
        bad = JS_FORBIDDEN.search(code)
        out.append(_check("no network or page access", bad is None, bad.group(0) if bad else ""))
        out.append(_check("adds objects to the scene", "scene.add" in code, ""))
        out.append(_check("JavaScript syntax", *_node_check(code)))
    # coverage of the request's content words: informational, shown in the trace
    words = set(_content_words(request))
    if words and renderer in ("mermaid", "svg"):
        hit = [w for w in words if w[:5] in code.lower()]
        out.append(_check("mentions the request's terms", True, f"{len(hit)} of {len(words)}", required=False))
    return out


def _node_check(code: str) -> tuple[bool, str]:
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(code + "\n")
            path = f.name
        r = subprocess.run(["node", "--check", path], capture_output=True, text=True, timeout=10)
        return r.returncode == 0, (r.stderr.strip().splitlines() or [""])[-1][:100]
    except FileNotFoundError:
        return True, "node not installed: syntax checked in the browser"
    except subprocess.TimeoutExpired:
        return False, "syntax check timed out"


def process(text: str, renderer: str, request: str) -> VisualResult:
    code, expl = extract(text, renderer)
    if code is None:
        return VisualResult(renderer, None, expl, [_check("one code block", False, "no code block found")])
    code, removed = sanitize(code, renderer)
    res = VisualResult(renderer, code, expl, [_check("one code block", True)] + checks(code, renderer, request), removed)
    if removed:
        res.checks.append(_check("unsafe parts removed", True, ", ".join(sorted(set(removed)))[:120], required=False))
    return res
