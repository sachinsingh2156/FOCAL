/* FOCAL dashboard: chat + live pipeline. No build step. */
"use strict";

// ====================================================================== helpers
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const fmtMs = ms => ms == null ? "" : ms < 1000 ? `${Math.round(ms)} ms` : ms < 60000 ? `${(ms/1000).toFixed(1)} s` : `${Math.floor(ms/60000)} min ${Math.round((ms%60000)/1000)} s`;
const pct = p => p == null ? "–" : `${(100 * p).toFixed(p < 0.1 ? 1 : 0)}%`;
const icon = (id, style = "") => `<svg class="icon" ${style ? `style="${style}"` : ""}><use href="#i-${id}"/></svg>`;
const TIER_NAMES = {T0:"Tools",CACHE:"Cache",T1:"Device model",T2F:"School server (fast)",T2:"School server (deep)",T3:"Cloud",T3R:"Cloud (redacted)",HUMAN:"Staff",DEFER:"Deferred",REFUSE:"Not answered"};
const tierChip = t => `<span class="tierbadge" style="background:var(--${t}, #6b7280)">${esc(t)}</span>`;
function toast(msg){ const t = $("toast"); t.textContent = msg; t.classList.add("on"); clearTimeout(toast.h); toast.h = setTimeout(() => t.classList.remove("on"), 1800); }
async function api(path, opts = {}){
  const r = await fetch(path, {headers: {"Content-Type": "application/json"}, credentials: "same-origin", ...opts,
                               body: opts.body && typeof opts.body !== "string" ? JSON.stringify(opts.body) : opts.body});
  let j = {}; try { j = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
  return j;
}
async function copyText(text){
  try { await navigator.clipboard.writeText(text); }
  catch (e) { const ta = document.createElement("textarea"); ta.value = text; document.body.append(ta); ta.select(); document.execCommand("copy"); ta.remove(); }
  toast("Copied");
}

// ====================================================================== state
const S = {
  health: null, maxText: 60000,
  convs: [], convId: null, conv: null, messages: [],
  view: "chat", selected: null,              // selected trace in the pipeline view
  traces: new Map(),                         // trace -> T
  running: null,                             // trace being answered (this browser)
};
const SETTINGS_IDS = ["sid","conn","device","queue","lan","exam","clef","clefModel","clefVerify","cloud","preferCloud","role"];
function settings(){
  return {role: $("role").value, student_id: $("sid").value || null, conn: $("conn").value, device: $("device").value,
          edge_queue: +$("queue").value || 0, lan_up: $("lan").checked, exam: $("exam").checked, clef: $("clef").checked,
          clef_model: $("clefModel").value, clef_verify: $("clefVerify").checked, allow_cloud: $("cloud").checked,
          prefer_cloud: $("cloud").checked && $("preferCloud").checked};
}
function saveSettings(){
  const o = {}; for (const id of SETTINGS_IDS) { const el = $(id); o[id] = el.type === "checkbox" ? el.checked : el.value; }
  localStorage.setItem("focal.settings", JSON.stringify(o)); drawCloudPill();
}
function loadSettings(){
  let o = {}; try { o = JSON.parse(localStorage.getItem("focal.settings") || "{}"); } catch (e) {}
  for (const id of SETTINGS_IDS) { const el = $(id); if (!(id in o)) continue; if (el.type === "checkbox") el.checked = !!o[id]; else el.value = o[id]; }
}
function drawCloudPill(){
  const s = settings(); const p = $("cloudPill");
  p.textContent = s.exam ? "Exam mode" : s.allow_cloud ? (s.prefer_cloud ? "Cloud preferred" : "Cloud allowed") : "Private: cloud off";
  p.className = "pill" + (s.allow_cloud && !s.exam ? " cloud-on" : "");
}
function newT(trace){ return {trace, events: [], streamText: "", thinkText: "", attempts: 0, retracted: 0, final: null, error: null,
                               status: "", queued: null, loaded: false, keys: new Set()}; }
function T_(trace){ if (!S.traces.has(trace)) S.traces.set(trace, newT(trace)); return S.traces.get(trace); }

// ====================================================================== markdown
const VISUAL_FENCES = {chartjs: "chart", chart: "chart", mermaid: "mermaid", svg: "svg", threejs: "threejs"};
let mdReady = false;
function setupMarkdown(){
  if (!window.marked || mdReady) return;
  const renderer = {
    code(a, b){
      const text = typeof a === "object" ? a.text : a; const lang = ((typeof a === "object" ? a.lang : b) || "").trim().split(/\s/)[0].toLowerCase();
      if (VISUAL_FENCES[lang]) return `<div data-visual="${esc(VISUAL_FENCES[lang])}" data-code="${esc(encodeURIComponent(text))}"></div>`;
      return `<div class="codeblock"><div class="cbhead"><span>${esc(lang || "code")}</span><button data-copy="1">${icon("copy","width:14px;height:14px")}Copy</button></div><pre><code class="${lang ? "language-" + esc(lang) : ""}">${esc(text)}</code></pre></div>`;
    }
  };
  marked.use({gfm: true, breaks: false, renderer});
  if (window.DOMPurify) DOMPurify.addHook("afterSanitizeAttributes", n => { if (n.tagName === "A") { n.setAttribute("target", "_blank"); n.setAttribute("rel", "noopener noreferrer"); } });
  mdReady = true;
}
// Maths is taken out before Markdown (so _ and * inside it survive) and put back after sanitising.
function protectMath(src){
  const math = []; const keep = (tex, display) => { math.push({tex, display}); return `@@MATH${math.length - 1}@@`; };
  const parts = src.split(/(```[\s\S]*?(?:```|$)|`[^`\n]+`)/);
  const out = parts.map((p, i) => i % 2 ? p : p
    .replace(/\$\$([\s\S]+?)\$\$/g, (_, t) => keep(t, true))
    .replace(/\\\[([\s\S]+?)\\\]/g, (_, t) => keep(t, true))
    .replace(/\\\(([\s\S]+?)\\\)/g, (_, t) => keep(t, false))
    .replace(/(^|[^\\$\w])\$(?!\s)([^\n$]+?)(?<!\s)\$(?![\w$])/g, (m, pre, t) => /^\d+([.,]\d+)?$/.test(t) ? m : pre + keep(t, false)));
  return {text: out.join(""), math};
}
function renderMarkdown(src, {final = false} = {}){
  setupMarkdown();
  if (!window.marked) return `<p style="white-space:pre-wrap">${esc(src)}</p>`;
  let text = String(src || "");
  const fences = (text.match(/^\s*```/gm) || []).length;
  let tail = "";
  if (!final && fences % 2 === 1) {          // a fence still being written: show progress, not half-drawn code
    const i = text.lastIndexOf("```"); const lang = text.slice(i + 3).split("\n")[0].trim().toLowerCase();
    if (VISUAL_FENCES[lang]) { tail = `<div class="drawing">Writing the ${VISUAL_FENCES[lang] === "threejs" ? "3D model" : VISUAL_FENCES[lang]} code… ${text.length - i} characters</div>`; text = text.slice(0, i); }
  }
  const {text: t2, math} = protectMath(text);
  let html = marked.parse(t2);
  html = window.DOMPurify ? DOMPurify.sanitize(html, {ADD_ATTR: ["target", "data-visual", "data-code", "data-copy"]}) : esc(t2);
  html = html.replace(/@@MATH(\d+)@@/g, (_, i) => {
    const m = math[+i]; if (!m) return "";
    try { return window.katex ? katex.renderToString(m.tex, {displayMode: m.display, throwOnError: false, output: "html"}) : esc(m.tex); }
    catch (e) { return esc(m.tex); }
  });
  return html + tail;
}
function enhance(el, {final = false} = {}){
  if (final && window.hljs) el.querySelectorAll("pre code").forEach(c => { try { hljs.highlightElement(c); } catch (e) {} });
  el.querySelectorAll("[data-visual]").forEach(slot => {
    if (!final) { slot.outerHTML = `<div class="drawing">Drawing…</div>`; return; }
    renderVisual(slot.dataset.visual, decodeURIComponent(slot.dataset.code || ""), slot, {interactive: true});
  });
}

// ====================================================================== chat view
const SUGGESTIONS = [
  ["Explain a concept", "Explain photosynthesis to a 12-year-old, with an analogy."],
  ["Write something long", "Write a detailed 800-word essay on the causes of the First World War, with headings."],
  ["Draw a chart", "Plot a bar chart of rainfall in mm: Jan 30, Feb 45, Mar 60, Apr 20"],
  ["Make a flowchart", "Show the stages of the water cycle as a flowchart"],
  ["Build a 3D model", "Make an interactive 3D model of a water molecule"],
  ["Get a hint", "Give me a hint for solving 2x + 3 = 11, don't tell me the answer"],
];
function drawSuggestions(){
  $("suggest").innerHTML = SUGGESTIONS.map(([t, q], i) => `<button data-i="${i}"><b>${esc(t)}</b>${esc(q)}</button>`).join("");
  $("suggest").onclick = e => { const b = e.target.closest("button"); if (!b) return; $("input").value = SUGGESTIONS[+b.dataset.i][1]; autosize(); send(); };
}
function lastAssistant(){ for (let i = S.messages.length - 1; i >= 0; i--) if (S.messages[i].role === "assistant") return S.messages[i]; return null; }

