// Global bar, room panels, decision answers, and the live stream. Everything rendered from the API.
"use strict";

const $ = (s) => document.querySelector(s);
const esc = (t) => String(t ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function ago(s) {
  if (s == null) return "";
  if (s < 90) return `${s}s`;
  if (s < 5400) return `${Math.round(s / 60)}m`;
  if (s < 172800) return `${Math.round(s / 3600)}h`;
  return `${Math.round(s / 86400)}d`;
}
const money = (n) => `$${Number(n || 0).toFixed(2)}`;

async function api(path, opts) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch (e) { /* keep statusText */ }
    throw new Error(msg);
  }
  return r.json();
}

function toast(msg, bad) {
  const t = $("#toast");
  t.textContent = msg; t.className = bad ? "show bad" : "show";
  clearTimeout(toast.timer); toast.timer = setTimeout(() => { t.className = ""; }, 3000);
}

// ---- tiny markdown renderer (escaped first; supports what the reports use) --------------

function inline(t) {
  return t
    .replace(/\[\[([^\]|]+)\|([^\]]+)\]\]/g, "<b>$2</b>")
    .replace(/\[\[([^\]]+)\]\]/g, (m, p) => `<b>${p.split("/").pop()}</b>`)
    .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>')
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[\s(])\*([^*\s][^*]*)\*/g, "$1<em>$2</em>")
    .replace(/`([^`]+)`/g, "<code>$1</code>");
}

function markdown(src) {
  const lines = esc(src).split("\n"), out = [];
  let list = false, table = null;
  const flush = () => {
    if (list) { out.push("</ul>"); list = false; }
    if (table) { out.push("<table>" + table.join("") + "</table>"); table = null; }
  };
  for (const raw of lines) {
    const l = raw.trimEnd();
    if (/^\|.*\|$/.test(l)) {
      if (/^\|[\s|:-]+\|$/.test(l)) continue;
      if (!table) { if (list) { out.push("</ul>"); list = false; } table = []; }
      const cells = l.slice(1, -1).split("|").map((c) => inline(c.trim()));
      const tag = table.length ? "td" : "th";
      table.push("<tr>" + cells.map((c) => `<${tag}>${c}</${tag}>`).join("") + "</tr>");
      continue;
    }
    if (table) flush();
    let m;
    if ((m = l.match(/^(#{1,4})\s+(.*)/))) { flush(); const n = Math.min(m[1].length + 1, 5); out.push(`<h${n}>${inline(m[2])}</h${n}>`); }
    else if ((m = l.match(/^\s*[-*]\s+(.*)/))) { if (!list) { out.push("<ul>"); list = true; } out.push(`<li>${inline(m[1])}</li>`); }
    else if ((m = l.match(/^&gt;\s?(.*)/))) { flush(); out.push(`<blockquote>${inline(m[1])}</blockquote>`); }
    else if (!l.trim()) { flush(); }
    else { flush(); out.push(`<p>${inline(l)}</p>`); }
  }
  flush();
  return out.join("\n");
}

// ---- global bar ---------------------------------------------------------------------------

function renderBar(s) {
  const b = s.budget, cap = b.ceiling_usd != null ? Math.min(b.ceiling_usd, b.cap_usd) : b.cap_usd;
  const pct = Math.min(100, 100 * b.spent_usd / cap);
  $("#spend i").style.width = `${pct}%`;
  $("#spend i").className = pct >= 100 ? "full" : pct >= 75 ? "warn" : "";
  $("#spend span").textContent = `${money(b.spent_usd)} / $${b.cap_usd.toFixed(0)} this month` +
    (b.ceiling_usd != null ? ` (ceiling $${b.ceiling_usd})` : "");
  const mode = $("#mode");
  mode.textContent = s.mode.toUpperCase(); mode.className = `pill ${s.mode}`;
  mode.title = s.mode === "build" ? "Build mode: every model is local; no paid calls." : "Live mode: real models, budget gate on.";
  if (s.status) { const st = $("#status"); st.textContent = s.status.text; st.className = `status ${s.status.state}`; }
  const k = $("#kill");
  k.dataset.on = b.kill_switch ? "1" : "0";
  k.textContent = b.kill_switch ? "KILL SWITCH ON" : "Kill switch";
  k.className = b.kill_switch ? "kill on" : "kill";
  const desk = s.desk || { blocking: 0, decisions: s.decisions.length, todos: 0 }, dec = $("#decisions-btn");
  const waiting = desk.decisions + desk.todos;
  dec.textContent = desk.blocking ? `Your desk · ${desk.blocking} blocking` : waiting ? `Your desk · ${waiting} waiting` : "Your desk · clear";
  dec.className = desk.blocking ? "pill red" : waiting ? "pill amber" : "pill";
}

$("#kill").addEventListener("click", async () => {
  const on = $("#kill").dataset.on !== "1";
  const q = on ? "Turn the kill switch ON? Every paid model and search call stops until you turn it off."
               : "Turn the kill switch off and allow paid calls again (within budget)?";
  if (!confirm(q)) return;
  try { await api("/api/kill", { method: "POST", body: JSON.stringify({ on }) }); toast(on ? "Kill switch is ON" : "Kill switch is off"); }
  catch (e) { toast(e.message, true); }
});
$("#decisions-btn").addEventListener("click", () => Panels.openRoom("owner"));

// ---- panels -------------------------------------------------------------------------------

const STATUS_CLASS = { done: "ok", running: "run", pending: "wait", escalated: "esc", exhausted: "bad", parked: "wait", failed: "bad" };

function tasksTable(tasks) {
  if (!tasks.length) return "<p class=muted>No tasks yet.</p>";
  return `<table class=tasks><tr><th>Task</th><th>Agent</th><th>Tier</th><th>Status</th><th>Age</th></tr>${tasks.map((t) => `
    <tr title="${esc(t.note)}"><td>#${t.id} ${esc(t.label)}</td><td>${esc(t.agent)}</td><td>${esc(t.tier || "–")}</td>
    <td><span class="st ${STATUS_CLASS[t.status] || ""}">${esc(t.status)}</span></td><td>${ago(t.age_s)}</td></tr>`).join("")}</table>`;
}

function reportList(reports) {
  if (!reports.length) return "<p class=muted>No reports yet.</p>";
  return `<ul class=reports>${reports.map((r) => `<li><a href="#" data-report="${r.id}">${esc(r.period)} · ${esc(r.kind === "dept" ? r.dept_name : r.kind === "ceo" ? "Company report" : "Morning brief")}</a>
    ${r.drafted_by_local ? '<span class="st wait">draft</span>' : ""}<div class=muted>${esc(r.summary || "")}</div></li>`).join("")}</ul>`;
}

function decisionCard(d, blocking) {
  const opts = d.options.map((o, i) => `<button class=opt data-dec="${d.id}" data-answer="${i + 1}">${i + 1}. ${esc(o)}</button>`).join("");
  return `<div class="decision${blocking ? " blocking" : ""}"><div class=q><span class=tag>Decision</span> ${esc(d.question)} ${d.age_s > 86400 ? `<span class="st wait">waiting ${ago(d.age_s)}</span>` : ""}</div>
    ${d.blocking ? `<div class=holds>Holding up: ${esc(d.blocking)}</div>` : ""}
    ${d.context ? `<div class=muted>${esc(d.context)}</div>` : ""}
    ${d.recommendation ? `<div><b>Recommended:</b> ${esc(d.recommendation)}</div>` : ""}
    ${d.cost_risk ? `<div><b>Cost / risk:</b> ${esc(d.cost_risk)}</div>` : ""}
    <div class=opts>${opts}</div>
    <form class=free data-dec="${d.id}"><input name=text placeholder="Or answer in your own words…" maxlength=2000><button>Send</button></form></div>`;
}

function logList(log) {
  if (!log || !log.length) return "";
  return `<h3>Recent activity</h3><ul class=log>${log.map((l) => `<li><span class=muted>${esc(l.created_at.slice(5, 16).replace("T", " "))}</span>
    <b>${esc(l.name)}</b> ${esc(l.summary)} ${l.cost_usd ? `<span class=muted>(${money(l.cost_usd)})</span>` : ""}</li>`).join("")}</ul>`;
}

function budgetBox(rows) {
  return `<div class=budget>${rows.map(([k, v]) => `<div><span class=muted>${esc(k)}</span><b>${v}</b></div>`).join("")}</div>`;
}

// Screenshots staged for a to-do's evidence form (pasted or picked), keyed by to-do id. Kept outside the
// DOM so a live refresh can't lose them; while any exist (or any note is typed) the desk doesn't refresh.
const staged = {};

function evidenceList(t) {
  if (!t.evidence || !t.evidence.length) return "";
  return `<ul class=evlist>${t.evidence.map((e) => `<li><span class=muted>${esc(e.created_at.slice(5, 16).replace("T", " "))}</span>
    ${e.screenshots ? `${e.screenshots} screenshot${e.screenshots > 1 ? "s" : ""}` : ""}${e.screenshots && e.text ? " · " : ""}${e.text ? esc(e.text.slice(0, 120)) + (e.text.length > 120 ? "…" : "") : ""}
    <span class="st ${e.read ? "ok" : "wait"}">${e.read ? "read by CEO" : "CEO not read yet"}</span></li>`).join("")}</ul>`;
}

function evidenceForm(t, open) {
  const label = open ? "Send & mark done" : "Send evidence";
  return `<details class=evid data-evid="${t.id}"><summary>${open ? "Add what you found…" : "Add more evidence…"}</summary>
    <form class=evform data-todo-ev="${t.id}" data-open="${open ? 1 : 0}">
      <textarea name=text rows=4 maxlength=20000 placeholder="What did you find? Notes, numbers, links…"></textarea>
      <div class=evrow><label class=pick>Attach screenshots<input type=file accept="image/png,image/jpeg,image/gif,image/webp" multiple hidden></label>
        <span class=muted>or paste one here (⌘V)</span></div>
      <div class=thumbs data-thumbs="${t.id}"></div>
      <button>${label}</button></form></details>`;
}

function todoCard(t, blocking) {
  const open = t.status !== "done";
  return `<div class="todo${blocking ? " blocking" : ""}${open ? "" : " finished"}"><div class=q><span class=tag>${open ? "To-do" : "Done"}</span> ${esc(t.title)}
      ${open && t.age_s > 86400 ? `<span class="st wait">waiting ${ago(t.age_s)}</span>` : ""}</div>
    ${t.blocking && open ? `<div class=holds>Holding up: ${esc(t.blocking)}</div>` : ""}
    ${t.details && t.details !== t.title ? `<details class=det><summary>Details</summary><div class=details>${esc(t.details)}</div></details>` : ""}
    ${evidenceList(t)}
    ${evidenceForm(t, open)}
    ${open ? `<button class=done data-todo="${t.id}">Mark done (nothing to send)</button>` : ""}</div>`;
}

function renderThumbs(id) {
  const el = document.querySelector(`#panel [data-thumbs="${id}"]`);
  if (!el) return;
  el.innerHTML = (staged[id] || []).map((u, i) => `<span class=thumb><img src="${u}" alt=""><button type=button class=rm data-rm="${id}:${i}">×</button></span>`).join("");
}

