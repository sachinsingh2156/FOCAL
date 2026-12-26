/* FOCAL visual styling. The model writes the code; this file makes every picture
   look the same and look professional, whichever model wrote it:
     SVG      soft recolouring by hue, one font, no backgrounds, labels rebuilt as callouts in
              side columns with leader lines (no overlaps), frame fitted to the content;
     Mermaid  one theme, rounded nodes, smooth curves, a fixed set of colour classes;
     Chart.js one palette, rounded bars, light grid, no legend for a single series.
   Everything here is deterministic and runs before the picture is shown or checked by clef. */
"use strict";

const VIS = (() => {
  // ------------------------------------------------------------------ palette (fill 50/100, stroke 600, text 800)
  const RAMPS = {
    purple: {h: 245, s50: "#EEEDFE", s100: "#CECBF6", s200: "#AFA9EC", s400: "#7F77DD", s600: "#534AB7", s800: "#3C3489"},
    teal:   {h: 160, s50: "#E1F5EE", s100: "#9FE1CB", s200: "#5DCAA5", s400: "#1D9E75", s600: "#0F6E56", s800: "#085041"},
    coral:  {h: 15,  s50: "#FAECE7", s100: "#F5C4B3", s200: "#F0997B", s400: "#D85A30", s600: "#993C1D", s800: "#712B13"},
    pink:   {h: 335, s50: "#FBEAF0", s100: "#F4C0D1", s200: "#ED93B1", s400: "#D4537E", s600: "#993556", s800: "#72243E"},
    blue:   {h: 210, s50: "#E6F1FB", s100: "#B5D4F4", s200: "#85B7EB", s400: "#378ADD", s600: "#185FA5", s800: "#0C447C"},
    green:  {h: 95,  s50: "#EAF3DE", s100: "#C0DD97", s200: "#97C459", s400: "#639922", s600: "#3B6D11", s800: "#27500A"},
    amber:  {h: 40,  s50: "#FAEEDA", s100: "#FAC775", s200: "#EF9F27", s400: "#BA7517", s600: "#854F0B", s800: "#633806"},
    red:    {h: 0,   s50: "#FCEBEB", s100: "#F7C1C1", s200: "#F09595", s400: "#E24B4A", s600: "#A32D2D", s800: "#791F1F"},
    gray:   {h: -1,  s50: "#F4F4F3", s100: "#E4E4E2", s200: "#C9C9C6", s400: "#878787", s600: "#5E5E5E", s800: "#2C2C2C"},
  };
  const SERIES = ["purple", "teal", "coral", "blue", "amber", "pink", "green", "red"];
  const FONT = '-apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, "Helvetica Neue", Arial, sans-serif';
  const INK = "#2C2C2C", MUTED = "#5E5E5E", LEADER = "#9A9A96";

  const ctx2d = document.createElement("canvas").getContext("2d");
  function rgb(color){              // any CSS colour -> [r,g,b] or null
    if (!color || /^(none|transparent|inherit|currentcolor)$/i.test(color.trim()) || /^url\(/i.test(color)) return null;
    ctx2d.fillStyle = "#010203"; ctx2d.fillStyle = color;
    const v = ctx2d.fillStyle;
    if (v === "#010203" && !/^#?010203$/i.test(color.trim())) return null;
    if (v.startsWith("#")) return [1, 3, 5].map(i => parseInt(v.slice(i, i + 2), 16));
    const m = v.match(/[\d.]+/g); return m ? m.slice(0, 3).map(Number) : null;
  }
  function hsl([r, g, b]){
    r /= 255; g /= 255; b /= 255;
    const mx = Math.max(r, g, b), mn = Math.min(r, g, b), l = (mx + mn) / 2, d = mx - mn;
    if (!d) return [0, 0, l];
    const s = d / (1 - Math.abs(2 * l - 1));
    let h = mx === r ? ((g - b) / d) % 6 : mx === g ? (b - r) / d + 2 : (r - g) / d + 4;
    return [(h * 60 + 360) % 360, s, l];
  }
  function rampOf(color){
    const c = rgb(color); if (!c) return null;
    const [h, s, l] = hsl(c);
    if (s < 0.14 || l > 0.96 || l < 0.08) return {ramp: RAMPS.gray, l};
    let best = null, bd = 1e9;
    for (const k of SERIES) { const d = Math.min(Math.abs(RAMPS[k].h - h), 360 - Math.abs(RAMPS[k].h - h)); if (d < bd) { bd = d; best = RAMPS[k]; } }
    return {ramp: best, l};
  }

  // ------------------------------------------------------------------ SVG
  const SHAPES = new Set(["rect", "circle", "ellipse", "polygon", "path", "polyline", "line"]);
  const W = 680;                        // final width in px-like units (the chat column), like Claude's diagrams

  function attr(el, k){ return el.getAttribute(k) || (el.style && el.style.getPropertyValue(k)) || ""; }
  function setPaint(el, k, v){ el.style && el.style.removeProperty(k); if (v == null) el.removeAttribute(k); else el.setAttribute(k, v); }
  function inheritedPaint(el, k){       // fill/stroke from the element or a parent <g>
    for (let n = el; n && n.nodeType === 1; n = n.parentNode) { const v = attr(n, k); if (v) return v; if (n.tagName === "svg") break; }
    return k === "fill" ? "black" : "";
  }
  function bboxIn(el, svg){             // bbox in the root's user units, transforms included
    const b = el.getBBox(); const m = el.getCTM(), r = svg.getCTM();
    if (!m || !r) return {x: b.x, y: b.y, width: b.width, height: b.height};
    const t = r.inverse().multiply(m);
    const pts = [[b.x, b.y], [b.x + b.width, b.y], [b.x, b.y + b.height], [b.x + b.width, b.y + b.height]]
      .map(([x, y]) => [t.a * x + t.c * y + t.e, t.b * x + t.d * y + t.f]);
    const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
    return {x: Math.min(...xs), y: Math.min(...ys), width: Math.max(...xs) - Math.min(...xs), height: Math.max(...ys) - Math.min(...ys)};
  }
  const contains = (a, b, pad = 0) => b.x >= a.x - pad && b.y >= a.y - pad && b.x + b.width <= a.x + a.width + pad && b.y + b.height <= a.y + a.height + pad;
  const centre = b => [b.x + b.width / 2, b.y + b.height / 2];
  const union = bs => { const x = Math.min(...bs.map(b => b.x)), y = Math.min(...bs.map(b => b.y));
    return {x, y, width: Math.max(...bs.map(b => b.x + b.width)) - x, height: Math.max(...bs.map(b => b.y + b.height)) - y}; };

  // the point on a shape's outline towards q (ellipses and circles exactly, other shapes by their box)
  function edgePoint(s, q){
    const b = s.b, tag = s.el.tagName.toLowerCase(), [cx, cy] = centre(b);
    if (tag === "circle" || tag === "ellipse") {
      const rx = b.width / 2, ry = b.height / 2, dx = q[0] - cx, dy = q[1] - cy;
      const k = 1 / Math.sqrt((dx * dx) / (rx * rx || 1) + (dy * dy) / (ry * ry || 1) || 1);
      return [cx + dx * k, cy + dy * k];
    }
    const inside = q[0] > b.x && q[0] < b.x + b.width && q[1] > b.y && q[1] < b.y + b.height;
    if (!inside) return [Math.max(b.x, Math.min(q[0], b.x + b.width)), Math.max(b.y, Math.min(q[1], b.y + b.height))];
    const d = [q[0] - b.x, b.x + b.width - q[0], q[1] - b.y, b.y + b.height - q[1]], m = Math.min(...d);
    return m === d[0] ? [b.x, q[1]] : m === d[1] ? [b.x + b.width, q[1]] : m === d[2] ? [q[0], b.y] : [q[0], b.y + b.height];
  }
  function anchorOn(s, q, area){
    const b = s.b, a = b.width * b.height;
    if (a < 0.15 * area) return centre(b);                       // a small part: point at its middle
    const e = edgePoint(s, q), [cx, cy] = centre(b);
    const depth = Math.hypot(q[0] - e[0], q[1] - e[1]) / Math.max(1, Math.min(b.width, b.height) / 2);
    return depth < 0.25 ? e : q;                                 // near the outline: a wall or membrane
  }

  function lineEnds(el){
    const t = el.tagName.toLowerCase();
    if (t === "line") return [[+el.getAttribute("x1") || 0, +el.getAttribute("y1") || 0], [+el.getAttribute("x2") || 0, +el.getAttribute("y2") || 0]];
    if (t === "polyline" || t === "path") {
      const nums = ((t === "path" ? el.getAttribute("d") : el.getAttribute("points")) || "").match(/-?[\d.]+(?:e-?\d+)?/gi);
      if (t === "path" && /[aAcCqQsStT]/.test(el.getAttribute("d") || "")) return null;
      if (!nums || nums.length < 4 || (t === "path" && nums.length > 4)) return t === "polyline" && nums && nums.length >= 4
        ? [[+nums[0], +nums[1]], [+nums[nums.length - 2], +nums[nums.length - 1]]] : null;
      return [[+nums[0], +nums[1]], [+nums[nums.length - 2], +nums[nums.length - 1]]];
    }
    return null;
  }

  function toRoot(el, [x, y]){           // a point in el's coordinates -> the root's user units
    const m = el.getCTM && el.getCTM(), r = el.ownerSVGElement && el.ownerSVGElement.getCTM();
    if (!m || !r) return [x, y];
    const t = r.inverse().multiply(m); return [t.a * x + t.c * y + t.e, t.b * x + t.d * y + t.f];
  }

  function beautifySvg(code, host){
    const doc = new DOMParser().parseFromString(code, "image/svg+xml");
    if (doc.querySelector("parsererror") || doc.documentElement.tagName.toLowerCase() !== "svg") throw new Error("the SVG is not valid");
    const svg = document.importNode(doc.documentElement, true);
    svg.querySelectorAll("script,foreignObject,iframe,image,use,animate,set").forEach(n => n.remove());
    for (const el of [svg, ...svg.querySelectorAll("*")]) for (const a of [...el.attributes]) if (/^on/i.test(a.name)) el.removeAttribute(a.name);
    svg.querySelectorAll("style").forEach(s => s.remove());   // the model's CSS fights the palette
    svg.removeAttribute("width"); svg.removeAttribute("height"); svg.removeAttribute("style");
    if (!svg.getAttribute("viewBox")) svg.setAttribute("viewBox", "0 0 800 500");
    svg.style.cssText = "width:800px;height:auto;position:absolute;visibility:hidden";
    host.append(svg);
    try { return layout(svg); } finally { svg.remove(); }
  }

  function layout(svg){
    const vb = svg.viewBox.baseVal; const area = vb.width * vb.height;
    const shapes = [...svg.querySelectorAll("*")].filter(e => SHAPES.has(e.tagName.toLowerCase()) && !e.closest("defs,marker,clipPath,mask,pattern"));
    // 1. backgrounds: a shape covering most of the canvas, behind everything else
    for (const s of shapes.slice(0, 3)) {
      const b = bboxIn(s, svg); if (s.tagName.toLowerCase() === "rect" && b.width * b.height > 0.85 * area) s.remove();
    }
    const live = shapes.filter(s => s.isConnected);
    // 2. recolour by hue: big areas get the lightest tint, small parts a stronger one, strokes the 600 stop
    for (const s of live) {
      const tag = s.tagName.toLowerCase(), b = bboxIn(s, svg), big = b.width * b.height > 0.25 * area;
      const f = inheritedPaint(s, "fill"), st = inheritedPaint(s, "stroke");
      const fr = tag === "line" || tag === "polyline" ? null : rampOf(f);
      if (fr) {
        const fill = big ? fr.ramp.s50 : fr.l < 0.45 ? fr.ramp.s200 : fr.ramp.s100;
        setPaint(s, "fill", fill);
        const sr = rampOf(st) || fr;
        setPaint(s, "stroke", (sr.ramp === RAMPS.gray && fr.ramp !== RAMPS.gray ? fr.ramp : sr.ramp).s600);
      } else {
        if (tag !== "line" && tag !== "polyline" && /^none$/i.test(f.trim())) setPaint(s, "fill", "none");
        const sr = rampOf(st);
        if (sr) setPaint(s, "stroke", sr.ramp === RAMPS.gray ? MUTED : sr.ramp.s600);
        else if (tag === "line" || tag === "polyline" || (tag === "path" && /^none$/i.test(f.trim()))) setPaint(s, "stroke", MUTED);
      }
      s.removeAttribute("filter"); s.removeAttribute("opacity");
      s.setAttribute("stroke-linejoin", "round"); s.setAttribute("stroke-linecap", "round");
    }
    svg.querySelectorAll("marker *").forEach(m => { if (m.getAttribute("fill") && !/none/i.test(m.getAttribute("fill"))) m.setAttribute("fill", MUTED);
      if (m.getAttribute("stroke") && !/none/i.test(m.getAttribute("stroke"))) m.setAttribute("stroke", MUTED); });
    svg.querySelectorAll("linearGradient,radialGradient").forEach(g => g.remove());
    for (const s of live) if (/url\(/.test(attr(s, "fill"))) setPaint(s, "fill", RAMPS.gray.s100);

    // 3. texts: title, label inside a box, or a callout for a part
    const texts = [...svg.querySelectorAll("text")].filter(t => (t.textContent || "").trim());
    const drawn = live.filter(s => s.isConnected);
    const shapeBoxes = drawn.map(s => ({el: s, b: bboxIn(s, svg), closed: !["line", "polyline"].includes(s.tagName.toLowerCase())}));
    const topOfShapes = Math.min(...shapeBoxes.filter(s => s.closed).map(s => s.b.y), Infinity);
    const keep = [], callouts = [];
    const vbx = vb.x + vb.width / 2;
    for (const t of texts) {
      const tb = bboxIn(t, svg);
      if (!keep.some(k => k.kind === "title") && tb.y + tb.height <= topOfShapes + 2 && tb.width > 0
          && (texts.indexOf(t) === 0 || Math.abs(tb.x + tb.width / 2 - vbx) < 0.12 * vb.width)) {
        keep.push({t, kind: "title", text: t.textContent.trim()}); t.remove(); continue;
      }
      const host = shapeBoxes.filter(s => s.closed && contains(s.b, tb, 2)).sort((a, b) => a.b.width * a.b.height - b.b.width * b.b.height)[0];
      if (host && host.b.width * host.b.height < 7 * Math.max(1, tb.width * tb.height) && host.b.width * host.b.height < 0.2 * area) {
        if (!t.querySelector("tspan[x],tspan[y],tspan[dy]")) {
          const [hx, hy] = centre(host.b), m = t.parentNode.getCTM && t.parentNode.getCTM(), r = svg.getCTM();
          let lx = hx, ly = hy;
          if (m && r) { const inv = r.inverse().multiply(m).inverse(); lx = inv.a * hx + inv.c * hy + inv.e; ly = inv.b * hx + inv.d * hy + inv.f; }
          t.setAttribute("x", lx); t.setAttribute("y", ly); t.setAttribute("text-anchor", "middle"); t.setAttribute("dominant-baseline", "central");
          t.removeAttribute("dx"); t.removeAttribute("dy"); t.removeAttribute("transform");
        }
        keep.push({t, kind: "box", host}); continue;
      }
      // the part it names: the model's own leader line ending at the text, else the shape it sits on, else the nearest shape
      let anchor = null;
      for (const s of shapeBoxes) {
        if (s.gone || (s.closed && s.el.tagName.toLowerCase() !== "path")) continue;
        if (s.el.getAttribute("marker-end") || s.el.getAttribute("marker-start") || (s.el.style && (s.el.style.markerEnd || s.el.style.markerStart))) continue;
        const e = lineEnds(s.el); if (!e) continue;
        const near = p => p[0] >= tb.x - 14 && p[0] <= tb.x + tb.width + 14 && p[1] >= tb.y - 14 && p[1] <= tb.y + tb.height + 14;
        const [e0, e1] = e.map(pt => toRoot(s.el, pt)); e[0] = e0; e[1] = e1;
        if (near(e[0]) && !near(e[1])) { anchor = e[1]; s.el.remove(); s.gone = true; break; }
        if (near(e[1]) && !near(e[0])) { anchor = e[0]; s.el.remove(); s.gone = true; break; }
      }
      if (!anchor) {
        const [cx, cy] = centre(tb);
        const on = shapeBoxes.filter(s => !s.gone && s.closed && cx >= s.b.x && cx <= s.b.x + s.b.width && cy >= s.b.y && cy <= s.b.y + s.b.height)
          .sort((a, b) => a.b.width * a.b.height - b.b.width * b.b.height)[0];
        if (on) anchor = anchorOn(on, [cx, cy], area);
        else {
          let bd = 1e9; for (const s of shapeBoxes) { if (s.gone) continue;
            if (!s.closed) { const e = lineEnds(s.el); if (!e) continue;
              for (const q of e.map(pt => toRoot(s.el, pt))) { const d = Math.hypot(q[0] - cx, q[1] - cy); if (d < bd) { bd = d; anchor = q; } }
              continue; }
            const [px, py] = edgePoint(s, [cx, cy]);
            const d = Math.hypot(px - cx, py - cy); if (d < bd) { bd = d; anchor = [px, py]; } }
          if (!anchor) anchor = [cx, cy];
        }
      }
      callouts.push({text: t.textContent.trim().replace(/\s+/g, " "), anchor});
      t.remove();
    }

    // 4. the drawing is scaled to fit between the label columns
    const rest = [...svg.querySelectorAll("*")].filter(e => (SHAPES.has(e.tagName.toLowerCase()) || e.tagName.toLowerCase() === "text") && !e.closest("defs,marker,clipPath,mask,pattern"));
    if (!rest.length && !callouts.length) throw new Error("the SVG draws nothing");
    const db = union(rest.length ? rest.map(e => bboxIn(e, svg)) : callouts.map(c => ({x: c.anchor[0], y: c.anchor[1], width: 1, height: 1})));
    const measure = s => { ctx2d.font = `400 13px ${FONT}`; return ctx2d.measureText(s).width; };
    const left = [], right = [];
    const mid = db.x + db.width / 2;
    for (const c of callouts) (c.anchor[0] < mid ? left : right).push(c);
    while (Math.abs(left.length - right.length) > 2) {     // balance the two columns
      const from = left.length > right.length ? left : right, to = from === left ? right : left;
      from.sort((a, b) => from === left ? a.anchor[0] - b.anchor[0] : b.anchor[0] - a.anchor[0]);
      to.push(from.pop());
    }
    const colW = side => side.length ? Math.min(170, Math.max(...side.map(c => measure(c.text)))) + 28 : 0;
    const lw = colW(left), rw = colW(right), pad = 16;
    const s = Math.min((W - lw - rw - 2 * pad) / Math.max(1, db.width), 460 / Math.max(1, db.height), 2.5);
    const dw = db.width * s, dh = db.height * s;
    const ox = pad + lw + ((W - lw - rw - 2 * pad) - dw) / 2, oy = pad + 8;
    const NS = "http://www.w3.org/2000/svg";
    const g = document.createElementNS(NS, "g");
    g.setAttribute("transform", `translate(${ox},${oy}) scale(${s}) translate(${-db.x},${-db.y})`);
    for (const n of [...svg.childNodes]) if (!(n.nodeType === 1 && n.tagName.toLowerCase() === "defs")) g.append(n);
    svg.append(g);
    const sw = 1.4 / s;
    for (const el of g.querySelectorAll("*")) if (SHAPES.has(el.tagName.toLowerCase()) && !el.closest("defs,marker")) {
      const cur = parseFloat(el.getAttribute("stroke-width") || el.style.strokeWidth || "1") || 1;
      el.setAttribute("stroke-width", String(Math.min(Math.max(cur, 0.8 / s), 2.4 / s) || sw)); el.style.removeProperty("stroke-width");
    }
    for (const {t, kind} of keep.filter(k => k.kind !== "title")) {
      t.setAttribute("font-family", FONT); t.removeAttribute("style");
      t.setAttribute("fill", kind === "title" ? INK : INK);
      t.setAttribute("font-size", String((kind === "title" ? 15 : 13) / s));
      t.setAttribute("font-weight", kind === "title" ? "600" : "500");
      t.querySelectorAll("tspan").forEach(sp => { sp.removeAttribute("font-size"); sp.removeAttribute("font-family"); sp.removeAttribute("style"); });
    }
    const title = keep.find(k => k.kind === "title");
    let top = oy;
    if (title) {
      const tt = document.createElementNS(NS, "text");
      tt.setAttribute("x", W / 2); tt.setAttribute("y", pad + 12); tt.setAttribute("text-anchor", "middle");
      tt.setAttribute("font-family", FONT); tt.setAttribute("font-size", "15"); tt.setAttribute("font-weight", "600"); tt.setAttribute("fill", INK);
      tt.textContent = title.text; svg.append(tt);
      top = pad + 34; g.setAttribute("transform", `translate(${ox},${top}) scale(${s}) translate(${-db.x},${-db.y})`);
    }
    // 5. callouts: each column sorted by height, pushed apart, joined to its part by a leader line
    const toOut = ([x, y]) => [ox + (x - db.x) * s, top + (y - db.y) * s];
    const H0 = top + dh;
    const placeColumn = (side, isLeft) => {
      const items = side.map(c => ({...c, p: toOut(c.anchor)})).sort((a, b) => a.p[1] - b.p[1]);
      const gap = 24; let y = -1e9;
      for (const it of items) { it.y = Math.max(it.p[1], y + gap); y = it.y; }
      const over = y - (H0 + 10); if (over > 0) { let prev = 1e9;
        for (let i = items.length - 1; i >= 0; i--) { items[i].y = Math.min(items[i].y - over, prev - gap); prev = items[i].y; } }
      const minY = top + 6; if (items.length && items[0].y < minY) { const d = minY - items[0].y; items.forEach(it => it.y += d); }
      const colX = isLeft ? pad + lw - 14 : W - pad - rw + 14;
      const edgeX = isLeft ? ox - 6 : ox + dw + 6;
      for (const it of items) {
        const path = document.createElementNS(NS, "path");
        path.setAttribute("d", `M${colX + (isLeft ? 6 : -6)},${it.y} L${edgeX},${it.y} L${it.p[0]},${it.p[1]}`);
        path.setAttribute("fill", "none"); path.setAttribute("stroke", LEADER); path.setAttribute("stroke-width", "0.9");
        const dot = document.createElementNS(NS, "circle");
        dot.setAttribute("cx", it.p[0]); dot.setAttribute("cy", it.p[1]); dot.setAttribute("r", "2.6");
        dot.setAttribute("fill", "#fff"); dot.setAttribute("stroke", "#5E5E5E"); dot.setAttribute("stroke-width", "1.2");
        const tx = document.createElementNS(NS, "text");
        tx.setAttribute("x", colX + (isLeft ? 2 : -2)); tx.setAttribute("y", it.y); tx.setAttribute("dominant-baseline", "central");
        tx.setAttribute("text-anchor", isLeft ? "end" : "start"); tx.setAttribute("font-family", FONT);
        tx.setAttribute("font-size", "13"); tx.setAttribute("fill", INK);
        let label = it.text; while (measure(label) > 170 && label.length > 4) label = label.slice(0, -2);
        tx.textContent = label === it.text ? label : label.trimEnd() + "…";
        svg.append(path, dot, tx);
        it.bottom = it.y + 10;
      }
      return items.length ? Math.max(...items.map(i => i.bottom)) : 0;
    };
    const bottom = Math.max(H0, placeColumn(left, true), placeColumn(right, false));
    svg.setAttribute("viewBox", `0 0 ${W} ${Math.ceil(bottom + pad)}`);
    svg.setAttribute("width", W); svg.setAttribute("height", Math.ceil(bottom + pad));
    svg.setAttribute("font-family", FONT);
    svg.removeAttribute("style");
    return new XMLSerializer().serializeToString(svg);
  }

  // ------------------------------------------------------------------ Mermaid
  const MERMAID_CLASSES = {
    primary: RAMPS.purple, accent: RAMPS.teal, good: RAMPS.green, warn: RAMPS.amber, danger: RAMPS.red,
    info: RAMPS.blue, highlight: RAMPS.coral, muted: RAMPS.gray,
  };
  const SHAPE_OPEN = {"[": "]", "{": "}", "(": ")"};
  function quoteLabels(line){
    // A[text with (brackets)] -> A["text with (brackets)"]: unquoted labels with special characters break Mermaid
    return line.replace(/(\b[A-Za-z][\w-]*)(\[|\{|\((?![\[(]))(?!")(.*?)(\]|\}|\))(?=\s*(?:;|$|-->|---|==>|-\.|--\s*["|]|&|:::))/g,
      (m, id, open, text, close) => {
        if (SHAPE_OPEN[open] !== close || !/[()[\]{}<>#;:"]/.test(text)) return m;
        return `${id}${open}"${text.replace(/"/g, "#quot;")}"${close}`;
      });
  }
  function mermaidSource(code){
    const names = new Set(Object.keys(MERMAID_CLASSES));
    const out = [];
    for (const l of code.split("\n")) {
      if (/^\s*%%\{/.test(l) || /^\s*(classDef|linkStyle)\s/i.test(l)) continue;
      const st = l.match(/^\s*style\s+([\w,\s]+?)\s+(\w+)\s*;?\s*$/i);
      if (st && names.has(st[2])) { out.push(`  class ${st[1].replace(/\s+/g, "")} ${st[2]}`); continue; }
      if (/^\s*style\s/i.test(l)) continue;
      const cl = l.match(/^\s*class\s+[\w,]+\s+(\w+)\s*;?\s*$/);
      if (cl && !names.has(cl[1])) continue;
      out.push(quoteLabels(l));
    }
    const first = (out.find(l => l.trim()) || "").trim();
    if (/^(flowchart|graph)\b/i.test(first)) {
      for (const [k, r] of Object.entries(MERMAID_CLASSES)) out.push(`  classDef ${k} fill:${r.s50},stroke:${r.s600},color:${r.s800},stroke-width:1px`);
    }
    return out.join("\n");
  }
  const mermaidConfig = {
    startOnLoad: false, securityLevel: "strict", theme: "base", htmlLabels: false, fontFamily: FONT,
    flowchart: {htmlLabels: false, curve: "basis", padding: 14, nodeSpacing: 46, rankSpacing: 54, useMaxWidth: true, diagramPadding: 12},
    sequence: {useMaxWidth: true, actorMargin: 60, boxMargin: 8, mirrorActors: false},
    timeline: {useMaxWidth: true}, mindmap: {useMaxWidth: true, padding: 14},
    themeVariables: {
      fontFamily: FONT, fontSize: "14px",
      primaryColor: RAMPS.purple.s50, primaryBorderColor: RAMPS.purple.s600, primaryTextColor: RAMPS.purple.s800,
      secondaryColor: RAMPS.teal.s50, secondaryBorderColor: RAMPS.teal.s600, secondaryTextColor: RAMPS.teal.s800,
      tertiaryColor: "#FAFAF9", tertiaryBorderColor: "#D1D1D1", tertiaryTextColor: INK,
      lineColor: "#8A8A86", textColor: INK, mainBkg: RAMPS.purple.s50, nodeBorder: RAMPS.purple.s600,
      clusterBkg: "#FAFAF9", clusterBorder: "#D1D1D1", edgeLabelBackground: "#FFFFFF", titleColor: INK,
      actorBkg: RAMPS.purple.s50, actorBorder: RAMPS.purple.s600, actorTextColor: RAMPS.purple.s800, signalColor: "#5E5E5E",
      noteBkgColor: RAMPS.amber.s50, noteBorderColor: RAMPS.amber.s600, noteTextColor: RAMPS.amber.s800,
      ...Object.fromEntries(SERIES.flatMap((k, i) => [[`cScale${i}`, RAMPS[k].s100], [`cScaleLabel${i}`, RAMPS[k].s800]])),
      pie1: RAMPS.purple.s400, pie2: RAMPS.teal.s400, pie3: RAMPS.coral.s400, pie4: RAMPS.blue.s400, pie5: RAMPS.amber.s400,
      pie6: RAMPS.pink.s400, pie7: RAMPS.green.s400, pieStrokeColor: "#FFFFFF", pieOuterStrokeWidth: "0px",
    },
  };
  function polishMermaid(svgText){
    const doc = new DOMParser().parseFromString(svgText, "image/svg+xml"); const svg = doc.documentElement;
    svg.querySelectorAll(".node rect, .node .basic.label-container, rect.basic").forEach(r => { r.setAttribute("rx", "8"); r.setAttribute("ry", "8"); });
    svg.querySelectorAll(".node rect, .node circle, .node polygon, .node path").forEach(n => n.style.strokeWidth = "1px");
    svg.querySelectorAll(".edgePath path, .flowchart-link, path.relation").forEach(p => { p.style.strokeWidth = "1.3px"; });
    svg.querySelectorAll(".edgeLabel rect, .labelBkg").forEach(r => { r.setAttribute("rx", "4"); r.style.opacity = "1"; });
    svg.querySelectorAll(".cluster rect").forEach(r => { r.setAttribute("rx", "12"); r.setAttribute("ry", "12"); r.style.strokeDasharray = "4 3"; });
    svg.querySelectorAll(".nodeLabel, .node text, .label text").forEach(t => { t.style.fontWeight = "500"; });
    // Mermaid 10 escapes "<" twice when HTML labels are off, so "n <= 1" would read "n &lt;= 1"
    const ENT = {"&lt;": "<", "&gt;": ">", "&amp;": "&", "&quot;": '"', "&#39;": "'", "&#60;": "<", "&#62;": ">"};
    const walk = doc.createTreeWalker(svg, NodeFilter.SHOW_TEXT);
    for (let n = walk.nextNode(); n; n = walk.nextNode()) if (/&(lt|gt|amp|quot|#39|#60|#62);/.test(n.nodeValue))
      n.nodeValue = n.nodeValue.replace(/&(lt|gt|amp|quot|#39|#60|#62);/g, m => ENT[m]);
    return new XMLSerializer().serializeToString(svg);
  }

  // ------------------------------------------------------------------ Chart.js
  function styleChart(cfg){
    const type = cfg.type, data = cfg.data || {}, sets = data.datasets || [];
    const round = ["pie", "doughnut", "polarArea"].includes(type);
    sets.forEach((d, i) => {
      const r = RAMPS[SERIES[i % SERIES.length]];
      if (round) {
        const n = (d.data || []).length;
        d.backgroundColor = Array.from({length: n}, (_, j) => RAMPS[SERIES[j % SERIES.length]].s400);
        d.borderColor = "#FFFFFF"; d.borderWidth = 2; d.hoverOffset = 6;
      } else if (type === "line" || type === "radar") {
        d.borderColor = r.s400; d.backgroundColor = type === "radar" ? r.s400 + "33" : r.s400;
        d.pointBackgroundColor = "#FFFFFF"; d.pointBorderColor = r.s400; d.pointRadius = 3.5; d.pointHoverRadius = 5;
        d.borderWidth = 2.2; d.tension = d.tension ?? 0.3; if (type === "line" && d.fill === undefined) d.fill = false;
      } else if (type === "scatter" || type === "bubble") {
        d.backgroundColor = r.s400 + "B3"; d.borderColor = r.s600; d.borderWidth = 1;
      } else {
        d.backgroundColor = sets.length === 1 && (d.data || []).length <= 12 ? r.s400 : r.s400; d.borderColor = r.s400;
        d.borderWidth = 0; d.borderRadius = 6; d.borderSkipped = false; d.maxBarThickness = 64; d.categoryPercentage = 0.7;
      }
    });
    const o = cfg.options = cfg.options || {};
    const p = o.plugins = o.plugins || {};
    const t = p.title = p.title || {};
    if (t.text) Object.assign(t, {display: true, color: INK, font: {size: 15, weight: "600", family: FONT}, padding: {top: 4, bottom: 14}, align: "start"});
    p.legend = Object.assign(p.legend || {}, {display: round || sets.length > 1, position: round ? "right" : "top", align: "end",
      labels: {usePointStyle: true, pointStyle: "circle", boxWidth: 8, color: MUTED, font: {size: 12, family: FONT}, padding: 14}});
    p.tooltip = Object.assign(p.tooltip || {}, {backgroundColor: INK, padding: 10, cornerRadius: 6, titleFont: {family: FONT, weight: "600"}, bodyFont: {family: FONT}});
    if (!round && type !== "radar") {
      o.scales = o.scales || {};
      for (const ax of ["x", "y"]) {
        const a = o.scales[ax] = o.scales[ax] || {};
        a.grid = Object.assign(a.grid || {}, {color: "#EFEFED", drawTicks: false, display: ax === "y" || type === "scatter" || type === "bubble"});
        a.border = {display: false};
        a.ticks = Object.assign(a.ticks || {}, {color: MUTED, padding: 8, font: {size: 12, family: FONT}});
        if (a.title && a.title.text) a.title = Object.assign(a.title, {display: true, color: MUTED, font: {size: 12, family: FONT}});
      }
      if (type === "bar" && o.scales.y.beginAtZero === undefined) o.scales.y.beginAtZero = true;
    }
    o.layout = {padding: {top: 4, right: 12, bottom: 4, left: 4}};
    return cfg;
  }
  if (window.Chart) { Chart.defaults.font.family = FONT; Chart.defaults.color = MUTED; }

  return {RAMPS, FONT, beautifySvg, mermaidSource, mermaidConfig, polishMermaid, styleChart};
})();