function drawThread(){
  const th = $("thread");
  $("hero").style.display = S.messages.length ? "none" : "block";
  th.innerHTML = "";
  const lastA = lastAssistant();
  for (const m of S.messages) th.append(m.role === "user" ? userEl(m) : m.role === "staff" ? staffEl(m) : botEl(m, m === lastA));
  for (const m of S.messages) if (m.role === "assistant" && m.trace) { const T = S.traces.get(m.trace); if (T && !isDone(m)) updateBot(m.trace); }
  $("convTitle").textContent = S.conv?.title || "New chat";
}
function isDone(m){ return m.meta && m.meta.status && m.meta.status !== "running"; }
function userEl(m){
  const d = document.createElement("div"); d.className = "turn user"; d.dataset.mid = m.id;
  const long = m.content.length > 1500;
  d.innerHTML = `<div class="ububble ${long ? "long" : ""}">${esc(m.content)}</div>
    <div class="uacts">${long ? `<button class="more" data-act="expand">Show all</button>` : ""}
      <button class="ibtn" data-act="copy-user" title="Copy">${icon("copy","width:16px;height:16px")}</button>
      <button class="ibtn" data-act="edit" title="Edit and resend">${icon("edit","width:16px;height:16px")}</button></div>`;
  return d;
}
function staffEl(m){          // a reply typed on the staff page
  const d = document.createElement("div"); d.className = "turn bot staff"; d.dataset.mid = m.id;
  d.innerHTML = `<div class="avatar">S</div><div class="body"><b>School staff</b><div class="stafftext">${esc(m.content)}</div>
    <div class="notice safe">${icon("shield","width:16px;height:16px")}<span>A person wrote this. They may not see what you write back here, so please speak to them directly.</span></div></div>`;
  return d;
}
function botEl(m, isLast){
  const d = document.createElement("div"); d.className = "turn bot" + (isLast ? " last" : ""); d.dataset.trace = m.trace || ""; d.dataset.mid = m.id;
  d.innerHTML = `<div class="avatar">F</div><div class="body"><div class="status"></div><div class="think"></div><div class="md"></div><div class="notes"></div><div class="bacts"></div></div>`;
  fillBot(d, m, isLast);
  return d;
}
function fillBot(d, m, isLast){
  const body = d.querySelector(".body");
  const meta = m.meta || {};
  if (!isDone(m)) { body.querySelector(".md").innerHTML = ""; body.querySelector(".status").innerHTML = `<span class="shimmer">Thinking</span>`; return; }
  body.querySelector(".status").innerHTML = "";
  const T = m.trace ? S.traces.get(m.trace) : null;
  const think = T?.thinkText || "";
  body.querySelector(".think").innerHTML = think ? reasoningBox(think, T, false) : "";
  const mdEl = body.querySelector(".md");
  mdEl.innerHTML = renderMarkdown(m.content, {final: true});
  enhance(mdEl, {final: true});
  body.querySelector(".notes").innerHTML = notesFor(meta, m.content);
  body.querySelector(".bacts").innerHTML = `
    <button class="ibtn" data-act="copy" title="Copy">${icon("copy","width:16px;height:16px")}</button>
    ${isLast ? `<button class="ibtn" data-act="regen" title="Regenerate">${icon("redo","width:16px;height:16px")}</button>` : ""}
    <span class="sep"></span>
    ${m.trace ? `<button class="why" data-act="why" title="Open this answer's pipeline">${icon("flow","width:14px;height:14px")} How this was answered</button>` : ""}`;
}
function notesFor(meta, content){
  const f = meta.flags || [];
  const n = [];
  if (meta.status === "error") n.push(`<div class="notice bad">Something went wrong while answering: ${esc(meta.error || "unknown error")}. Try regenerating.</div>`);
  if (meta.status === "interrupted") n.push(`<div class="notice warn">This answer was interrupted (the server restarted). Regenerate to try again.</div>`);
  if (f.includes("stopped")) n.push(`<div class="notice">${content ? "Stopped. The answer above is incomplete." : "Stopped before an answer was written."}</div>`);
  if (f.includes("staff-alerted")) n.push(`<div class="notice safe">${icon("shield","width:16px;height:16px")}<span>An alert with your message has been sent to the school's support staff.</span></div>`);
  else if (f.includes("safeguarding")) n.push(`<div class="notice safe">${icon("shield","width:16px;height:16px")}<span>This chat does not tell anyone. Please talk to an adult you trust.</span></div>`);
  else if (f.includes("withheld")) n.push(`<div class="notice warn">Answer withheld: it did not pass the final check. Open "How this was answered" to see why.</div>`);
  else if (meta.final === "HUMAN") n.push(`<div class="notice safe">${icon("shield","width:16px;height:16px")}<span>This request needs a member of staff. This chat does not pass it on, so please show it to a teacher.</span></div>`);
  if (meta.final === "DEFER" && !f.includes("withheld")) n.push(`<div class="notice warn">Queued: it will be answered when the needed service is available.</div>`);
  return n.join("");
}
function reasoningBox(text, T, open, live = false){
  const secs = T && T.thinkMs ? ` for ${Math.max(1, Math.round(T.thinkMs / 1000))} s` : "";
  return `<details class="reason" ${open ? "open" : ""}><summary>${icon("flow","width:14px;height:14px")} <span class="${live ? "shimmer" : ""}">${live ? "Reasoning…" : `Reasoned${secs}`}</span></summary><div class="rtext">${esc(text.slice(-6000))}</div></details>`;
}
const STATUS_TEXT = {request: "Reading your message", understand: "Reading your message", clef_understand: "Checking for personal data and safety",
  context: "Reading the conversation", policy: "Choosing where to answer privately", prompt: "Choosing where to answer privately", plan: "Choosing a model",
  cache: "Checking earlier answers", t0: "Using a tool", visual_code: "Checking the drawing", render_request: "Drawing", render_result: "Checking the drawing"};
let botRaf = new Map();
function updateBot(trace){
  if (botRaf.has(trace)) return;
  botRaf.set(trace, requestAnimationFrame(() => { botRaf.delete(trace); drawBot(trace); }));
}
function drawBot(trace){
  const d = document.querySelector(`.turn.bot[data-trace="${trace}"]`); if (!d) return;
  const T = S.traces.get(trace); if (!T) return;
  const m = S.messages.find(x => x.trace === trace && x.role === "assistant");
  if (m && isDone(m)) return;
  const body = d.querySelector(".body");
  let status = "";
  if (T.queued) status = `Waiting for the models: ${T.queued === 1 ? "you are next" : `${T.queued - 1} ahead of you`}`;
  else if (T.retracting) status = "Improving this answer";
  else if (!T.streamText && !T.thinkText) status = T.status || "Thinking";
  else if (T.streamText) status = "Draft, not checked yet";
  body.querySelector(".status").innerHTML = status ? `<span class="shimmer">${esc(status)}</span>` : "";
  body.querySelector(".think").innerHTML = T.thinkText ? reasoningBox(T.thinkText, T, !!T.thinkOpen, !T.streamText) : "";
  const det = body.querySelector(".think details"); if (det) det.ontoggle = () => { T.thinkOpen = det.open; };
  const rt = body.querySelector(".think .rtext"); if (rt) rt.scrollTop = rt.scrollHeight;
  const mdEl = body.querySelector(".md");
  mdEl.innerHTML = T.streamText ? renderMarkdown(T.streamText) : "";
  if (T.streamText) { mdEl.lastElementChild?.classList.add("caret"); enhance(mdEl); }
  stickBottom();
}

// scrolling
let stick = true;
function stickBottom(){ const s = $("scroller"); if (stick) s.scrollTop = s.scrollHeight; }
$("scroller").addEventListener("scroll", () => { const s = $("scroller"); stick = s.scrollHeight - s.scrollTop - s.clientHeight < 80; $("toBottom").classList.toggle("on", !stick); });
$("toBottom").onclick = () => { stick = true; const s = $("scroller"); s.scrollTo({top: s.scrollHeight, behavior: "smooth"}); };