function stage(id, files) {
  const imgs = [...files].filter((f) => f.type.startsWith("image/"));
  imgs.forEach((f) => {
    if (f.size > 5e6) { toast(`${f.name || "screenshot"} is over 5 MB`, true); return; }
    const r = new FileReader();
    r.onload = () => { (staged[id] = staged[id] || []).push(r.result); renderThumbs(id); };
    r.readAsDataURL(f);
  });
  return imgs.length;
}

function hasDraft() {
  if (Object.values(staged).some((a) => a && a.length)) return true;
  return [...document.querySelectorAll("#panel textarea, #panel form.free input")].some((x) => x.value.trim());
}

function renderDesk(r) {
  let html = `<h2>Your desk</h2><p class=muted>Things only you can do. Anything holding up the company comes first.</p>`;
  html += `<h3 class=blockhead>Blocking the company (${r.blocking.length})</h3>`;
  html += r.blocking.length ? r.blocking.map((x) => x.type === "decision" ? decisionCard(x, true) : todoCard(x, true)).join("")
                            : "<p class=ok-note>Nothing. The company isn't waiting on you.</p>";
  html += `<h3>Decisions (${r.decisions.length})</h3>${r.decisions.map((d) => decisionCard(d, false)).join("") || "<p class=muted>None.</p>"}`;
  html += `<h3>To-dos (${r.todos.length})</h3>${r.todos.map((t) => todoCard(t, false)).join("") || "<p class=muted>None.</p>"}`;
  if (r.done && r.done.length) {
    html += `<h3>Recently done (${r.done.length})</h3><p class=muted>Forgot to send what you found? Add it here.</p>`;
    html += r.done.map((t) => todoCard(t, false)).join("");
  }
  return html;
}

