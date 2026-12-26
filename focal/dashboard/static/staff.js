/* FOCAL chat app: staff page for safeguarding alerts. */
"use strict";
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const when = t => new Date(t * 1000).toLocaleString([], {dateStyle: "medium", timeStyle: "short"});
const KEY = "focal.staff";
let shown = "", timer = null;

function toast(msg){ const t = $("toast"); t.textContent = msg; t.classList.add("on"); clearTimeout(toast.h); toast.h = setTimeout(() => t.classList.remove("on"), 3500); }
async function api(path, body){
  const r = await fetch(path, {method: body ? "POST" : "GET", body: body ? JSON.stringify(body) : undefined,
    headers: {"Content-Type": "application/json", Authorization: "Bearer " + (sessionStorage.getItem(KEY) || "")}});
  let j = {}; try { j = await r.json(); } catch (e) {}
  if (!r.ok) { const e = new Error(j.error || `HTTP ${r.status}`); e.status = r.status; throw e; }
  return j;
}
function signedOut(msg = ""){
  clearInterval(timer); timer = null; sessionStorage.removeItem(KEY); shown = "";
  $("app").hidden = true; $("login").hidden = false; $("list").innerHTML = ""; $("loginErr").textContent = msg; $("pw").value = ""; $("pw").focus();
  document.title = "FOCAL · Staff alerts";
}
function card(a, names){
  const who = a.student_id ? `Student chosen in the chat settings: ${esc(names[a.student_id] || a.student_id)} (not verified)` : "Student not known";
  const open = a.status === "open";
  return `<div class="box ${open ? "open" : "handled"}" data-id="${a.id}">
    <div class="meta"><span class="state">${open ? "Open" : "Handled"}</span><span>Alert ${a.id}</span><span>${esc(when(a.created))}</span><span>${who}</span></div>
    <div class="msg">${esc(a.text)}</div>
    ${open ? `<label for="r${a.id}">Reply shown in the student's chat (optional)</label><textarea id="r${a.id}" class="reply" rows="3" maxlength="4000"></textarea>
      <label for="n${a.id}">Note for staff only (optional)</label><textarea id="n${a.id}" class="note" rows="2" maxlength="4000"></textarea>
      <p class="err"></p><button class="btn main" data-act="done">Mark as handled</button>`
    : `<div class="kvs"><b>Handled:</b> ${esc(when(a.handled))}</div>
      ${a.reply ? `<div class="kvs"><b>Reply:</b> ${esc(a.reply)}${a.delivered ? "" : " (not delivered: the chat was deleted)"}</div>` : ""}
      ${a.note ? `<div class="kvs"><b>Note:</b> ${esc(a.note)}</div>` : ""}`}</div>`;
}
async function load(){
  let j;
  try { j = await api("/api/staff/alerts" + ($("all").checked ? "?all=1" : "")); }
  catch (e) { if (e.status === 401) return signedOut("Wrong password."); $("lost").hidden = false; return; }
  $("login").hidden = true; $("app").hidden = false; $("lost").hidden = true;
  $("checked").textContent = "Checked at " + new Date().toLocaleTimeString();
  const n = j.alerts.filter(a => a.status === "open").length;
  document.title = (n ? `(${n}) ` : "") + "FOCAL · Staff alerts";
  const key = JSON.stringify(j.alerts);
  if (key !== shown) {                 // redraw only on a change, and keep what is being typed
    const typed = {}; for (const t of $("list").querySelectorAll("textarea")) typed[t.id] = t.value;
    const focus = document.activeElement?.id;
    shown = key;
    $("list").innerHTML = j.alerts.map(a => card(a, j.names)).join("") || `<div class="box">${$("all").checked ? "No alerts yet." : "No open alerts."}</div>`;
    for (const [id, v] of Object.entries(typed)) if ($(id)) $(id).value = v;
    if (typed[focus] !== undefined) $(focus)?.focus();
  }
  if (!timer) timer = setInterval(load, 10000);
}
$("login").onsubmit = e => { e.preventDefault(); $("loginErr").textContent = ""; sessionStorage.setItem(KEY, $("pw").value.trim()); load(); };
$("out").onclick = () => signedOut();
$("all").onchange = load;
$("list").onclick = async e => {
  const b = e.target.closest("[data-act=done]"); if (!b) return;
  const box = b.closest(".box"), reply = box.querySelector(".reply").value.trim();
  b.disabled = true;
  try {
    const r = await api("/api/staff/alerts/" + box.dataset.id, {reply, note: box.querySelector(".note").value.trim()});
    toast(reply ? (r.delivered ? "Handled. Your reply is in the student's chat." : "Handled, but the student deleted this chat, so the reply was not delivered.") : "Marked as handled.");
    load();
  } catch (err) { b.disabled = false; box.querySelector(".err").textContent = err.status ? err.message : "The server could not be reached. Nothing was sent."; }
};
if (sessionStorage.getItem(KEY)) load(); else signedOut();