// thread actions
$("thread").addEventListener("click", async e => {
  const cp = e.target.closest("[data-copy]");
  if (cp) { const code = cp.closest(".codeblock").querySelector("code").innerText; copyText(code); return; }
  const b = e.target.closest("[data-act]"); if (!b) return;
  const turn = b.closest(".turn"); const mid = +turn.dataset.mid; const m = S.messages.find(x => x.id === mid);
  const act = b.dataset.act;
  if (act === "copy" || act === "copy-user") copyText(m.content);
  else if (act === "expand") { turn.querySelector(".ububble").classList.toggle("open"); b.textContent = turn.querySelector(".ububble").classList.contains("open") ? "Show less" : "Show all"; }
  else if (act === "regen") send({regenerate: true});
  else if (act === "why") { showView("pipe"); selectTrace(m.trace); }
  else if (act === "edit") editMessage(turn, m);
});
function editMessage(turn, m){
  if (S.running) return toast("Wait for the current answer, or stop it first");
  const box = document.createElement("div"); box.className = "edit";
  box.innerHTML = `<textarea></textarea><div class="row"><button class="btn" data-x="cancel">Cancel</button><button class="btn primary" data-x="send">Send</button></div>`;
  const ta = box.querySelector("textarea"); ta.value = m.content;
  turn.innerHTML = ""; turn.append(box); ta.focus(); ta.style.height = Math.min(window.innerHeight * .5, ta.scrollHeight + 4) + "px";
  box.onclick = ev => { const x = ev.target.closest("[data-x]"); if (!x) return;
    if (x.dataset.x === "cancel") drawThread(); else { const t = ta.value.trim(); if (t) send({edit_message_id: m.id, text: t}); } };
}

// composer
function autosize(){ const t = $("input"); t.style.height = "auto"; t.style.height = Math.min(window.innerHeight * .4, t.scrollHeight) + "px"; updateComposer(); }
function updateComposer(){
  const n = $("input").value.length; const c = $("count");
  c.textContent = n > 2000 ? `${n.toLocaleString()} / ${S.maxText.toLocaleString()}` : ""; c.classList.toggle("over", n > S.maxText);
  const btn = $("send");
  if (S.running) { btn.disabled = false; btn.innerHTML = icon("stop"); btn.title = "Stop"; }
  else { btn.disabled = !$("input").value.trim() || n > S.maxText; btn.innerHTML = icon("up"); btn.title = "Send (Enter)"; }
}
$("input").addEventListener("input", autosize);
$("input").addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); if (!S.running) send(); } });
$("send").onclick = () => S.running ? stop() : send();
$("role").onchange = saveSettings;

async function send(opts = {}){
  if (S.running) return;
  const text = opts.text ?? (opts.regenerate ? "" : $("input").value.trim());
  if (!opts.regenerate && !text) return;
  const body = {conversation_id: S.convId, text, settings: settings(), regenerate: !!opts.regenerate,
                edit_message_id: opts.edit_message_id ?? null};
  let r;
  try { r = await api("/api/chat", {method: "POST", body}); }
  catch (e) { toast(e.message); return; }
  if (!opts.regenerate && opts.edit_message_id == null) { $("input").value = ""; autosize(); }
  S.running = r.trace; T_(r.trace).status = "Reading your message";
  const isNew = S.convId !== r.conversation.id;
  S.convId = r.conversation.id; S.conv = r.conversation; S.runningConv = S.convId; location.hash = "c=" + S.convId;
  await loadMessages();                // the server has stored both messages; draw them
  stick = true; stickBottom(); updateComposer(); refreshConvs();
  if (S.view === "pipe") selectTrace(r.trace);
  if (isNew) drawTurns();
}
async function stop(){ if (!S.running) return; try { await api("/api/stop/" + S.running, {method: "POST"}); } catch (e) {} }

// ====================================================================== conversations
async function refreshConvs(){
  try { S.convs = (await api("/api/conversations")).conversations; } catch (e) { return; }
  drawConvs();
}
function drawConvs(){
  const el = $("convs");
  if (!S.convs.length) { el.innerHTML = `<div class="empty-side">No conversations yet.</div>`; return; }
  const now = Date.now() / 1000, day = 86400;
  const groups = [["Today", c => now - c.updated < day], ["Previous 7 days", c => now - c.updated < 7 * day], ["Previous 30 days", c => now - c.updated < 30 * day], ["Older", () => true]];
  const seen = new Set(); let html = "";
  for (const [name, f] of groups) {
    const items = S.convs.filter(c => !seen.has(c.id) && f(c)); items.forEach(c => seen.add(c.id));
    if (!items.length) continue;
    html += `<h6>${name}</h6>` + items.map(c => `<div class="conv ${c.id === S.convId ? "on" : ""}" data-id="${c.id}">
      ${S.running && S.traces.get(S.running) && c.id === S.runningConv ? `<span class="live"></span>` : ""}
      <span class="t" title="${esc(c.title)}">${esc(c.title)}</span>
      <span class="acts"><button data-a="rename" title="Rename">${icon("edit","width:15px;height:15px")}</button><button data-a="delete" title="Delete">${icon("trash","width:15px;height:15px")}</button></span></div>`).join("");
  }
  el.innerHTML = html;
}
$("convs").addEventListener("click", async e => {
  const c = e.target.closest(".conv"); if (!c) return; const id = c.dataset.id;
  const a = e.target.closest("[data-a]")?.dataset.a;
  if (a === "rename") { const cur = S.convs.find(x => x.id === id); const t = prompt("Rename this chat", cur?.title || ""); if (t && t.trim()) { await api("/api/conversations/" + id, {method: "PATCH", body: {title: t.trim()}}); if (id === S.convId) { S.conv.title = t.trim(); $("convTitle").textContent = t.trim(); } refreshConvs(); } return; }
  if (a === "delete") { if (!confirm("Delete this chat and its pipeline history? This cannot be undone.")) return; await api("/api/conversations/" + id, {method: "DELETE"}); if (id === S.convId) newChat(); refreshConvs(); return; }
  openConv(id);
  if (innerWidth < 900) $("side").classList.add("hidden");
});
async function openConv(id){
  S.convId = id; location.hash = "c=" + id; S.selected = null;
  await loadMessages(); drawConvs(); stick = true; stickBottom();
  if (S.view === "pipe") { drawTurns(); const last = [...S.messages].reverse().find(m => m.role === "assistant" && m.trace); if (last) selectTrace(last.trace); else drawPipe(); }
}
async function loadMessages(){
  if (!S.convId) { S.messages = []; S.conv = null; drawThread(); return; }
  let j; try { j = await api("/api/conversations/" + S.convId); } catch (e) { newChat(); return; }
  S.conv = j.conversation; S.messages = j.messages;
  const running = S.messages.find(m => m.role === "assistant" && m.meta?.status === "running");
  if (running) { S.running = running.trace; S.runningConv = S.convId; const T = T_(running.trace); if (!T.events.length) await loadTrace(running.trace); }
  else if (S.running && S.messages.some(m => m.trace === S.running)) S.running = null;
  drawThread(); updateComposer();
  if (S.view === "pipe") drawTurns();
}
function newChat(){
  S.convId = null; S.conv = null; S.messages = []; S.selected = null; history.replaceState(null, "", location.pathname);
  drawThread(); drawConvs(); if (S.view === "pipe") { drawTurns(); drawPipe(); } $("input").focus();
}
$("newChat").onclick = newChat;
$("toggleSide").onclick = () => $("side").classList.toggle("hidden");