// ---- Shop dashboard: designs waiting for the owner, approved designs and how they're doing ----------

function designCard(d, approved) {
  const sw = d.background ? `<span class=swatch style="background:${esc(d.background)}"></span><code>${esc(d.background)}</code>` : "";
  const flag = d.flag === "apparel" ? `<span class="st wait">moving to apparel</span>` : "";
  let stats = "";
  if (approved) {
    const e = d.etsy;
    stats = `<div class=muted>Printify: ${esc(d.printify)}</div>` + (e
      ? `<div><a href="${esc(e.url)}" target="_blank" rel="noopener noreferrer">Live on Etsy</a> · ${money(e.price)}`
        + (e.cost != null ? ` · cost ${money(e.cost)}` : "") + `</div>`
        + `<div>${e.views} views (+${e.views_7d} wk) · ${e.favorites} favs (+${e.favorites_7d} wk)</div>`
      : `<div class=muted>Not on Etsy yet</div>`);
  }
  return `<div class=design><img src="${esc(d.png)}" alt="" loading=lazy>
    <div class=dmeta><b>${esc(d.text || "(no text)")}</b> ${flag}<div class=muted>#${d.task_id} · ${esc(d.product)} ${sw}</div>${stats}</div></div>`;
}

function shopDashboard(ds) {
  let html = `<h3>Waiting for your approval (${ds.pending.length})</h3>`;
  html += ds.pending.length
    ? `<p><button class=desklink data-room=owner>Answer on your desk</button></p><div class=designs>${ds.pending.map((d) => designCard(d, false)).join("")}</div>`
    : "<p class=muted>Nothing waiting.</p>";
  html += `<h3>Approved designs (${ds.approved.length})</h3>`;
  html += ds.approved.length ? `<div class=designs>${ds.approved.map((d) => designCard(d, true)).join("")}</div>` : "<p class=muted>None yet.</p>";
  if (ds.listings.length) html += `<p class=muted>Etsy numbers as of ${esc(ds.listings[0].as_of)} (updated each morning).</p>`;
  return html;
}

async function renderRoom(key) {
  const r = await api(`/api/rooms/${encodeURIComponent(key)}`);
  if (r.kind === "owner") {
    const keep = [...document.querySelectorAll("#panel details[open]")].map((d) => d.dataset.evid ? `e${d.dataset.evid}` : `d${d.closest(".todo")?.querySelector("[data-evid]")?.dataset.evid}`);
    $("#panel-body").innerHTML = renderDesk(r);
    keep.forEach((k) => {
      const ev = document.querySelector(`#panel details[data-evid="${k.slice(1)}"]`);
      const d = k[0] === "e" ? ev : ev?.closest(".todo")?.querySelector("details.det");
      d?.setAttribute("open", "");
    });
    Object.keys(staged).forEach(renderThumbs);
    return;
  }
  let html = `<h2>${esc(r.name)}</h2>`;
  if (r.kind === "department") {
    const bl = r.budget.lead_line;
    html += `<div class=muted>${r.lead ? `Lead: ${esc(r.lead.name)}` : ""}${r.active ? "" : " · dormant"}</div>`;
    html += budgetBox([["Lead line", `${money(bl.spent_usd)} / ${money(bl.cap_usd)}`], ["Left", money(bl.left_usd)],
                       ["Dept spend this month", money(r.budget.spent_month_usd)]]);
    if (r.designs) html += shopDashboard(r.designs);
    html += `<h3>Tasks</h3>${tasksTable(r.tasks)}<h3>Reports</h3>${reportList(r.reports)}${logList(r.log)}`;
  } else if (r.kind === "ceo") {
    html += budgetBox(Object.entries(r.budget).map(([k, v]) => [`${k} line`, `${money(v.spent_usd)} / ${money(v.cap_usd)}`]));
    html += `<p><button class=desklink data-room=owner>Open your desk</button> <span class=muted>${r.desk.blocking} blocking · ${r.desk.decisions} decisions · ${r.desk.todos} to-dos</span></p>`;
    html += `<h3>Morning brief</h3><div id=latest-brief class=md>${r.briefs.length ? "Loading…" : "<p class=muted>No brief yet.</p>"}</div>`;
    html += `<h3>Briefs</h3>${reportList(r.briefs)}<h3>Company reports</h3>${reportList(r.ceo_reports)}${logList(r.log)}`;
  } else {
    html += budgetBox([["Month", `${money(r.budget.spent_usd)} / $${r.budget.cap_usd}`],
                       ...Object.entries(r.budget.lines).map(([k, v]) => [k, `${money(v.spent_usd)} / ${money(v.cap_usd)}`])]);
    html += `<p><button class=desklink data-room=owner>Open decisions are on your desk (${r.decisions.length})</button></p>`;
    html += `<h3>Past decisions</h3>${r.past_decisions.length ? `<ul class=reports>${r.past_decisions.map((d) => `<li>#${d.id} ${esc(d.question)}
      <div class=muted>${esc(d.status)}: ${esc(d.answer || "")}</div></li>`).join("")}</ul>` : "<p class=muted>None yet.</p>"}`;
    html += `<h3>All reports</h3>${reportList(r.reports)}`;
  }
  $("#panel-body").innerHTML = html;
  if (r.kind === "ceo" && r.briefs.length) {
    const rep = await api(`/api/reports/${r.briefs[0].id}`);
    const el = $("#latest-brief");
    if (el) el.innerHTML = markdown(rep.body);
  }
}