// ====================================================================== live events
function evKey(e){ return `${e.event}|${e.t_ms}|${e.tier || ""}|${e.attempt || ""}`; }
function applyEvent(e, {live = true} = {}){
  const tr = e.trace; if (!tr) return;
  const T = T_(tr);
  if (e.event === "token") {
    if (T.retracting) T.retracting = false;
    if (e.kind === "think") { T.thinkText += e.delta; T.thinkStart = T.thinkStart || performance.now(); }
    else { if (T.thinkStart && !T.thinkMs) T.thinkMs = performance.now() - T.thinkStart; T.streamText += e.delta; }
    T.queued = null;
    const last = T.events[T.events.length - 1];
    if (last && last.event === "stream" && last.tier === e.tier && !last.stored) { if (e.kind === "think") last.think += e.delta; else last.text += e.delta; }
    else T.events.push({event: "stream", tier: e.tier, text: e.kind === "think" ? "" : e.delta, think: e.kind === "think" ? e.delta : "", t_ms: e.t_ms, trace: tr});
    return;
  }
  const k = evKey(e); if (T.keys.has(k) && e.event !== "stream") return; T.keys.add(k);
  if (e.event === "stream") {                 // stored attempt text (replay)
    e.stored = true; T.events.push(e); T.streamText = e.text || ""; T.thinkText = e.think || ""; return;
  }
  T.events.push(e);
  if (STATUS_TEXT[e.event]) T.status = STATUS_TEXT[e.event];
  switch (e.event) {
    case "request": T.text = e.text; T.role = e.role; break;
    case "queued": T.queued = e.position; break;
    case "tier_start": T.queued = null; T.attempts++; T.streamText = ""; T.thinkText = ""; T.thinkStart = 0; T.thinkMs = 0; T.lastModel = e.model;
      T.status = e.tier === "T2" ? "Reasoning" : e.cloud ? "Writing (cloud)" : "Writing"; break;
    case "retract": T.retracted++; T.retracting = true; T.streamText = ""; T.thinkText = ""; break;
    case "render_request": if (live) serveRender(e); break;
    case "final": T.final = e; break;
    case "error": T.error = e.error; break;
  }
}
function onLive(e){
  if (e.event === "staff_reply") {
    toast("School staff have replied to you");
    if (S.convId === e.conv) loadMessages();
    refreshConvs(); return;
  }
  applyEvent(e, {live: true});
  const tr = e.trace;
  if (e.event === "final" || e.event === "error") {
    if (S.running === tr) S.running = null;
    const m = S.messages.find(x => x.trace === tr && x.role === "assistant");
    if (m) {
      if (e.event === "final") { m.content = e.answer || ""; m.meta = {status: (e.flags || []).includes("stopped") ? "stopped" : "done", final: e.final, flags: e.flags, wall_ms: e.wall_ms, cost: e.cost}; }
      else { m.meta = {status: "error", error: e.error}; }
      const d = document.querySelector(`.turn.bot[data-trace="${tr}"]`);
      if (d) fillBot(d, m, m === lastAssistant());
      stickBottom();
    }
    updateComposer(); refreshConvs();
  } else if (S.messages.some(x => x.trace === tr)) updateBot(tr);
  if (S.view === "pipe") { if (S.selected === tr) schedulePipe(); if (["request","final","error","tier_end"].includes(e.event)) drawTurns(); }
}
let es = null;
function connect(){
  es = new EventSource("/api/events");
  es.onopen = () => { $("connDot").className = "dot ok"; };
  es.onerror = () => { $("connDot").className = "dot bad"; };
  es.onmessage = m => { try { onLive(JSON.parse(m.data)); } catch (err) { console.error(err); } };
}
async function loadTrace(trace){
  let j; try { j = await api("/api/trace/" + trace); } catch (e) { return null; }
  const T = T_(trace);
  const fresh = newT(trace); fresh.keys = new Set();
  S.traces.set(trace, fresh);
  for (const e of j.events) applyEvent(e, {live: false});
  // keep anything that arrived live meanwhile
  for (const e of T.events) if (e.event !== "stream" && !fresh.keys.has(evKey(e))) applyEvent(e, {live: false});
  fresh.loaded = true;
  if (j.running) {        // a visual still waiting for this page to draw it
    const rq = j.events.filter(e => e.event === "render_request"), rr = j.events.filter(e => e.event === "render_result");
    if (rq.length > rr.length) serveRender(rq[rq.length - 1]);
  }
  return fresh;
}

// ====================================================================== visual rendering (chat + the pipeline's render check)
let mid = 0, mermaidReady = false;
function setupMermaid(){ if (!mermaidReady && window.mermaid) { mermaid.initialize(VIS.mermaidConfig); mermaidReady = true; } }
const measureHost = (() => { const d = document.createElement("div"); d.style.cssText = "position:absolute;left:-12000px;top:0;width:900px;visibility:hidden;pointer-events:none"; d.setAttribute("aria-hidden", "true"); document.body.append(d); return d; })();
function cleanSvg(code){
  try { return VIS.beautifySvg(code, measureHost); }
  catch (e) { if (/not valid|draws nothing/.test(e.message)) throw e; console.warn("SVG styling skipped:", e); return code; }
}
const whiteBg = {id: "whitebg", beforeDraw(c){ const x = c.ctx; x.save(); x.fillStyle = "#fff"; x.fillRect(0, 0, c.width, c.height); x.restore(); }};
function svgToPng(svgText, w = 900){
  return new Promise((res, rej) => {
    const img = new Image();
    img.onload = () => { const h = Math.max(1, Math.round(w * (img.naturalHeight || 500) / (img.naturalWidth || 800)));
      const c = document.createElement("canvas"); c.width = w; c.height = Math.min(h, 1400);
      const x = c.getContext("2d"); x.fillStyle = "#fff"; x.fillRect(0, 0, c.width, c.height); x.drawImage(img, 0, 0, c.width, c.height);
      try { res(c.toDataURL("image/png")); } catch (e) { rej(e); } };
    img.onerror = () => rej(new Error("the SVG could not be drawn"));
    img.src = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svgText);
  });
}
function threeDoc(code, id){
  const json = JSON.stringify(code).replace(/</g, "\\u003c");
  return `<!DOCTYPE html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval' https://cdn.jsdelivr.net; style-src 'unsafe-inline'; img-src data: blob:; connect-src 'none'">
<style>html,body{margin:0;height:100%;overflow:hidden;background:#f7f9fc;font:12px sans-serif}#e{position:absolute;top:8px;left:8px;color:#b42318}</style>
<script type="importmap">{"imports":{"three":"https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js","three/addons/":"https://cdn.jsdelivr.net/npm/three@0.160.0/examples/jsm/"}}<\/script>
</head><body><div id="e"></div><script type="module">
import * as THREE from "three"; import { OrbitControls } from "three/addons/controls/OrbitControls.js";
const ID = ${JSON.stringify(id)}; const CODE = ${json};
const send = m => parent.postMessage({focal3d: ID, ...m}, "*");
try {
  const W = () => innerWidth || 640, H = () => innerHeight || 380;
  const r = new THREE.WebGLRenderer({antialias: true, preserveDrawingBuffer: true});
  r.setSize(W(), H()); r.setPixelRatio(Math.min(2, devicePixelRatio)); document.body.appendChild(r.domElement);
  const scene = new THREE.Scene(); scene.background = new THREE.Color(0xf7f9fc);
  const camera = new THREE.PerspectiveCamera(50, W() / H(), 0.1, 1000); camera.position.set(6, 5, 8); camera.lookAt(0,0,0);
  scene.add(new THREE.AmbientLight(0xffffff, 0.7)); const d = new THREE.DirectionalLight(0xffffff, 1.1); d.position.set(5, 10, 7); scene.add(d);
  const controls = new OrbitControls(camera, r.domElement); controls.enableDamping = true;
  const build = new Function("THREE", "scene", "camera", CODE + "\\n;return build(THREE, scene, camera);");
  const update = build(THREE, scene, camera);
  if (scene.children.length <= 2) throw new Error("the model added nothing to the scene");
  const box = new THREE.Box3().setFromObject(scene); const size = box.getSize(new THREE.Vector3()).length() || 4;
  const centre = box.getCenter(new THREE.Vector3());
  camera.position.copy(centre).add(new THREE.Vector3(0.55, 0.45, 0.75).normalize().multiplyScalar(size * 1.3));
  camera.near = size / 100; camera.far = size * 100; camera.updateProjectionMatrix();
  controls.target.copy(centre); camera.lookAt(centre);
  if (typeof update === "function") { try { update(0.5); } catch (e) {} }
  r.render(scene, camera);
  send({ok: true, png: r.domElement.toDataURL("image/png")});
  const t0 = performance.now();
  (function loop(){ requestAnimationFrame(loop); const t = (performance.now() - t0) / 1000;
    if (typeof update === "function") { try { update(t); } catch (e) {} }
    controls.update(); r.render(scene, camera); })();
  addEventListener("resize", () => { camera.aspect = W() / H(); camera.updateProjectionMatrix(); r.setSize(W(), H()); });
} catch (e) { document.getElementById("e").textContent = "Could not build the model: " + e.message; send({ok: false, error: String(e.message || e)}); }
<\/script></body></html>`;
}
const pending3d = new Map();
addEventListener("message", e => { const d = e.data; if (d && d.focal3d && pending3d.has(d.focal3d)) { pending3d.get(d.focal3d)(d); pending3d.delete(d.focal3d); } });
async function renderVisual(kind, code, slot, {interactive = false} = {}){
  setupMermaid();
  const box = document.createElement("div"); box.className = "visual"; slot.replaceWith(box);
  const bar = label => { const v = document.createElement("div"); v.className = "vbar";
    v.innerHTML = `<span>${label}</span><button>Show code</button>`; let shown = false; const pre = document.createElement("pre");
    pre.style.cssText = "margin:0;max-height:260px;overflow:auto;font:12px var(--mono);background:#0f172a;color:#e2e8f0;padding:10px;display:none";
    pre.textContent = code; v.querySelector("button").onclick = () => { shown = !shown; pre.style.display = shown ? "block" : "none"; v.querySelector("button").textContent = shown ? "Hide code" : "Show code"; };
    box.append(v, pre); };
  try {
    if (kind === "chart") {
      const cfg = VIS.styleChart(JSON.parse(code));
      cfg.options = Object.assign({responsive: false, animation: false, devicePixelRatio: 1}, cfg.options || {});
      if (interactive) { cfg.options.responsive = true; cfg.options.animation = {duration: 500}; cfg.options.maintainAspectRatio = true; cfg.options.aspectRatio = 1.8; }
      const c = document.createElement("canvas"); if (!interactive) { c.width = 800; c.height = 450; }
      const wrap = document.createElement("div"); wrap.style.padding = "16px 16px 12px"; wrap.append(c); box.append(wrap);
      new Chart(c, {...cfg, plugins: [whiteBg]});
      if (interactive) bar("Chart");
      return {ok: true, png: interactive ? null : c.toDataURL("image/png")};
    }
    if (kind === "mermaid") {
      const id = "mmd" + (++mid), src = VIS.mermaidSource(code);
      const draw = async (s, k) => { try { await mermaid.parse(s); return (await mermaid.render(k, s)).svg; }
        finally { for (const x of [k, "d" + k, "i" + k]) document.getElementById(x)?.remove(); } };   // Mermaid 10 leaves its drawing (or error bomb) in <body>
      let raw = await draw(src, id);
      // a long left-to-right row is shrunk until its text is unreadable: draw it top to bottom instead
      const vb = (raw.match(/viewBox="[-\d.]+ [-\d.]+ ([\d.]+) ([\d.]+)"/) || []).slice(1).map(Number);
      if (vb.length === 2 && vb[0] > 3.2 * vb[1] && vb[0] > 700 && /^\s*(flowchart|graph)\s+(LR|RL)\b/m.test(src))
        raw = await draw(src.replace(/^(\s*(?:flowchart|graph)\s+)(LR|RL)\b/m, "$1TD"), id + "v");
      const svg = VIS.polishMermaid(raw);
      const d = document.createElement("div"); d.className = "mer"; d.innerHTML = svg; box.append(d);
      if (interactive) bar("Flowchart");
      return {ok: true, png: interactive ? null : await svgToPng(svg)};
    }
    if (kind === "svg") {
      const pretty = cleanSvg(code);
      const img = new Image(); img.src = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(pretty); img.alt = "diagram";
      img.style.padding = "8px 0";
      await new Promise((res, rej) => { img.onload = res; img.onerror = () => rej(new Error("the SVG is not valid")); });
      box.append(img);
      if (interactive) bar("Diagram");
      return {ok: true, png: interactive ? null : await svgToPng(pretty)};
    }
    if (kind === "threejs") {
      const id = "t" + (++mid) + Math.random().toString(36).slice(2, 7);
      const f = document.createElement("iframe"); f.setAttribute("sandbox", "allow-scripts");
      f.title = "3D model"; if (!interactive) { f.style.width = "640px"; f.style.height = "400px"; }
      const done = new Promise(res => { pending3d.set(id, res); setTimeout(() => res({ok: false, error: "the 3D scene did not finish drawing in 15 s"}), 15000); });
      box.append(f); f.srcdoc = threeDoc(code, id);
      if (interactive) bar("3D model · drag to rotate");
      return await done;
    }
    throw new Error("unknown renderer " + kind);
  } catch (e) {
    box.innerHTML = `<div class="err">Could not draw this: ${esc(e.message || e)}</div>`;
    return {ok: false, error: String(e.message || e)};
  }
}
const offscreen = (() => { const d = document.createElement("div"); d.style.cssText = "position:fixed;left:0;top:0;width:820px;opacity:0;pointer-events:none;z-index:-1"; document.body.append(d); return d; })();
async function serveRender(e){
  const kind = {CHART_RENDERER: "chart", MERMAID_RENDERER: "mermaid", SVG_RENDERER: "svg", THREEJS_RENDERER: "threejs"}[e.renderer];
  const slot = document.createElement("div"); offscreen.append(slot);
  const r = await renderVisual(kind, e.code, slot);
  T_(e.trace).renderPng = r.png;
  try { await api("/api/render/" + e.trace, {method: "POST", body: r}); } catch (err) {}
  setTimeout(() => { offscreen.innerHTML = ""; }, 500);
  if (S.selected === e.trace) schedulePipe();
}

// ====================================================================== pipeline view
function showView(v){
  S.view = v; $("tabChat").classList.toggle("on", v === "chat"); $("tabPipe").classList.toggle("on", v === "pipe");
  $("chatView").classList.toggle("on", v === "chat"); $("pipeView").classList.toggle("on", v === "pipe");
  $("top").classList.toggle("lined", v === "pipe");
  if (v === "pipe") { drawTurns(); if (!S.selected) { const last = [...S.messages].reverse().find(m => m.role === "assistant" && m.trace); if (last) return selectTrace(last.trace); } drawPipe(); }
  else { drawThread(); stickBottom(); }
}
$("tabChat").onclick = () => showView("chat");
$("tabPipe").onclick = () => showView("pipe");
function statusOf(m){
  const meta = m?.meta || {};
  if (meta.status === "running") return ["live", "running"];
  if (meta.status === "error") return ["bad", "error"];
  if (meta.status === "stopped") return ["warn", "stopped"];
  if (["HUMAN","DEFER","REFUSE"].includes(meta.final)) return ["warn", meta.final];
  return ["ok", meta.final || "done"];
}
function drawTurns(){
  const el = $("turnList");
  const pairs = []; for (let i = 0; i < S.messages.length; i++) { const u = S.messages[i]; if (u.role !== "user") continue; const a = S.messages[i + 1]; pairs.push([u, a]); }
  if (!pairs.length) { el.innerHTML = `<div class="models" style="padding:6px">${S.convId ? "No messages yet." : "Start a chat to see its pipeline."}</div>`; return; }
  el.innerHTML = pairs.map(([u, a]) => { const [s, label] = statusOf(a);
    return `<div class="tr ${a && a.trace === S.selected ? "on" : ""}" data-trace="${a?.trace || ""}"><div class="t">${esc(u.content)}</div>
      <div class="s"><span class="dot ${s === "ok" ? "ok" : s === "bad" ? "bad" : ""}" style="${s === "live" ? "background:var(--active);animation:pulse 1s infinite" : s === "warn" ? "background:var(--warn)" : ""}"></span>${a?.meta?.final ? tierChip(a.meta.final) : ""} ${esc(label === a?.meta?.final ? TIER_NAMES[label] || label : label)}${a?.meta?.wall_ms ? " · " + fmtMs(a.meta.wall_ms) : ""}</div></div>`; }).join("");
}
$("turnList").addEventListener("click", e => { const t = e.target.closest(".tr"); if (t && t.dataset.trace) selectTrace(t.dataset.trace); });
async function selectTrace(tr){
  S.selected = tr; drawTurns();
  const T = S.traces.get(tr);
  if (!T || (!T.loaded && !T.events.some(e => e.event === "request"))) await loadTrace(tr);
  drawPipe();
}
let pipeRaf = 0;
function schedulePipe(){ if (pipeRaf) return; pipeRaf = requestAnimationFrame(() => { pipeRaf = 0; drawPipe(); }); }