async function openReport(id) {
  const rep = await api(`/api/reports/${id}`);
  Panels.view = { report: id, back: Panels.view };
  $("#panel-body").innerHTML = `<button class=back>← Back</button><div class=muted>${esc(rep.path)}</div><div class=md>${markdown(rep.body)}</div>`;
}

$("#panel").addEventListener("click", async (e) => {
  const t = e.target;
  if (t.dataset.room) { Panels.openRoom(t.dataset.room); return; }
  if (t.dataset.report) { e.preventDefault(); openReport(t.dataset.report).catch((x) => toast(x.message, true)); }
  else if (t.classList.contains("back")) { const v = Panels.view.back; Panels.view = v; Panels.refresh(); }
  else if (t.dataset.rm) {
    const [id, i] = t.dataset.rm.split(":");
    (staged[id] || []).splice(Number(i), 1);
    renderThumbs(id);
  } else if (t.dataset.todo) {
    try { await api(`/api/todos/${t.dataset.todo}/done`, { method: "POST" }); toast("To-do done"); } catch (x) { toast(x.message, true); }
  } else if (t.dataset.dec && t.dataset.answer) {
    const label = t.textContent.trim();
    if (!confirm(`Answer decision #${t.dataset.dec} with "${label}"?`)) return;
    sendAnswer(t.dataset.dec, t.dataset.answer);
  }
});
$("#panel").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  if (f.dataset.todoEv) {
    const id = f.dataset.todoEv, text = f.text.value.trim(), images = staged[id] || [];
    if (!text && !images.length) { toast("Write a note or attach a screenshot first", true); return; }
    const btn = f.querySelector("button:not([type])");
    btn.disabled = true;
    try {
      await api(`/api/todos/${id}/evidence`, { method: "POST", body: JSON.stringify({ text, images }) });
      delete staged[id];
      f.text.value = "";
      toast("Sent. Saved to the vault; the CEO will read it.");
      Panels.refresh();
    } catch (x) { toast(x.message, true); btn.disabled = false; }
    return;
  }
  const text = f.text.value.trim();
  if (text) sendAnswer(f.dataset.dec, text);
});
$("#panel").addEventListener("change", (e) => {
  const f = e.target.closest("form.evform");
  if (f && e.target.type === "file") { stage(f.dataset.todoEv, e.target.files); e.target.value = ""; }
});
$("#panel").addEventListener("paste", (e) => {
  const f = e.target.closest && e.target.closest("form.evform");
  if (!f || !e.clipboardData) return;
  const files = [...e.clipboardData.items].filter((i) => i.kind === "file").map((i) => i.getAsFile()).filter(Boolean);
  if (files.length && stage(f.dataset.todoEv, files)) e.preventDefault();
});