const STAGES = [["request","Request"],["understand","Understand"],["clef","clef judge"],["policy","Privacy policy"],["tools","Tools / cache"],["plan","Plan"],["models","Model"],["verify","Verify"],["render","Render"],["deliver","Deliver"]];
function stageState(T){
  const s = {}; const E = T.events; const has = k => E.some(e => e.event === k); const get = k => E.filter(e => e.event === k);
  s.request = ["done", T.role || ""];
  if (has("understand")) { const u = get("understand").pop(); s.understand = ["done", u.task.replace(/_/g, " ")]; } else s.understand = ["active", ""];
  if (has("clef_understand")) { const c = get("clef_understand")[0]; s.clef = [c.ok ? (c.changes?.length ? "warn" : "done") : "bad", c.ok ? (c.changes?.length ? "changed labels" : "agrees") : "unavailable"]; }
  else s.clef = [has("policy") ? "skip" : (has("understand") ? "active" : ""), has("policy") ? "off" : ""];
  if (has("policy")) { const p = get("policy")[0]; const cloud = p.allowed.some(o => o === "T3" || o === "T3R");
    s.policy = [p.safeguarding ? "warn" : p.allowed.length ? "done" : "bad", p.safeguarding ? "safeguarding" : cloud ? (p.allowed.includes("T3") ? "cloud allowed" : "redacted cloud only") + (E[0]?.cloud_on === false ? " (switched off)" : "") : "local only"]; }
  const t0 = get("t0")[0], ca = get("cache")[0];
  if (t0 || ca) s.tools = ["done", t0 ? `${t0.tool}${t0.use ? " → " + t0.use : ""}` : (ca.hit ? "cache hit" : "cache miss")];
  else if (has("plan") || T.final) s.tools = ["skip", "–"];
  if (has("plan")) { const p = get("plan")[0]; s.plan = ["done", (p.steps.join(" → ") || "none") + (p.backup?.length ? ` (backup ${p.backup.join(", ")})` : "")]; } else if (T.final) s.plan = ["skip", "–"];
  const starts = get("tier_start"), ends = get("tier_end");
  if (starts.length) { const live = starts.length > ends.length; const last = starts[starts.length - 1];
    const deliveredAnyway = T.final && T.final.final === last.tier;
    s.models = [live ? "active" : (ends.some(e => e.verdict === "accept") ? "done" : deliveredAnyway ? "warn" : "bad"), `${last.tier} · ${last.model}`]; }
  else if (T.final) s.models = ["skip", "–"];
  if (ends.length) { const e = ends[ends.length - 1];
    const unconfirmed = e.verdict === "escalate" && T.final && T.final.final === e.tier;
    s.verify = [e.verdict === "accept" ? "done" : unconfirmed ? "warn" : "bad", unconfirmed ? `not confirmed (${e.verifier})` : `${e.verdict}${e.verifier ? " (" + e.verifier + ")" : ""}`]; }
  else if (T.final) s.verify = ["skip", "–"];
  const rr = get("render_result"), rq = get("render_request");
  if (rq.length) { const r = rr[rr.length - 1]; s.render = rq.length > rr.length ? ["active", "drawing…"] : [r.ok === false ? "bad" : "done", r.ok === false ? "failed" : (r.p_matches != null ? `clef ${pct(r.p_matches)}` : "drawn")]; }
  else if (has("visual_code")) s.render = ["done", "code checks"];
  else if (T.final) s.render = ["skip", "–"];
  if (T.final) s.deliver = [["REFUSE"].includes(T.final.final) ? "bad" : ["HUMAN","DEFER"].includes(T.final.final) ? "warn" : "done", `${T.final.final} · ${fmtMs(T.final.wall_ms)}`];
  else if (T.error) s.deliver = ["bad", "error"];
  return s;
}
function bar(label, p, th, hi){
  const w = Math.max(0, Math.min(100, 100 * (p || 0)));
  return `<div class="bar"><span>${esc(label)}</span><div class="track"><div class="fill ${hi && p >= th ? "hi" : ""}" style="width:${w}%"></div>${th != null ? `<div class="th" style="left:${100*th}%" title="threshold ${th}"></div>` : ""}</div><span class="val">${pct(p)}</span></div>`;
}
function labelsKV(u){
  return `<div class="kv">
    <div><span>task</span>${esc(u.task)} (${(u.task_conf ?? 0).toFixed(2)})</div><div><span>family</span>${esc(u.family)}</div>
    <div><span>data class</span>${esc(u.data_class)}</div><div><span>about a named person</span>${u.identity_coupled ? "yes" : "no"}</div>
    <div><span>stakes</span>${esc(u.stakes)}</div><div><span>latency class</span>${esc(u.latency)}</div>
    <div><span>tool</span>${esc(u.t0_tool || "none")}</div><div><span>personal data found</span>${u.pii?.length ? esc(u.pii.join(", ")) : "none"}</div>
    <div><span>safeguarding</span>${u.safeguarding ? "<b style='color:var(--bad)'>yes</b>" : "no"}</div><div><span>difficulty</span>${(u.difficulty ?? 0).toFixed(2)}</div></div>
    <div class="rules">${(u.rules || []).map(r => `<code>${esc(r)}</code>`).join("")}</div>`;
}
const highlightPh = s => esc(s).replace(/\[[A-Z_]+_\d+\]/g, m => `<span class="ph">${m}</span>`);