async function sendAnswer(id, text) {
  try {
    await api(`/api/decisions/${id}/answer`, { method: "POST", body: JSON.stringify({ text }) });
    toast(`Answer sent. The CEO will pick it up.`);
    Panels.refresh();
  } catch (x) { toast(x.message, true); }
}

window.Panels = {
  view: null,
  openRoom(key) {
    this.view = { room: key };
    $("#panel").hidden = false;
    $("#panel-body").innerHTML = "<p class=muted>Loading…</p>";
    renderRoom(key).catch((x) => { $("#panel-body").innerHTML = `<p class=bad>${esc(x.message)}</p>`; });
  },
  refresh() {
    if ($("#panel").hidden || !this.view) return;
    if (this.view.room) renderRoom(this.view.room).catch(() => {});
  },
};
$("#close").addEventListener("click", () => { $("#panel").hidden = true; Panels.view = null; });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("#close").click(); });

// ---- live stream --------------------------------------------------------------------------

let lastVersion = null, refreshTimer = null;
function onState(s) {
  renderBar(s);
  Office.render(s);
  if (lastVersion && s.version !== lastVersion) {
    // Keep an open room panel current, unless the owner is typing an answer or reading a report.
    const typing = hasDraft();
    if (!typing && Panels.view && Panels.view.room) { clearTimeout(refreshTimer); refreshTimer = setTimeout(() => Panels.refresh(), 300); }
  }
  lastVersion = s.version;
}

function connect() {
  const es = new EventSource("/api/stream");
  es.addEventListener("state", (e) => { $("#conn").textContent = "live"; $("#conn").className = "pill live-dot"; onState(JSON.parse(e.data)); });
  es.onerror = () => { $("#conn").textContent = "reconnecting…"; $("#conn").className = "pill amber"; };
}
connect();

// Deep link: /#room=ceo opens a room panel on load (handy as the push notification's link).
const deep = location.hash.match(/^#room=([\w.-]+)/);
if (deep) Panels.openRoom(deep[1]);