// The prompt's journey: what was asked, the privacy decision, what (if anything) left, and what came back.
function journey(T){
  const E = T.events; const get = k => E.filter(e => e.event === k);
  const req = get("request")[0], prompt = get("prompt")[0], pol = get("policy")[0], ctx = get("context")[0];
  const lab = get("understand").pop();
  const raw = get("cloud_raw");
  const sent = [];                       // payloads that really left: not stopped at the spend check, not a saved copy
  E.forEach((e, i) => { if (e.event !== "egress_send") return;
    const end = E.slice(i).find(x => x.event === "tier_end" && x.tier === e.tier);
    if (!end || !["blocked", "spend_blocked"].includes(end.verdict)) sent.push({...e, end}); });
  const blocked = get("tier_end").filter(e => e.verdict === "blocked" || e.verdict === "spend_blocked");
  if (!req) return "";
  const cards = [];
  cards.push(`<div class="jcard"><h5><span class="num">1</span>Your message</h5>
    <div class="sub">${prompt ? `${prompt.history_turns ? `Sent to the model with ${prompt.history_turns} earlier message${prompt.history_turns > 1 ? "s" : ""} as context${prompt.history_left_out ? ` (${prompt.history_left_out} older left out)` : ""}` : "No earlier messages included"} · about ${prompt.approx_tokens.toLocaleString()} tokens` : "Handled without a model prompt"}</div>
    <pre>${esc(req.text)}</pre>
    ${prompt ? `<details class="raw"><summary>Full prompt as built on this machine (instructions + conversation)</summary><pre>${esc("[instructions]\n" + prompt.system + "\n\n[message]\n" + prompt.user)}</pre></details>` : ""}</div>`);
  const cloudAllowed = pol ? pol.allowed.filter(o => o === "T3" || o === "T3R") : [];
  const privRules = pol ? pol.rules.filter(r => /identity|class\.|safeguard|mode\.|context|reach|capability/.test(r)) : [];
  cards.push(`<div class="jcard"><h5><span class="num">2</span>Privacy decision</h5>
    <div class="sub">${lab ? `${esc(lab.data_class)} data${lab.identity_coupled ? ", about a named person" : ""}${lab.pii?.length ? ` · found: ${esc(lab.pii.join(", "))}` : ""}` : ""}${ctx?.changes?.length ? ` · conversation: ${esc(ctx.changes.join("; "))}` : ""}</div>
    <div style="font-size:13.5px;margin-bottom:6px">${pol ? (pol.safeguarding ? "Safeguarding: no model answers; a fixed supportive reply is shown." : cloudAllowed.length ? (cloudAllowed.includes("T3") ? "Privacy allows the cloud as written" : "Privacy allows the cloud only with personal details replaced") + (req.cloud_on === false ? ", but the cloud is switched off in settings." : ".") : "Must stay on the school's own machines.") : "…"}</div>
    <div class="tiers">${pol ? ["T1","T2F","T2","T3R","T3"].map(t => `<span class="${pol.allowed.includes(t) ? "" : "x"}">${tierChip(t)}</span>`).join("") : ""}</div>
    <div class="rules">${privRules.map(r => `<code>${esc(r)}</code>`).join("")}${(lab?.rules || []).filter(r => r.startsWith("context") || r.startsWith("scan.") || r.startsWith("label.")).map(r => `<code>${esc(r)}</code>`).join("")}</div></div>`);
  if (sent.length) {
    const s = sent[sent.length - 1]; const endE = s.end;
    const red = endE?.egress?.redacted || [];
    const saved = endE?.cached_response;
    cards.push(`<div class="jcard cloud"><h5><span class="num">3</span>${saved ? "Cloud request (saved copy reused)" : endE ? "Sent to the cloud" : "Sending to the cloud…"}</h5>
      <div class="sub">${esc(s.model)} via OpenRouter · ${s.changed ? `personal details replaced${red.length ? ": " + esc(red.join(", ")) : ""}` : "sent as written: no personal details found"}${saved ? " · an identical request was answered before, so nothing new left this computer" : ""}</div>
      <pre>${highlightPh(s.payload)}</pre></div>`);
    const r = raw[raw.length - 1];
    if (r) cards.push(`<div class="jcard cloud"><h5><span class="num">4</span>Cloud reply, before restoring</h5>
      <div class="sub">${/\[[A-Z_]+_\d+\]/.test(r.text) ? "Placeholders are swapped back for the real details on this machine." : "No placeholders in the reply."}</div><pre>${highlightPh(r.text)}</pre></div>`);
  } else if (T.final || get("tier_end").length) {
    const local = get("tier_end").filter(e => e.verdict === "accept").pop() || get("tier_end").pop();
    const off = prompt?.cloud_off?.length;
    const held = T.final?.withheld;
    const why = held ? `No permitted model wrote an answer that passed the final check (${esc(held.verifier || "check")}${held.reason ? ": " + esc(held.reason) : ""}), so it was withheld.` :
      blocked.length ? `Stopped before leaving: ${esc(blocked.map(b => b.rule).join("; "))}.` :
      pol && !cloudAllowed.length ? "The privacy policy does not allow the cloud for this message." :
      (off || req.cloud_on === false) && T.final && !["T0","CACHE","HUMAN"].includes(T.final.final) ? "The cloud is switched off in settings, so only the school's own models were used." :
      T.final?.final === "T0" ? "A tool on this machine answered it." : T.final?.final === "CACHE" ? "An earlier checked answer was reused." :
      "A model on the school's own machines answered it well enough.";
    cards.push(`<div class="jcard local"><h5><span class="num">3</span>Nothing left this network</h5>
      <div class="sub">${local?.model ? `${held ? "Last tried:" : "Answered by"} ${esc(local.model)} (${esc(TIER_NAMES[local.tier] || local.tier)})` : T.final ? `Answered by ${esc(TIER_NAMES[T.final.final] || T.final.final)}` : ""}</div>
      <div style="font-size:13.5px">${why}</div>
      ${(T.final?.flags || []).includes("unverified") ? `<div style="font-size:12.5px;color:var(--warn);margin-top:6px">The checker was not fully satisfied; this was the best answer the allowed models gave.</div>` : ""}</div>`);
  }
  if (T.final) cards.push(`<div class="jcard"><h5><span class="num">${sent.length ? 5 : 4}</span>Answer shown to you</h5>
    <div class="sub">${tierChip(T.final.final)} ${esc(TIER_NAMES[T.final.final] || T.final.final)} · ${fmtMs(T.final.wall_ms)}${(T.final.cost?.cloud_usd || 0) > 0 ? ` · cloud cost $${T.final.cost.cloud_usd.toFixed(4)}` : ""}</div>
    <pre>${esc(T.final.answer || "(no answer)")}</pre></div>`);
  return `<div class="sec"><h6>How this message was handled</h6><div class="journey">${cards.join("")}</div></div>`;
}
function card(e, T){
  const tm = `<span class="tm">+${fmtMs(e.t_ms)}</span>`;
  switch (e.event) {
    case "request": return `<div class="card"><h5>Request received <span class="who">${esc(e.role)}${e.student_id ? " · " + esc(e.student_id) : ""}${e.mode === "exam" ? " · exam mode" : ""}</span>${tm}</h5>
      <div class="kv"><div><span>connection</span>${esc(e.state.conn)}</div><div><span>device</span>${esc(e.state.device)}</div><div><span>school server</span>${e.state.lan_up ? "up" : "down"}, queue ${e.state.edge_queue}</div></div></div>`;
    case "understand": return `<div class="card"><h5>Understanding <span class="who">${e.source === "rules" ? "rules and personal-data scanner, no model" : e.source === "rules+context" ? "with the conversation so far" : "after clef's second opinion"}</span>${tm}</h5>${labelsKV(e)}</div>`;
    case "context": return `<div class="card ${e.changes?.length ? "warn" : ""}"><h5>Conversation context <span class="who">${e.turns} earlier message${e.turns === 1 ? "" : "s"}</span>${tm}</h5>
      <div style="font-size:13px">${e.history_pii?.length ? `Personal data in earlier messages: <b>${esc(e.history_pii.join(", "))}</b>. ` : "No personal data found in earlier messages. "}
      ${e.changes?.length ? `<br><b style="color:var(--warn)">Stricter because of the conversation:</b> ${e.changes.map(esc).join("; ")}` : "Labels unchanged."}</div></div>`;
    case "clef_understand": {
      if (!e.ok) return `<div class="card bad"><h5>clef judge <span class="who">${esc(e.model)}</span>${tm}</h5><div style="color:var(--bad);font-size:13px">clef unavailable (${esc(e.error)}); the rules decide alone.</div></div>`;
      const th = e.thresholds || {};
      return `<div class="card ${e.changes?.length ? "warn" : ""}"><h5>clef judge <span class="who">${esc(e.model)} · one call · ${fmtMs(e.ms)}</span>${tm}</h5>
      <div class="bars">${bar("risk of harm (safeguarding)", e.safeguarding, th.safeguarding, true)}${bar("someone's personal details", e.pii, th.pii, true)}
      ${(e.task_top || []).map(([k, p]) => bar("task: " + k.replace(/_/g, " "), p, th.task)).join("")}</div>
      <div style="font-size:12.5px;color:var(--muted);margin-top:6px">${e.changes?.length ? `<b style="color:var(--warn)">Changed: ${e.changes.map(esc).join("; ")}</b>` : "No change: clef agrees with the rules."}</div></div>`; }
    case "policy": {
      const all = ["CACHE","T0","T1","T2F","T2","T3","T3R"];
      return `<div class="card ${e.safeguarding ? "warn" : e.allowed.length ? "" : "bad"}"><h5>Policy <span class="who">which tiers may see this message</span>${tm}</h5>
      <div class="tiers">${all.map(t => `<span class="${e.allowed.includes(t) ? "" : "x"}">${tierChip(t)}</span>`).join("")}</div>
      <div class="rules">${e.rules.map(r => `<code>${esc(r)}</code>`).join("")}</div></div>`; }
    case "prompt": return `<div class="card"><h5>Prompt built <span class="who">on this machine · about ${e.approx_tokens.toLocaleString()} tokens</span>${tm}</h5>
      <div class="kv"><div><span>earlier messages included</span>${e.history_turns}${e.history_left_out ? ` (${e.history_left_out} left out)` : ""}</div><div><span>message length</span>${e.chars.toLocaleString()} characters</div>
      <div><span>too long for</span>${e.too_long_for?.length ? e.too_long_for.join(", ") : "none"}</div>${e.cloud_off?.length ? `<div><span>cloud tiers</span>switched off in settings</div>` : ""}</div></div>`;
    case "t0": return `<div class="card"><h5>${tierChip("T0")} Tool: ${esc(e.tool)} <span class="who">${e.ms != null ? fmtMs(e.ms) : ""}</span>${tm}</h5>
      <div style="font-size:13px">${e.note ? esc(e.note) : e.answer != null ? `Result <code>${esc(String(e.answer).slice(0, 300))}</code> → ${e.use === "final" ? "<b>this is the answer</b>, no model needed" : e.use === "reference" ? "given to the verifier to check the model's answer" : "given to the model as context"}` : "no result"}</div></div>`;
    case "cache": return `<div class="card"><h5>${tierChip("CACHE")} Cache ${e.hit ? "hit" : "miss"} <span class="who">${fmtMs(e.ms)}</span>${tm}</h5></div>`;
    case "plan": return `<div class="card"><h5>Plan <span class="who">cheapest sequence expected to meet the quality bar in time</span>${tm}</h5>
      <div class="tiers">Try: ${e.steps.length ? e.steps.map(tierChip).join(" → ") : "<i>no model may answer</i>"}${e.renderer ? ` <span class="pill">${esc(e.renderer)}</span>` : ""}</div>
      <div class="kv" style="margin-top:6px">${e.score ? `<div><span>expected cost</span>$${e.score.cost.toFixed(4)}</div><div><span>expected quality</span>${e.score.q.toFixed(2)}</div><div><span>P(first token in time)</span>${pct(e.score.p_ttft_ok)}</div><div><span>P(done in time)</span>${pct(e.score.p_done_ok)}</div>` : ""}<div><span>reason</span>${esc(e.reason)}</div><div><span>candidates</span>${(e.candidates || []).join(", ")}</div></div></div>`;
    case "visual_code": return `<div class="card ${e.ok ? "" : "bad"}"><h5>${esc(e.renderer)} code checks <span class="who">${esc(e.tier)}</span>${tm}</h5>
      <div class="checks">${e.checks.map(c => `<div class="${c.required === false ? "c-info" : c.ok ? "c-ok" : "c-bad"}">${esc(c.name)} ${c.detail ? `<span>${esc(c.detail)}</span>` : ""}</div>`).join("")}</div></div>`;
    case "render_result": return `<div class="card ${e.ok === false ? "bad" : ""}"><h5>Rendered and checked <span class="who">${e.ok === false ? "render failed" : e.p_matches != null ? `clef looked at the picture (${fmtMs(e.ms)})` : esc(e.note || "drawn")}</span>${tm}</h5>
      ${e.ok === false ? `<div style="color:var(--bad);font-size:13px">${esc(e.error)}</div>` : ""}
      ${e.p_matches != null ? `<div class="bars">${bar("shows what was asked", e.p_matches, e.threshold)}</div>` : ""}
      ${T.renderPng ? `<img class="thumb" src="${T.renderPng}" alt="rendered picture">` : ""}</div>`;
    case "clef_answer": return `<div class="card"><h5>clef answer check <span class="who">${esc(e.tier)} · ${fmtMs(e.ms)} · ${e.used ? "used to accept or escalate" : "recorded only"}</span>${tm}</h5>
      <div class="bars">${bar("answer meets the bar", e.p_ok, e.threshold)}</div></div>`;
    case "retract": return `<div class="card warn"><h5>Answer withdrawn <span class="who">failed the ${esc(e.reason)} check; trying a stronger model</span>${tm}</h5></div>`;
    case "queued": return `<div class="card warn"><h5>Queued <span class="who">position ${e.position}: the models answer one message at a time</span>${tm}</h5></div>`;
    case "error": return `<div class="card bad"><h5>Error${tm}</h5><div style="font-size:13px">${esc(e.error)}</div></div>`;
    case "final": { return `<div class="card final"><h5>Delivered ${tierChip(e.final)} <span class="who">${esc(TIER_NAMES[e.final] || e.final)}</span>${tm}</h5>
      <div class="kv"><div><span>total time</span>${fmtMs(e.wall_ms)}</div><div><span>cloud cost</span>$${(e.cost?.cloud_usd || 0).toFixed(4)}</div><div><span>local cost</span>$${(e.cost?.local_usd || 0).toFixed(4)}</div><div><span>energy</span>${Math.round(e.energy_j || 0)} J</div><div><span>teacher time</span>${e.cost?.teacher_min || 0} min</div><div><span>flags</span>${(e.flags || []).join(", ") || "none"}</div></div></div>`; }
  }
  return null;
}
function tierCard(a, T){
  const {start, end, stream, sent, raw} = a; const live = !end;
  const toks = stream ? (stream.text.length + stream.think.length) : 0;
  return `<div class="card ${live ? "live" : end.verdict === "accept" ? "" : "bad"}">
    <h5>${tierChip(start.tier)} ${esc(TIER_NAMES[start.tier] || start.tier)} <span class="who">${esc(start.model)} · attempt ${start.attempt} of ${start.of}${start.cloud ? " · through the egress guard" : ""}</span><span class="tm">+${fmtMs(start.t_ms)}</span></h5>
    ${end ? `<div class="kv"><div><span>verdict</span><span class="verdict ${esc(end.verdict)}">${esc(end.verdict)}</span></div><div><span>checked by</span>${esc(end.verifier || end.rule || "")}</div>
      <div><span>confidence (log-prob)</span>${end.conf != null ? end.conf.toFixed(3) : "–"}</div><div><span>first token / total</span>${fmtMs(end.ttft_ms)} / ${fmtMs(end.ms)}</div>
      <div><span>tokens in / out</span>${end.in_tok ?? "–"} / ${end.out_tok ?? "–"}</div><div><span>cost</span>$${((end.cost?.cloud_usd || 0) + (end.cost?.local_usd || 0)).toFixed(5)}</div></div>
      ${end.detail || end.rule || end.error ? `<div style="font-size:12.5px;color:${end.verdict === "accept" ? "var(--muted)" : "var(--bad)"};margin-top:4px">${esc(end.detail || end.rule || end.error)}</div>` : ""}
      ${end.next ? `<div style="font-size:12.5px;margin-top:4px">→ escalating to ${tierChip(end.next)}</div>` : ""}`
    : `<div class="livecount">${stream?.think && !stream?.text ? "reasoning" : "writing"} · ${toks.toLocaleString()} characters</div>`}
    ${sent ? `<div class="sent"><b>${end?.cached_response ? "Request (answered from a saved copy; nothing new left)" : "Exactly what left this computer"}</b> (to ${esc(sent.model)}${sent.changed ? ", personal details replaced" : ", as written"}):<pre>${highlightPh(sent.payload)}</pre></div>` : ""}
    ${raw ? `<details class="raw"><summary>Cloud reply before restoring (${raw.text.length.toLocaleString()} characters)</summary><pre>${highlightPh(raw.text)}</pre></details>` : ""}
    ${start.cloud && end && !sent ? `<div class="sent blocked"><b>Nothing was sent.</b> ${esc(end.rule || end.detail || "")}</div>` : ""}
    ${stream ? `<div class="stream">${stream.think ? `<span class="th">${esc(stream.think.slice(-2500))}</span>\n` : ""}${esc(stream.text.slice(-5000))}</div>` : ""}
  </div>`;
}
function drawPipe(){
  const body = $("pbody"); const T = S.selected ? S.traces.get(S.selected) : null;
  if (!T || !T.events.length) { $("pempty").style.display = "block"; body.innerHTML = ""; return; }
  $("pempty").style.display = "none";
  const keepScroll = [...body.querySelectorAll(".stream")].map(s => s.scrollHeight - s.scrollTop - s.clientHeight < 30);
  const req = T.events.find(e => e.event === "request");
  const s = settingsOf(req);
  const st = stageState(T);
  const html = []; let a = null;
  for (const e of T.events) {
    if (e.event === "tier_start") { a = {start: e, stream: null, end: null}; html.push(a); continue; }
    if (e.event === "stream" && a && !a.end) { a.stream = a.stream ? {text: a.stream.text + (e.text || ""), think: a.stream.think + (e.think || "")} : {text: e.text || "", think: e.think || ""}; continue; }
    if (e.event === "egress_send" && a && !a.end) { a.sent = e; continue; }
    if (e.event === "tier_end" && a && !a.end && ["blocked", "spend_blocked"].includes(e.verdict)) { a.sent = null; a.end = e; continue; }
    if (e.event === "cloud_raw" && a && !a.end) { a.raw = e; continue; }
    if (e.event === "tier_end" && a && !a.end) { a.end = e; continue; }
    if (["token","stream","egress_send","cloud_raw","tier_end","render_request"].includes(e.event)) continue;
    const c = card(e, T); if (c) html.push(c);
  }
  body.innerHTML = `
    <div class="qbox"><div class="q">${esc(T.text || req?.text || "")}</div><div class="m"><span>trace ${esc(T.trace)}</span>${req ? `<span>${esc(req.role)}</span>` : ""}${s}
      ${T.final ? `<span>${tierChip(T.final.final)} in ${fmtMs(T.final.wall_ms)}</span>` : T.error ? `<span style="color:var(--bad)">error</span>` : `<span class="pill" style="background:var(--active-soft);color:var(--active)">running</span>`}</div></div>
    <div class="strip">${STAGES.map(([k, n]) => { const [c, v] = st[k] || ["", ""]; return `<div class="stage ${c}"><div class="n">${n}</div><div class="v" title="${esc(v)}">${esc(v)}</div></div>`; }).join("")}</div>
    ${journey(T)}
    <div class="sec"><h6>Every step</h6><div class="timeline">${html.map(h => typeof h === "string" ? h : tierCard(h, T)).join("")}</div></div>`;
  body.querySelectorAll(".stream").forEach((el, i) => { if (keepScroll[i] !== false) el.scrollTop = el.scrollHeight; });
}
function settingsOf(req){
  if (!req?.state) return "";
  const x = req.state; return `<span>${esc(x.conn.toLowerCase())} · ${esc(x.device)} device${x.lan_up ? "" : " · school server down"}${req.mode === "exam" ? " · exam" : ""}</span>`;
}

// ====================================================================== settings dialog
$("openSettings").onclick = () => $("settings").showModal();
$("cloudPill").onclick = () => $("settings").showModal();
$("closeSettings").onclick = () => $("settings").close();
$("settings").addEventListener("click", e => { if (e.target === $("settings")) $("settings").close(); });
$("preferCloud").addEventListener("change", () => { if ($("preferCloud").checked && !$("cloud").checked) { if ($("cloud").disabled) $("preferCloud").checked = false; else $("cloud").checked = true; } });
$("cloud").addEventListener("change", () => { if (!$("cloud").checked) $("preferCloud").checked = false; });
for (const id of SETTINGS_IDS) $(id).addEventListener("change", saveSettings);

// ====================================================================== start
async function start(){
  if (innerWidth < 900) $("side").classList.add("hidden");
  loadSettings(); drawCloudPill(); drawSuggestions(); updateComposer();
  try {
    const h = S.health = await api("/api/health");
    S.maxText = h.max_text || S.maxText;
    $("models").innerHTML = h.ollama ? h.models.map(esc).join("<br>") : `<span style="color:var(--bad)">Ollama not reachable</span>`;
    if (h.ollama && !h.clef.length) { $("clef").checked = false; }
    if (h.cloud_model) $("cloudHint").textContent = `${h.cloud_model} via OpenRouter. May spend money. Text leaves this computer only where the privacy policy allows, with personal details replaced first.`;
    if (!h.cloud_ok) { for (const id of ["cloud","preferCloud"]) { $(id).checked = false; $(id).disabled = true; }
      $("cloudHint").textContent = "Locked: only the computer running FOCAL can switch the cloud on."; }
    drawCloudPill();
  } catch (e) { $("models").textContent = "Server not reachable"; }
  try { const roster = await api("/api/roster"); for (const s of roster) { const o = document.createElement("option"); o.value = s.id; o.textContent = `${s.id} · ${s.name}`; $("sid").append(o); } loadSettings(); } catch (e) {}
  connect();
  await refreshConvs();
  const m = location.hash.match(/c=([a-f0-9]+)/);
  if (m) await openConv(m[1]); else newChat();
}
start();
