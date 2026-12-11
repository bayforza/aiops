/* AIOps Copilot UI: plain JavaScript, no build step and no external requests (works air-gapped). */
"use strict";

const $app = document.getElementById("app");
// Translations (i18n.js): rendered text is translated in place; t() is for fragments with markup inside.
const t = (key, vars = {}, fallback = "") => (window.I18N ? window.I18N.t(key, vars, fallback) : fallback || key);
const state = { info: null, filters: { status: "", category: "", q: "" }, timer: null };

// ---------- helpers ----------
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const pct = (x, d = 0) => (x == null ? "–" : `${(x * 100).toFixed(d)}%`);
const ms = (x) => (x == null ? "–" : x >= 10000 ? `${(x / 1000).toFixed(0)} s` : x >= 1000 ? `${(x / 1000).toFixed(1)} s` : `${Math.round(x)} ms`);
const when = (iso) => {
  if (!iso) return "–";
  const d = new Date(iso), s = (Date.now() - d.getTime()) / 1000;
  const rel = s < 60 ? "just now" : s < 3600 ? `${Math.floor(s / 60)} min ago` : s < 86400 ? `${Math.floor(s / 3600)} h ago` : d.toLocaleDateString();
  return `<span title="${esc(d.toLocaleString())}">${rel}</span>`;
};
const badge = (text, cls = "") => `<span class="badge ${cls}">${esc(text)}</span>`;
const statusBadge = (s) => badge(s, `b-${s}`);
const kindLabel = { local: "Local AI", cloud: "Cloud AI", rules: "Rules", memory: "Memory" };
const whoBadge = (w) => (w ? `${badge(kindLabel[w.kind] || w.kind, `b-${w.kind}`)} <span class="mono nowrap">${esc(w.kind === "rules" ? "deterministic" : w.kind === "memory" ? "verified fix, no model" : w.name)}</span>` : "–");
const voteBadge = (v) => (v ? badge(v, `b-${v}`) : '<span class="muted">–</span>');
const meter = (x) => {
  if (x == null) return "–";
  const cls = x >= 0.75 ? "hi" : x >= 0.5 ? "mid" : "lo";
  return `<span class="meter ${cls}"><span class="bar"><i style="width:${Math.round(x * 100)}%"></i></span>${pct(x)}</span>`;
};
const target = (t) => [t.namespace, t.workload || t.pod || t.vm || t.host || t.service, t.database].filter(Boolean).map((x) => `<span class="chip">${esc(x)}</span>`).join("") || "–";

async function api(path, opts) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  if (r.status === 401) { location.href = "/ui/login.html"; throw new Error("login required"); }
  if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
  return r.json();
}
function toast(msg) {
  let t = document.querySelector(".toast");
  if (!t) { t = document.createElement("div"); t.className = "toast"; document.body.appendChild(t); }
  t.textContent = msg; t.classList.add("show");
  setTimeout(() => t.classList.remove("show"), 1800);
}
const store = {
  get(k, d) { try { return localStorage.getItem(k) ?? d; } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch { /* private mode */ } },
};

// ---------- header ----------
async function loadInfo() {
  try { state.info = await api("/api/info"); } catch { return; }
  const i = state.info;
  const locals = i.local_models.map((m) => badge(`Local: ${m.name}`, "b-local")).join(" ");
  const cloud = i.cloud.enabled ? badge(`Cloud: ${i.cloud.model}`, "b-cloud") : badge("Cloud off", "");
  const mode = badge(`Level ${i.autonomy_level}${i.dry_run ? " · dry run" : ""}`, "");
  const env = i.environment || { name: "local", kind: "lab" };
  const src = i.alert_source || {};
  const pollErr = src.poll && src.poll.last_error;
  const envBadge = badge(`${env.kind === "live" ? "LIVE" : "Lab"}: ${env.name}`, env.kind === "live" ? "b-live" : "b-lab");
  const srcBadge = src.mode === "poll" ? badge(pollErr ? "Alertmanager unreachable" : "Pulling alerts", pollErr ? "b-live" : "") : "";
  document.title = `${env.name} · AIOps Copilot`;
  const groups = i.correlation && i.correlation.enabled ? badge(`${i.correlation.open_groups} open groups`, "b-grouped") : "";
  let user = "";
  if (i.auth && i.auth.enabled) {
    try {
      const me = await api("/api/me");
      user = `<span class="userbox">${badge(`${me.username} · ${me.role}`)} <button class="btn" id="logout">Sign out</button></span>`;
    } catch { /* redirected */ }
  }
  document.getElementById("topmeta").innerHTML = `${envBadge} ${srcBadge} ${mode} ${user}`;
  void locals; void cloud; void groups; // shown on the Models and Overview pages
  navCounts();
  const lo = document.getElementById("logout");
  if (lo) lo.onclick = async () => { await fetch("/api/logout", { method: "POST" }); location.href = "/ui/login.html"; };
}

async function navCounts() {
  try {
    const [open, acts] = await Promise.all([api("/api/incidents?status=open&limit=500"), api("/api/actions")]);
    document.getElementById("navOpen").textContent = open.length || "";
    document.getElementById("navWaiting").textContent = acts.waiting || "";
  } catch { /* the page shows the error */ }
}

// ---------- overview (summary) ----------
async function viewDashboard() {
  const [s, open, ins, cols, acts, chans] = await Promise.all([api("/api/stats"), api("/api/incidents?limit=500"),
    api("/api/inputs"), api("/api/collectors"), api("/api/actions"), api("/api/notifications")]);
  const st = s.status || {};
  const attention = open.filter((i) => i.status !== "resolved").slice(0, 6);
  const days = Object.entries(s.per_day).slice(-14);
  const maxDay = Math.max(1, ...days.map(([, n]) => n));
  const cats = s.categories.slice().sort((a, b) => b.incidents - a.incidents).slice(0, 5);
  const maxCat = Math.max(1, ...cats.map((c) => c.incidents));
  const v = s.verification || {};
  const errs = (rows, key = "last_error") => rows.filter((x) => x[key]).length;
  const health = (href, n, label, bad, okText, badText) => `<a href="${href}"><b>${n}</b>${label}
    <span class="st ${bad ? "bad-t" : "ok-t"}"><span class="dot ${bad ? "bad" : "ok"}"></span>${bad ? badText : okText}</span></a>`;
  $app.innerHTML = `
    <div class="pagehead"><h1>Overview</h1><span class="sub">${s.incidents} incidents analysed · ${s.alerts.received} alerts received</span>
      <a class="btn" style="margin-left:auto" href="#/reports">Detailed report →</a></div>
    <div class="grid kpis five">
      ${kpi("Open incidents", `<a class="value" href="#/incidents">${st.open || 0}</a>`, `${st.acknowledged || 0} acknowledged`, true)}
      ${kpi("Waiting for approval", `<a class="value" href="#/actions">${acts.waiting}</a>`, acts.actions.length ? `${acts.actions.length} actions configured` : "no actions configured", true)}
      ${kpi("Fixes verified", v.worked || 0, `${v.watching || 0} watching · ${v.failed || 0} failed`)}
      ${kpi("Root cause accuracy", pct(s.root_cause.accuracy), accHint(s.root_cause))}
      ${kpi("Time to analysis", ms(s.latency_ms.total.p50), "median")}
    </div>
    <div class="grid two">
      <div class="card" style="grid-column:1/-1">
        <div class="cardhead"><h2>Needs attention</h2><a class="more" href="#/incidents">All incidents →</a></div>
        ${attention.length ? `<div class="tablewrap"><table><thead><tr><th>When</th><th>Alert</th><th>Target</th><th>Root cause</th><th>Confidence</th><th>State</th></tr></thead><tbody>
          ${attention.map((i) => `<tr class="click" data-id="${esc(i.id)}"><td>${when(i.created_at)}</td>
            <td><strong>${esc(i.alert)}</strong>${i.severity ? ` ${badge(i.severity, `b-${i.severity}`)}` : ""}</td><td>${target(i.target)}</td>
            <td><div class="clip">${esc(i.root_cause)}</div></td><td>${meter(i.confidence)}</td>
            <td>${statusBadge(i.status)}${i.waiting ? ` ${badge("approval", "b-acknowledged")}` : ""}${i.verification ? ` ${badge(i.verification, `b-${i.verification}`)}` : ""}</td></tr>`).join("")}
        </tbody></table></div>` : '<div class="empty">Nothing open. All incidents are resolved.</div>'}
      </div>
      <div class="card"><h2>Incidents per day</h2>
        ${days.length ? `<div class="bars">${days.map(([d, n]) => `<div class="col" title="${esc(d)}: ${n}"><span>${n}</span><i style="height:${(n / maxDay) * 90}px"></i><span>${esc(d.slice(5))}</span></div>`).join("")}</div>` : '<div class="empty">No incidents yet</div>'}
      </div>
      <div class="card"><h2>Top root causes</h2>
        ${cats.length ? `<div class="hbar">${cats.map((c) => `<span>${esc(c.category)}</span><span class="track"><i style="width:${(c.incidents / maxCat) * 100}%"></i></span><span class="num">${c.incidents}</span>`).join("")}</div>` : '<div class="empty">No incidents yet</div>'}
        <p class="muted" style="margin:12px 0 0">${pct(s.no_model && s.no_model.rate)} answered without a model · ${pct(s.grouping && s.grouping.noise_reduction)} alert noise removed</p>
      </div>
      <div class="card" style="grid-column:1/-1"><h2>Integrations</h2>
        <div class="health">
          ${health("#/inputs", ins.length, "inputs", errs(ins), `${ins.reduce((n, x) => n + (x.received || 0), 0)} alerts received`, `${errs(ins)} with errors`)}
          ${health("#/collectors", cols.length, "collectors", cols.some((c) => c.failing), "all working", `${cols.filter((c) => c.failing).length} failing`)}
          ${health("#/actions", acts.actions.length, "actions", acts.actions.some((a) => a.runs && a.runs.failed), `autonomy level ${acts.policy.autonomy_level}`, "a recent run failed")}
          ${health("#/notifications", chans.length, "channels", chans.some((c) => c.last_error), `${chans.reduce((n, x) => n + (x.sent || 0), 0)} sent`, `${errs(chans)} with errors`)}
        </div>
      </div>
    </div>`;
  document.querySelectorAll("tr.click").forEach((tr) => tr.onclick = () => { location.hash = `#/incident/${tr.dataset.id}`; });
}

// ---------- reports (detailed) ----------
function kpi(label, value, hint = "", raw = false) {
  return `<div class="card kpi"><div class="label">${label}</div>${raw ? value : `<div class="value">${value}</div>`}<div class="hint">${hint}</div></div>`;
}
function accHint(a) { return a.rated ? `${a.correct} correct · ${a.partial} partial · ${a.wrong} wrong` : "no votes yet"; }

async function viewReports() {
  const s = await api("/api/stats");
  const st = s.status || {};
  const lat = s.latency_ms;
  const days = Object.entries(s.per_day).slice(-14);
  const maxDay = Math.max(1, ...days.map(([, n]) => n));
  const maxCat = Math.max(1, ...s.categories.map((c) => c.incidents));
  $app.innerHTML = `
    <div class="pagehead"><a href="#/">← Overview</a><h1>Reports</h1><span class="sub">Accuracy, latency and model use over ${s.incidents} incidents</span></div>
    <div class="grid kpis">
      ${kpi("Open incidents", st.open || 0, `${st.acknowledged || 0} acknowledged · ${st.resolved || 0} resolved`)}
      ${kpi("Root cause accuracy", pct(s.root_cause.accuracy), accHint(s.root_cause))}
      ${kpi("Fix accuracy", pct(s.fix.accuracy), accHint(s.fix))}
      ${kpi("Rated by operators", s.incidents ? pct(s.rated / s.incidents) : "–", `${s.rated} of ${s.incidents} incidents`)}
      ${kpi("Time to analysis (p50)", ms(lat.total.p50), `p95 ${ms(lat.total.p95)} · max ${ms(lat.total.max)}`)}
      ${kpi("Cloud usage", pct(s.cloud.rate), `${s.cloud.asked} second opinions · ${s.cloud.agreed} agreed`)}
      ${kpi("Answered without a model", pct(s.no_model && s.no_model.rate), `${s.no_model ? s.no_model.memory : 0} from verified memory`)}
      ${kpi("Alert noise removed", pct(s.grouping && s.grouping.noise_reduction), `${s.grouping ? s.grouping.grouped_alerts : 0} alerts folded into open incidents`)}
      ${kpi("Fixes verified", (s.verification && s.verification.worked) || 0, `${(s.verification && s.verification.failed) || 0} failed · ${(s.verification && s.verification.watching) || 0} watching`)}
    </div>
    <div class="grid two">
      <div class="card"><h2>Who answered</h2>${answererTable(s.answered_by)}</div>
      <div class="card"><h2>Latency per stage</h2>${stageTable(lat)}</div>
      <div class="card"><h2>Incidents per day</h2>
        ${days.length ? `<div class="bars">${days.map(([d, n]) => `<div class="col" title="${esc(d)}: ${n}"><span>${n}</span><i style="height:${(n / maxDay) * 90}px"></i><span>${esc(d.slice(5))}</span></div>`).join("")}</div>` : '<div class="empty">No incidents yet</div>'}
      </div>
      <div class="card"><h2>Root causes by category</h2>
        ${s.categories.length ? `<div class="hbar">${s.categories.map((c) => `<span>${esc(c.category)}</span><span class="track"><i style="width:${(c.incidents / maxCat) * 100}%"></i></span><span class="num">${c.incidents}</span>`).join("")}</div>` : '<div class="empty">No incidents yet</div>'}
        <h3>Accuracy by category</h3>
        <table><thead><tr><th>Category</th><th class="num">Rated</th><th class="num">Root cause accuracy</th></tr></thead><tbody>
        ${s.categories.map((c) => `<tr><td>${esc(c.category)}</td><td class="num">${c.root_cause.rated}</td><td class="num">${meter(c.root_cause.accuracy)}</td></tr>`).join("")}
        </tbody></table>
      </div>
      <div class="card"><h2>Is the confidence honest?</h2>
        <p class="muted">Average confidence the copilot reported, grouped by how operators rated the root cause. A well calibrated copilot is confident when right and unsure when wrong.</p>
        <table><tbody>${["correct", "partial", "wrong"].map((k) => `<tr><td>${voteBadge(k)}</td><td class="num">${meter(s.confidence_by_vote[k])}</td></tr>`).join("")}</tbody></table>
      </div>
      <div class="card"><h2>Cloud use per month</h2>
        <p class="muted">The goal: the cloud is asked less every month while root cause accuracy holds.</p>
        ${monthTable(s.per_month || [])}
      </div>
      <div class="card"><h2>Local or cloud</h2>
        <table><tbody>
          <tr><td>Answered locally</td><td class="num">${s.routes.local || 0}</td></tr>
          <tr><td>Local only (data must stay inside)</td><td class="num">${s.routes.local_only || 0}</td></tr>
          <tr><td>Cloud second opinion asked</td><td class="num">${s.cloud.asked}</td></tr>
          <tr><td>Cloud agreed with local result</td><td class="num">${s.cloud.agreed}</td></tr>
          <tr><td>Alerts deduplicated</td><td class="num">${s.alerts.deduplicated || 0}</td></tr>
        </tbody></table>
      </div>
    </div>`;
}

function monthTable(rows) {
  if (!rows.length) return '<div class="empty">No incidents yet</div>';
  return `<div class="tablewrap"><table><thead><tr><th>Month</th><th class="num">Incidents</th><th class="num">Cloud asked</th><th class="num">Local model</th><th class="num">No model</th><th class="num">Root cause accuracy</th></tr></thead><tbody>
    ${rows.map((r) => `<tr><td class="mono">${esc(r.month)}</td><td class="num">${r.incidents}</td>
      <td class="num" title="${r.cloud_calls} calls">${pct(r.cloud_rate)}</td><td class="num">${pct(r.local_model_rate)}</td>
      <td class="num">${pct(r.no_model_rate)}</td><td class="num" title="${esc(accHint(r.root_cause))}">${meter(r.root_cause.accuracy)}</td></tr>`).join("")}
  </tbody></table></div>`;
}

function answererTable(rows) {
  if (!rows.length) return '<div class="empty">No incidents yet</div>';
  return `<div class="tablewrap"><table><thead><tr><th>Answered by</th><th class="num">Incidents</th><th class="num">Root cause</th><th class="num">Fix</th><th class="num">Avg confidence</th><th class="num">p50 total</th></tr></thead><tbody>
    ${rows.map((r) => `<tr><td>${whoBadge(r)}${r.model && r.kind !== "rules" ? `<div class="muted mono">${esc(r.model)}</div>` : ""}</td><td class="num">${r.incidents}</td>
      <td class="num" title="${esc(accHint(r.root_cause))}">${meter(r.root_cause.accuracy)}</td><td class="num" title="${esc(accHint(r.fix))}">${meter(r.fix.accuracy)}</td>
      <td class="num">${pct(r.avg_confidence)}</td><td class="num">${ms(r.latency_ms.p50)}</td></tr>`).join("")}
  </tbody></table></div>`;
}
const STAGE_LABEL = { queue: "Waiting in queue", collect: "Collect context", preprocess: "Log summary + signals", llm: "Local AI", cloud: "Cloud AI", act: "Patch / PR / notify", total: "Total" };
function stageTable(lat) {
  return `<table><thead><tr><th>Stage</th><th class="num">n</th><th class="num">p50</th><th class="num">p95</th><th class="num">max</th></tr></thead><tbody>
    ${Object.entries(STAGE_LABEL).map(([k, label]) => { const l = lat[k] || {}; return `<tr><td>${label}</td><td class="num">${l.n || 0}</td><td class="num">${ms(l.p50)}</td><td class="num">${ms(l.p95)}</td><td class="num">${ms(l.max)}</td></tr>`; }).join("")}
  </tbody></table>`;
}

// ---------- incidents ----------
async function viewIncidents() {
  const f = state.filters;
  const qs = new URLSearchParams(Object.entries(f).filter(([, v]) => v)).toString();
  const items = await api(`/api/incidents${qs ? `?${qs}` : ""}`);
  const cats = ["", "oom", "bad_deploy", "image_pull", "config_error", "dependency", "disk_full", "probe_failure",
    "infrastructure", "database", "network", "unknown"];
  $app.innerHTML = `
    <div class="pagehead"><h1>Incidents</h1><span class="sub">${items.length} shown</span></div>
    <div class="filters">
      <div class="seg" id="statusSeg">${["", "open", "acknowledged", "resolved"].map((s) => `<button data-s="${s}" class="${f.status === s ? "on" : ""}">${s || "All"}</button>`).join("")}</div>
      <select id="catSel" aria-label="Category">${cats.map((c) => `<option value="${c}" ${f.category === c ? "selected" : ""}>${c || "All categories"}</option>`).join("")}</select>
      <input type="search" id="q" placeholder="Search alert, workload, root cause…" value="${esc(f.q)}" size="32">
    </div>
    <div class="card tablewrap">${items.length ? `<table><thead><tr>
      <th>When</th><th>Status</th><th>Alert</th><th>Target</th><th>Category</th><th>Root cause</th><th>Confidence</th><th>Answered by</th><th class="num">Took</th><th>Vote</th>
    </tr></thead><tbody>
      ${items.map((i) => `<tr class="click" data-id="${esc(i.id)}">
        <td>${when(i.created_at)}</td><td>${statusBadge(i.status)}</td>
        <td><strong>${esc(i.alert)}</strong>${i.severity ? ` ${badge(i.severity, `b-${i.severity}`)}` : ""}</td>
        <td>${target(i.target)}</td><td>${esc(i.category)}</td>
        <td><div class="clip">${esc(i.root_cause)}</div></td>
        <td>${meter(i.confidence)}</td><td>${whoBadge(i.answered_by)}</td><td class="num">${ms(i.total_ms)}</td>
        <td>${i.vote ? `${voteBadge(i.vote.root_cause)}` : '<span class="muted">not rated</span>'}${i.verification ? ` ${badge(i.verification, `b-${i.verification}`)}` : ""}</td>
      </tr>`).join("")}
    </tbody></table>` : '<div class="empty">No incidents match. Trigger a scenario (make scenario-oom) or send an alert to /webhook/alertmanager.</div>'}</div>`;
  document.querySelectorAll("#statusSeg button").forEach((b) => b.onclick = () => { f.status = b.dataset.s; viewIncidents(); });
  document.getElementById("catSel").onchange = (e) => { f.category = e.target.value; viewIncidents(); };
  const q = document.getElementById("q");
  let t; q.oninput = () => { clearTimeout(t); t = setTimeout(() => { f.q = q.value; viewIncidents().then(() => { const n = document.getElementById("q"); n.focus(); n.setSelectionRange(n.value.length, n.value.length); }); }, 300); };
  document.querySelectorAll("tr.click").forEach((tr) => tr.onclick = () => { location.hash = `#/incident/${tr.dataset.id}`; });
}

// ---------- incident detail ----------
async function viewIncident(id) {
  const d = await api(`/api/incidents/${encodeURIComponent(id)}`);
  const inc = d.incident, a = inc.analysis, rb = d.runbook, t = inc.timings_ms || {};
  const pr = inc.actions.find((x) => x.url);
  const diff = inc.actions.find((x) => x.diff);
  const ev = a.evidence || [];
  $app.innerHTML = `
    <div class="pagehead">
      <a href="#/incidents">← Incidents</a>
      <h1>${esc(inc.alert.labels.alertname || "alert")}</h1>${statusBadge(inc.status)}
      ${inc.alert.labels.severity ? badge(inc.alert.labels.severity, `b-${inc.alert.labels.severity}`) : ""}
      <span class="sub">${target(inc.target)} · ${when(inc.created_at)} · <span class="mono">${esc(inc.id)}</span></span>
      <span style="margin-left:auto;display:flex;gap:6px">
        ${inc.status !== "acknowledged" && inc.status !== "resolved" ? '<button class="btn" data-st="acknowledged">Acknowledge</button>' : ""}
        ${inc.status !== "resolved" ? '<button class="btn primary" data-st="resolved">Resolve</button>' : '<button class="btn" data-st="open">Reopen</button>'}
      </span>
    </div>
    <div class="grid detail">
      <div class="stack">
        <div class="card">
          <h2>Root cause</h2>
          ${(inc.injection || []).length ? '<p class="warn-t">Possible prompt injection: some collected text reads like instructions to a model. Automatic steps are off for this incident; details are in the notes.</p>' : ""}
          <p class="rc">${esc(a.root_cause) || '<span class="muted">No root cause</span>'}</p>
          <dl class="kv">
            <dt>Category</dt><dd>${esc(a.category)}</dd>
            <dt>Confidence</dt><dd>${meter(a.confidence)}</dd>
            <dt>Answered by</dt><dd>${whoBadge(a.answered_by)}</dd>
          </dl>
          ${ev.length ? `<h3>Main evidence</h3><ul class="clean">${ev.slice(0, 4).map((e) => `<li>${esc(e)}</li>`).join("")}</ul>${ev.length > 4 ? `<p class="muted">${ev.length - 4} more under Analysis details below.</p>` : ""}` : ""}
        </div>
        <div class="card">
          <h2>Fix</h2>
          ${rb ? `<p><strong>${esc(rb.title)}</strong> <span class="chip">${esc(rb.id)}</span></p>` : '<p class="muted">No matching runbook.</p>'}
          <p>${esc(a.remediation.description)}</p>
          ${rb && rb.steps.length ? `<ol class="steps">${rb.steps.map((s) => `<li>${esc(s)}</li>`).join("")}</ol>` : ""}
          ${pr ? `<p style="margin-top:10px">Pull request: <a href="${esc(pr.url)}" target="_blank" rel="noopener">${esc(pr.url)}</a> ${badge(pr.status)}</p>` : ""}
          ${diff ? `<details style="margin-top:10px"><summary>Proposed change ${badge(diff.status)}</summary><pre>${esc(diff.diff)}</pre></details>` : ""}
        </div>
        ${actionPlan(inc, state.info)}
      </div>
      <div class="stack">
        <div class="card">
          <h2>Did the fix work?</h2>
          ${verificationBlock(inc.verification, state.info)}
        </div>
        <div class="card">
          <h2>Was this right?</h2>
          <form id="fb">
            <div class="muted">Root cause</div>
            <div class="vote" data-k="root_cause">${["correct", "partial", "wrong"].map((v) => `<button type="button" class="btn" data-v="${v}">${v === "correct" ? "Correct" : v === "partial" ? "Partly" : "Wrong"}</button>`).join("")}</div>
            <div class="muted">Fix</div>
            <div class="vote" data-k="fix">${["correct", "partial", "wrong"].map((v) => `<button type="button" class="btn" data-v="${v}">${v === "correct" ? "Correct" : v === "partial" ? "Partly" : "Wrong"}</button>`).join("")}</div>
            <textarea name="comment" placeholder="What was the real cause or the fix that worked? (optional)"></textarea>
            <div style="display:flex;gap:8px;margin-top:8px;align-items:center">
              <input type="text" name="author" placeholder="Your name" value="${esc(store.get("aiops.author", ""))}" style="flex:1">
              <button class="btn primary" type="submit">Save</button>
            </div>
          </form>
          ${d.feedback.length ? `<h3>Ratings (${d.feedback.length})</h3><ul class="timeline">${d.feedback.slice().reverse().map((f) => `<li><div>${f.root_cause ? `root cause ${voteBadge(f.root_cause)} ` : ""}${f.fix ? `fix ${voteBadge(f.fix)}` : ""}</div>${f.comment ? `<div>${esc(f.comment)}</div>` : ""}<div class="muted">${esc(f.author || "anonymous")} · ${when(f.created_at)}</div></li>`).join("")}</ul>` : ""}
        </div>
        ${d.group && d.group.count > 1 ? `<div class="card"><h2>Grouped alerts ${badge(`${d.group.count}`, "b-grouped")}${d.group.storm ? ` ${badge("storm", "b-live")}` : ""}</h2>
          <p class="muted" style="margin:0">Analysed once; ${d.group.count - 1} more alerts joined this incident. The list is under Grouped alerts below.</p></div>` : ""}
      </div>
    </div>
    <h3 style="margin-top:22px">Details</h3>
    <div class="stack">
      <details class="sec"><summary>Analysis details <span class="muted">evidence score, routing, memory</span></summary>
        <dl class="kv">
          <dt>Evidence score</dt><dd>${meter(a.evidence_score)} <span class="muted">independent of what the model says about itself</span></dd>
          <dt>Model</dt><dd class="mono">${esc(a.answered_by.model || "–")}</dd>
          <dt>Source</dt><dd><span class="mono">${esc(a.source)}</span></dd>
          <dt>Route</dt><dd>${badge(a.route, a.route === "cloud" ? "b-cloud" : "b-local")} <span class="muted">${esc(a.route_reason)}</span></dd>
          ${rb ? `<dt>Runbook</dt><dd class="muted">${esc(rb.description)}</dd>` : ""}
        </dl>
        ${ev.length ? `<h3>All evidence</h3><ul class="clean">${ev.map((e) => `<li>${esc(e)}</li>`).join("")}</ul>` : ""}
        ${a.confidence_reasons.length ? `<h3>Why this confidence</h3><ul class="clean">${a.confidence_reasons.map((e) => `<li>${esc(e)}</li>`).join("")}</ul>` : ""}
          ${a.notes.length ? `<h3>Notes</h3><ul class="clean">${a.notes.map((e) => `<li>${esc(e)}</li>`).join("")}</ul>` : ""}
          ${a.memory ? `<h3>Learned resolution</h3><p>${badge("Memory", "b-memory")} worked ${a.memory.worked}× · failed ${a.memory.failed}× · ${pct(a.memory.success_rate)} success · similarity ${pct(a.memory.similarity)}</p>
            <p class="muted">Earlier incidents: ${(a.memory.incidents || []).map((x) => `<a class="mono" href="#/incident/${esc(x)}">${esc(x)}</a>`).join(", ") || "–"}</p>` : ""}
          ${a.similar && a.similar.length ? `<h3>Similar verified incidents given to the model</h3><ul class="clean">${a.similar.map((x) => `<li>${pct(x.similarity)} · ${esc(x.alert)} · <strong>${esc(x.category)}</strong> · worked ${x.worked}×: ${esc(x.root_cause)}</li>`).join("")}</ul>` : ""}
      </details>
      <details class="sec"><summary>Signals and context <span class="muted">${inc.signals.length} signals · ${inc.context.log_templates.length} log patterns · ${inc.context.metrics.length} metrics${inc.context.errors.length ? ` · ${inc.context.errors.length} collector errors` : ""}</span></summary>
        ${inc.signals.length ? `<table><thead><tr><th>Signal</th><th>Detail</th><th class="num">Weight</th></tr></thead><tbody>${inc.signals.map((s) => `<tr><td><span class="chip">${esc(s.kind)}</span></td><td>${esc(s.detail)}</td><td class="num">${s.weight.toFixed(1)}</td></tr>`).join("")}</tbody></table>` : '<p class="muted">No deterministic signal.</p>'}
          ${inc.context.log_templates.length ? `<h3>Log patterns (Drain3)</h3><table><thead><tr><th class="num">Count</th><th>Template</th></tr></thead><tbody>${inc.context.log_templates.slice(0, 12).map((l) => `<tr><td class="num">${l.count}</td><td class="mono" style="${l.is_error ? "color:var(--bad)" : ""}">${esc(l.template)}</td></tr>`).join("")}</tbody></table>` : ""}
          ${inc.context.metrics.length ? `<h3>Metrics</h3><table><thead><tr><th>Metric</th><th class="num">Last</th><th class="num">Max</th></tr></thead><tbody>${inc.context.metrics.map((m) => `<tr><td>${esc(m.name)}</td><td class="num">${m.last ?? "–"} ${esc(m.unit)}</td><td class="num">${m.max ?? "–"} ${esc(m.unit)}</td></tr>`).join("")}</tbody></table>` : ""}
          ${(inc.context.findings || []).length ? `<h3>Infrastructure, database and network</h3><table><thead><tr><th>Source</th><th>Finding</th><th>Detail</th></tr></thead><tbody>${inc.context.findings.map((f) => `<tr><td><span class="chip">${esc(f.source)}</span></td><td>${esc(f.kind)}</td><td>${esc(f.detail)}</td></tr>`).join("")}</tbody></table>` : ""}
          ${(inc.context.traces || []).length ? `<h3>Traces</h3><table><thead><tr><th>Operation</th><th class="num">Errors</th><th>Fails in</th><th class="num">p95</th><th>Sample</th></tr></thead><tbody>${inc.context.traces.map((t) => `<tr><td><span class="chip">${esc(t.source)}</span>${esc(t.service)} ${esc(t.operation)}</td><td class="num">${t.error_spans}/${t.total}</td><td>${esc(t.downstream || "–")}</td><td class="num">${ms(t.p95_ms)}</td><td class="mono">${esc(t.sample)}</td></tr>`).join("")}</tbody></table>` : ""}
          ${inc.context.changes.length ? `<h3>Recent changes</h3><ul class="clean">${inc.context.changes.map((c) => `<li><span class="chip">${esc(c.source)}</span>${esc(c.description)}</li>`).join("")}</ul>` : ""}
          ${inc.context.events.length ? `<details><summary>Kubernetes events (${inc.context.events.length})</summary><pre>${esc(inc.context.events.join("\n"))}</pre></details>` : ""}
          ${inc.context.errors.length ? `<h3>Collector errors</h3><ul class="clean">${inc.context.errors.map((e) => `<li class="muted">${esc(e)}</li>`).join("")}</ul>` : ""}
      </details>
      ${a.second_opinion ? `<details class="sec"><summary>Cloud second opinion <span class="muted">${a.second_opinion.agrees_with_local ? "agreed" : "disagreed"} · ${esc(a.second_opinion.model)}</span></summary>
          <dl class="kv"><dt>Model</dt><dd class="mono">${esc(a.second_opinion.model)}</dd>
          <dt>Took</dt><dd>${ms(a.second_opinion.ms)}</dd>
          <dt>Said</dt><dd>${esc(a.second_opinion.category)} · ${pct(a.second_opinion.confidence)} · evidence ${pct(a.second_opinion.evidence_score)}</dd>
          <dt>Agrees with local</dt><dd>${a.second_opinion.agrees_with_local ? badge("yes", "b-correct") : badge("no", "b-wrong")}</dd>
          <dt>Masking</dt><dd>${a.second_opinion.placeholders} names replaced · ${a.second_opinion.secrets_removed} secrets removed</dd></dl>
          <p class="muted">${esc(a.second_opinion.root_cause)}</p>
          <details><summary>Exactly what was sent</summary><pre>${esc(a.second_opinion.sent_payload)}</pre></details></details>` : ""}
      ${a.deep_investigation ? `<details class="sec"><summary>Deep investigation <span class="muted">${esc(a.deep_investigation.name)}</span></summary>
          <dl class="kv"><dt>Engine</dt><dd>${badge(kindLabel[a.deep_investigation.kind] || a.deep_investigation.kind, `b-${a.deep_investigation.kind}`)} <span class="mono">${esc(a.deep_investigation.name)}</span></dd>
          <dt>Took</dt><dd>${ms(a.deep_investigation.ms)}</dd>
          <dt>Said</dt><dd>${esc(a.deep_investigation.category)} · ${pct(a.deep_investigation.confidence)} · evidence ${pct(a.deep_investigation.evidence_score)}</dd>
          <dt>Used</dt><dd>${a.deep_investigation.used ? badge("yes", "b-correct") : badge("no, previous result kept")}</dd></dl>
          <p class="muted">${esc(a.deep_investigation.root_cause)}</p></details>` : ""}
      <details class="sec"><summary>Response time and model calls <span class="muted">${ms(t.total)}</span></summary>
        ${waterfall(t)}
        ${inc.model_calls.length ? `<h3>Model calls</h3><table><thead><tr><th>Model</th><th class="num">Took</th><th class="num">Tokens in/out</th><th></th></tr></thead><tbody>
            ${inc.model_calls.map((c) => `<tr><td>${badge(kindLabel[c.kind] || c.kind, `b-${c.kind}`)} <span class="mono">${esc(c.name)}</span></td><td class="num">${ms(c.ms)}</td><td class="num">${c.prompt_tokens ?? "–"} / ${c.completion_tokens ?? "–"}</td><td>${c.ok ? badge("ok", "b-correct") : `<span title="${esc(c.error)}">${badge("failed", "b-wrong")}</span>`}</td></tr>`).join("")}
          </tbody></table>` : '<p class="muted">No model was called (rules only).</p>'}
      </details>
      <details class="sec"><summary>Alert <span class="muted">labels and annotations</span></summary>
        <div>${Object.entries(inc.alert.labels).map(([k, v]) => `<span class="chip">${esc(k)}=${esc(v)}</span>`).join("")}</div>
          ${Object.keys(inc.alert.annotations).length ? `<dl class="kv" style="margin-top:8px">${Object.entries(inc.alert.annotations).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>` : ""}
          <p class="muted">Fired ${when(inc.alert.startsAt)} · received ${when(inc.received_at)}</p>
      </details>
      ${d.group && d.group.count > 1 ? `<details class="sec"><summary>Grouped alerts <span class="muted">${d.group.count} · key ${esc(d.group.key)}</span></summary>
        <ul class="timeline">${d.group.alerts.slice().reverse().slice(0, 30).map((x) => `<li><strong>${esc(x.alertname)}</strong> <span class="muted">${when(x.at)} · ${esc(x.reason)}</span>${x.summary ? `<div class="muted">${esc(x.summary)}</div>` : ""}</li>`).join("")}</ul></details>` : ""}
      <details class="sec"><summary>Timeline <span class="muted">${d.timeline.length} audit events</span></summary>
        ${d.timeline.length ? `<ul class="timeline">${d.timeline.map((e) => `<li><strong>${esc(e.event.replace(/_/g, " "))}</strong> <span class="muted">${new Date(e.ts).toLocaleTimeString()}</span>${eventDetail(e)}</li>`).join("")}</ul>` : '<p class="muted">No audit events.</p>'}
      </details>
    </div>`;

  document.querySelectorAll("[data-plan]").forEach((b) => b.onclick = async () => {
    const approve = b.dataset.plan === "approve";
    if (approve && !confirm("Run the waiting actions now? They change the system through the configured tools.")) return;
    const note = (document.getElementById("planNote") || {}).value || "";
    b.disabled = true;
    try {
      const r = await api(`/api/incidents/${encodeURIComponent(id)}/actions/${b.dataset.plan}`, { method: "POST", body: JSON.stringify({ note }) });
      const failed = r.action_plan.filter((x) => x.status === "failed").length;
      toast(approve ? (failed ? `${failed} step failed` : "Actions ran") : "Rejected");
    } catch (err) { toast(`Failed: ${err.message}`); }
    viewIncident(id);
  });
  // Links from Teams (and other chat cards) open the incident at the rating or the "fix applied" box.
  const want = (location.hash.split("?do=")[1] || "").split("&")[0];
  const target = want === "rate" ? document.getElementById("fb") : want === "applied" ? document.getElementById("applied") : null;
  if (target) {
    const card = target.closest(".card") || target;
    card.scrollIntoView({ behavior: "smooth", block: "center" });
    card.classList.add("flash");
    if (want === "applied") document.getElementById("appliedNote").focus();
  }
  const ap = document.getElementById("applied");
  if (ap) ap.onclick = async () => {
    const note = document.getElementById("appliedNote").value || "";
    await api(`/api/incidents/${encodeURIComponent(id)}/applied`, { method: "POST", body: JSON.stringify({ note }) });
    toast("Watching for the problem to come back"); viewIncident(id);
  };
  document.querySelectorAll("[data-st]").forEach((b) => b.onclick = async () => {
    await api(`/api/incidents/${encodeURIComponent(id)}/status`, { method: "POST", body: JSON.stringify({ status: b.dataset.st }) });
    toast(`Marked ${b.dataset.st}`); viewIncident(id);
  });
  const chosen = { root_cause: null, fix: null };
  document.querySelectorAll(".vote").forEach((g) => g.querySelectorAll("button").forEach((b) => b.onclick = () => {
    g.querySelectorAll("button").forEach((x) => x.classList.remove("on")); b.classList.add("on"); chosen[g.dataset.k] = b.dataset.v;
  }));
  document.getElementById("fb").onsubmit = async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const body = { root_cause: chosen.root_cause, fix: chosen.fix, comment: fd.get("comment") || "", author: fd.get("author") || null };
    if (!body.root_cause && !body.fix && !body.comment) { toast("Pick a rating or write a comment"); return; }
    if (body.author) store.set("aiops.author", body.author);
    await api(`/api/incidents/${encodeURIComponent(id)}/feedback`, { method: "POST", body: JSON.stringify(body) });
    toast("Thanks, rating saved"); viewIncident(id);
  };
}

function waterfall(t) {
  const total = t.total || 1, rows = [];
  let offset = t.queue || 0;
  const full = total + offset;
  if (t.queue) rows.push(["Waiting in queue", 0, t.queue, "queue"]);
  const order = [["collect", "Collect context"], ["preprocess", "Log summary + signals"], ["llm", "Local AI"], ["cloud", "Cloud AI"], ["act", "Patch / PR / notify"]];
  for (const [k, label] of order) {
    if (t[k] == null) continue;
    rows.push([label, offset, t[k], k]);
    offset += t[k];
  }
  const sub = Object.entries(t).filter(([k]) => k.startsWith("collect.")).map(([k, v]) => `<span class="chip">${esc(k.slice(8))} ${ms(v)}</span>`).join("");
  return `<div class="wf">${rows.map(([label, start, dur, k]) => `<span>${label}</span><span class="track"><span class="seg-bar ${k}" style="left:${(start / full) * 100}%;width:${Math.max(0.8, (dur / full) * 100)}%"></span></span><span class="num">${ms(dur)}</span>`).join("")}
    <strong>Total</strong><span></span><strong class="num">${ms(t.total)}</strong></div>
    ${sub ? `<div style="margin-top:8px" class="muted">Collectors: ${sub}</div>` : ""}`;
}
function eventDetail(e) {
  const d = e.data || {};
  const bits = [];
  if (d.name || d.model) bits.push(esc(d.name || d.model));
  if (d.ms != null) bits.push(ms(d.ms));
  if (d.route) bits.push(`${esc(d.route)}: ${esc(d.reason || "")}`);
  if (d.category) bits.push(`${esc(d.category)} ${d.confidence != null ? pct(d.confidence) : ""}`);
  if (d.status) bits.push(esc(d.status));
  if (d.root_cause || d.fix) bits.push(`root cause ${esc(d.root_cause || "–")}, fix ${esc(d.fix || "–")}`);
  if (d.error) bits.push(`<span style="color:var(--bad)">${esc(String(d.error).slice(0, 140))}</span>`);
  return bits.length ? `<div class="muted">${bits.join(" · ")}</div>` : "";
}

function verificationBlock(v, info) {
  const hours = info && info.verification ? info.verification.window_hours : 24;
  if (!v) {
    return `<p class="muted">After you apply the fix, the copilot watches for ${hours} h. If the problem does not come back and the alert resolves, it learns this root cause and fix and answers the same problem from memory next time, without asking a model.</p>
      <input type="text" id="appliedNote" placeholder="What did you do? (optional)" style="width:100%">
      <button class="btn primary" id="applied" style="margin-top:8px">Fix applied, start watching</button>`;
  }
  const learned = v.learned ? `<p class="muted">Learned: worked ${v.learned.worked}× · failed ${v.learned.failed}× · ${v.learned.trusted ? "answered from memory from now on" : "not trusted yet"}</p>` : "";
  return `<p>${badge(v.status, `b-${v.status}`)} <span>applied</span> ${when(v.applied_at)} <span>by</span> ${esc(v.applied_by)} (${esc(v.source)})</p>
    ${v.status === "watching" ? `<p class="muted">Watching until ${esc(new Date(v.until).toLocaleString())}; ${(v.checks || []).length} checks without recurrence.</p>` : `<p>${esc(v.reason || "")}</p>`}
    ${v.note ? `<p class="muted">${esc(v.note)}</p>` : ""}${learned}`;
}

// ---------- knowledge ----------
async function viewKnowledge() {
  const rows = await api("/api/knowledge");
  $app.innerHTML = `
    <div class="pagehead"><h1>Knowledge</h1><span class="sub">Root causes and fixes the copilot learned from verified incidents and operator ratings</span></div>
    <div class="card tablewrap">${rows.length ? `<table><thead><tr><th>Alert</th><th>Target</th><th>Category</th><th>Root cause</th><th>Runbook</th><th class="num">Worked</th><th class="num">Failed</th><th>Answer from memory</th><th>Updated</th></tr></thead><tbody>
      ${rows.map((r) => `<tr><td><strong>${esc(r.alert)}</strong></td><td><span class="chip">${esc(r.target)}</span></td><td>${esc(r.category)}</td><td><div class="clip">${esc(r.root_cause)}</div></td><td class="mono">${esc(r.runbook_id || "–")}</td><td class="num">${r.successes}</td><td class="num">${r.failures}</td><td>${r.trusted ? badge("yes", "b-memory") : badge("not yet")}</td><td>${when(r.updated_at)}</td></tr>`).join("")}
    </tbody></table>` : '<div class="empty">Nothing learned yet. Mark a fix as applied on an incident; after the verification window it shows up here.</div>'}</div>`;
}

// ---------- action plan ----------
const stepCls = { awaiting_approval: "b-open", approved: "b-local", running: "b-local", succeeded: "b-correct", failed: "b-wrong", rejected: "", skipped: "" };
function actionPlan(inc, info) {
  const plan = inc.action_plan || [];
  if (!plan.length) return "";
  const waiting = plan.some((x) => x.status === "awaiting_approval");
  return `<div class="card"><h2>Actions</h2>
    <p class="muted">${t("plan_from", { runbook: esc(plan[0].runbook_id || "–") }, 'From runbook <span class="chip">{runbook}</span>. Steps run in order through the configured tools; a failing step stops the rest.')}</p>
    <table><thead><tr><th>#</th><th>Action</th><th>Parameters</th><th>State</th><th>Decided</th><th>Result</th></tr></thead><tbody>
      ${plan.map((x) => `<tr><td>${esc(x.id)}</td><td><strong>${esc(x.action)}</strong> <span class="chip">${esc(x.kind)}</span></td>
        <td>${Object.entries(x.params || {}).map(([k, v]) => `<span class="chip">${esc(k)}=${esc(typeof v === "object" ? JSON.stringify(v) : v)}</span>`).join("")}</td>
        <td>${badge(x.status.replace(/_/g, " "), stepCls[x.status] || "")}${x.auto ? ` ${badge("allow-listed")}` : ""}</td>
        <td>${x.decided_by ? `${esc(x.decided_by)} <span class="muted">${when(x.decided_at)}</span>` : '<span class="muted">–</span>'}</td>
        <td>${x.url ? `<a href="${esc(x.url)}" target="_blank" rel="noopener">${esc(x.detail || x.url)}</a>` : esc(x.detail) || '<span class="muted">–</span>'}</td></tr>`).join("")}
    </tbody></table>
    ${waiting ? `<div style="display:flex;gap:8px;margin-top:8px;align-items:center">
      <input type="text" id="planNote" placeholder="Note for the audit log (optional)" style="flex:1">
      <button class="btn" data-plan="reject">Reject</button>
      <button class="btn primary" data-plan="approve">Approve and run</button></div>
      <p class="muted">${t("plan_role", { role: esc((info && info.approver_role) || "operator") }, "Needs the {role} role. Every decision is in the audit log.")}</p>` : ""}
  </div>`;
}

// ---------- alerts ----------
async function viewAlerts() {
  const [rows, inputs] = [await api("/api/alerts"), await api("/api/inputs")];
  const source = decodeURIComponent(location.hash.split("?source=")[1] || "");
  const shown = source ? rows.filter((r) => r.labels.aiops_source === source) : rows;
  const hidden = ["alertname", "severity", "aiops_source", "aiops_source_kind"];
  const dec = { queued: "", analysed: "b-local", grouped: "b-grouped", deduplicated: "", resolved: "b-resolved", failed: "b-wrong" };
  $app.innerHTML = `
    <div class="pagehead"><h1>Alerts</h1><span class="sub">Everything the inputs received, including duplicates and resolved notifications</span></div>
    <div class="filters"><select id="srcSel" aria-label="Input"><option value="">All inputs</option>
      ${inputs.map((x) => `<option value="${esc(x.name)}" ${x.name === source ? "selected" : ""}>${esc(x.name)} (${x.received})</option>`).join("")}</select>
      <span class="muted">${shown.length} shown</span></div>
    <div class="card tablewrap">${shown.length ? `<table><thead><tr><th>Received</th><th>Source</th><th>Alert</th><th>Severity</th><th>State</th><th>What happened</th><th>Labels</th><th>Incident</th></tr></thead><tbody>
      ${shown.map((r) => `<tr>
        <td>${when(r.received_at)}</td><td>${r.labels.aiops_source ? `<span class="chip">${esc(r.labels.aiops_source)}</span>` : '<span class="muted">–</span>'}</td>
        <td><strong>${esc(r.name)}</strong>${r.annotations.summary ? `<div class="muted">${esc(r.annotations.summary)}</div>` : ""}</td>
        <td>${r.labels.severity ? badge(r.labels.severity, `b-${r.labels.severity}`) : "–"}</td>
        <td>${badge(r.status, r.status === "firing" ? "b-open" : "b-resolved")}</td>
        <td>${badge(r.decision, dec[r.decision] || "")}</td>
        <td><details><summary class="muted">${Object.keys(r.labels).filter((k) => !hidden.includes(k)).length} labels</summary>${Object.entries(r.labels).filter(([k]) => !hidden.includes(k)).map(([k, v]) => `<span class="chip">${esc(k)}=${esc(v)}</span>`).join("")}</details></td>
        <td>${r.incident_id ? `<a href="#/incident/${esc(r.incident_id)}" class="mono">${esc(r.incident_id)}</a>` : "–"}</td>
      </tr>`).join("")}
    </tbody></table>` : '<div class="empty">No alerts received yet.</div>'}</div>`;
  document.getElementById("srcSel").onchange = (e) => { location.hash = e.target.value ? `#/alerts?source=${encodeURIComponent(e.target.value)}` : "#/alerts"; };
}

// ---------- integrations (read-only; configured in the Helm values) ----------
const dash = '<span class="muted">–</span>';
const short = (t, n = 160) => (t && t.length > n ? `<span title="${esc(t)}">${esc(t.slice(0, n))}…</span>` : esc(t));
const chips = (xs) => (xs && xs.length ? xs.map((x) => `<span class="chip">${esc(x)}</span>`).join("") : dash);
const kvChips = (o) => (o && Object.keys(o).length ? Object.entries(o).map(([k, v]) => `<span class="chip">${esc(k)}=${esc(typeof v === "object" ? JSON.stringify(v) : v)}</span>`).join("") : dash);
const creds = (cs) => (cs && cs.length ? cs.map((c) => `<span class="chip" title="${c.set ? "set" : "not set in the pod"}"><span class="dot ${c.set ? "ok" : "bad"}"></span>${esc(c.env)}</span>`).join("") : '<span class="muted">none</span>');
const valuesNote = (path, doc) => `<div class="note">${t("note_values", { path: esc(path), doc: esc(doc) }, "Configured in the Helm values under <code>{path}</code> (see <code>{doc}</code>). Change them there and run <code>helm upgrade</code>; this page only shows them. Secrets stay in the Secret: only the variable names are shown, with a green dot when the pod has them.")}</div>`;
const stateDot = (bad, warn) => `<span class="dot ${bad ? "bad" : warn ? "warn" : "ok"}"></span>`;

async function viewInputs() {
  const rows = await api("/api/inputs");
  $app.innerHTML = `
    <div class="pagehead"><h1>Inputs</h1><span class="sub">Where alerts come from</span></div>
    ${valuesNote("config.inputs", "docs/inputs.md")}
    <div class="cards">${rows.map((x) => `<div class="card icard">
      <h2>${stateDot(x.last_error)}${esc(x.name)} <span class="chip">${esc(x.kind)}</span></h2>
      <dl class="kv">
        <dt>How</dt><dd class="mono">${x.path ? `POST ${esc(x.path)}` : `poll${x.url ? ` ${esc(x.url)}` : ""}${x.interval_s ? ` every ${x.interval_s} s` : ""}`}</dd>
        <dt>Alerts</dt><dd><a href="#/alerts?source=${encodeURIComponent(x.name)}">${x.received} received</a>${x.last_ok ? ` · last ${when(x.last_ok)}` : ""}</dd>
        <dt>Filters</dt><dd>${kvChips(x.filters)}</dd>
        <dt>Credentials</dt><dd>${creds(x.credentials)}</dd>
        ${x.last_error ? `<dt>Last error</dt><dd class="bad-t">${short(x.last_error)}</dd>` : ""}
      </dl>
      <div class="values" style="margin-top:8px">${esc(x.values || "")}</div></div>`).join("") || '<div class="card empty">No input configured.</div>'}</div>`;
}

async function viewCollectors() {
  const rows = await api("/api/collectors");
  const ext = rows.filter((c) => !c.builtin), bi = rows.filter((c) => c.builtin);
  const card = (c) => `<div class="card icard">
      <h2>${stateDot(c.failing)}${esc(c.name)} ${c.builtin ? "" : `<span class="chip">${esc(c.kind)}</span>`}</h2>
      <dl class="kv">
        <dt>Reads</dt><dd>${esc(c.data || "–")}</dd>
        <dt>Where</dt><dd class="mono">${esc(c.url || "–")}</dd>
        ${c.namespaces.length || c.workloads.length ? `<dt>Only for</dt><dd>${chips([...c.namespaces, ...c.workloads])}</dd>` : ""}
        ${Object.keys(c.params || {}).length ? `<dt>Parameters</dt><dd>${kvChips(c.params)}</dd>` : ""}
        ${c.lookback_minutes ? `<dt>Look back</dt><dd>${c.lookback_minutes} min · timeout ${c.timeout_s} s</dd>` : ""}
        ${c.credentials.length ? `<dt>Credentials</dt><dd>${creds(c.credentials)}</dd>` : ""}
        <dt>State</dt><dd>${!c.incidents ? "not used yet" : c.failing ? '<span class="bad-t">failed on the latest incident</span>' : '<span class="ok-t">worked on the latest incident</span>'}</dd>
        ${c.last_error ? (c.failing ? `<dt>Error</dt><dd class="bad-t">${short(c.last_error)} <span class="muted">${when(c.last_error_at)}</span></dd>`
          : `<dt>Earlier</dt><dd><details><summary class="muted">failed in ${c.errors} of the last ${c.incidents} incidents, last ${when(c.last_error_at)}</summary><span class="muted">${short(c.last_error)}</span></details></dd>`) : ""}
      </dl>
      <div class="values" style="margin-top:8px">${esc(c.values)}</div></div>`;
  $app.innerHTML = `
    <div class="pagehead"><h1>Collectors</h1><span class="sub">Read-only sources the copilot asks for evidence on every incident</span></div>
    ${valuesNote("config.collectors (and the built-in blocks)", "docs/collectors.md")}
    ${ext.length ? `<h3>Tools</h3><div class="cards">${ext.map(card).join("")}</div>` : ""}
    <h3>Built in</h3><div class="cards">${bi.map(card).join("")}</div>`;
}

async function viewActions() {
  const v = await api("/api/actions");
  const p = v.policy;
  const level = ["Analyse and notify", "Also open pull requests", "Also plan actions; a person approves each run", "Also run allow-listed steps without waiting"][p.autonomy_level] || "";
  $app.innerHTML = `
    <div class="pagehead"><h1>Actions</h1><span class="sub">What the copilot may ask your delivery systems to do</span></div>
    ${valuesNote("config.actions and config.policy", "docs/actions.md")}
    <div class="grid kpis five">
      ${kpi("Autonomy level", p.autonomy_level, esc(level))}
      ${kpi("Waiting for approval", v.waiting, v.waiting ? '<a href="#/incidents">open the incidents</a>' : "nothing waiting")}
      ${kpi("Approver role", esc(p.approver_role), "can approve and reject")}
      ${kpi("Auto-approved steps", p.auto_approve.length, p.auto_approve.length ? p.auto_approve.map(esc).join(", ") : "none: every step waits")}
      ${kpi("Verify after actions", p.verify_after_actions ? "yes" : "no", p.environment === "live" ? `live: actions ${p.allow_actions ? "allowed" : "not allowed"}` : "lab environment")}
    </div>
    ${p.autonomy_level < 2 ? `<div class="note">${t("note_level", {}, "Actions only run from autonomy level 2 (<code>policy.autonomy_level</code>). At this level they are listed but never planned.")}</div>` : ""}
    <div class="cards">${v.actions.map((a) => {
      const runs = a.runs || {};
      const total = Object.values(runs).reduce((n, x) => n + x, 0);
      return `<div class="card icard">
      <h2>${stateDot(runs.failed, !a.runbooks.length)}${esc(a.name)} <span class="chip">${esc(a.kind)}</span></h2>
      <dl class="kv">
        <dt>Calls</dt><dd class="mono">${esc(a.url || "–")}</dd>
        <dt>Used by</dt><dd>${a.runbooks.length ? chips(a.runbooks) : '<span class="warn-t">no runbook names this action</span>'}</dd>
        <dt>Parameters</dt><dd>${kvChips(a.params)}</dd>
        <dt>Approval</dt><dd>${a.auto_approved.length ? `auto for ${chips(a.auto_approved)}` : "always asks a person"}</dd>
        <dt>Credentials</dt><dd>${creds(a.credentials)}</dd>
        <dt>Runs</dt><dd>${total ? kvChips(runs) : '<span class="muted">none yet</span>'}</dd>
        ${a.last ? `<dt>Last</dt><dd>${badge(a.last.status.replace(/_/g, " "), stepCls[a.last.status] || "")} <a class="mono" href="#/incident/${esc(a.last.incident)}">${esc(a.last.incident)}</a> ${when(a.last.at)}</dd>` : ""}
      </dl>
      <div class="values" style="margin-top:8px">${esc(a.values)}</div></div>`;
    }).join("") || '<div class="card empty">No action configured. Remediation stays a proposed patch or pull request.</div>'}</div>`;
}

async function viewNotifications() {
  const rows = await api("/api/notifications");
  $app.innerHTML = `
    <div class="pagehead"><h1>Notifications</h1><span class="sub">Who hears about incidents, and when</span></div>
    ${valuesNote("config.notifications", "docs/notifications.md")}
    <div class="cards">${rows.map((c) => `<div class="card icard">
      <h2>${stateDot(c.last_error && (!c.last_ok || c.last_ok < (c.last_error_at || "")), c.failed)}${esc(c.name)} <span class="chip">${esc(c.kind)}</span>
        <button class="btn" style="margin-left:auto" data-test="${esc(c.name)}">Send test</button></h2>
      <dl class="kv">
        ${c.url || c.channel ? `<dt>Goes to</dt><dd class="mono">${esc([c.url, c.channel].filter(Boolean).join(" "))}</dd>` : ""}
        <dt>Events</dt><dd>${chips(c.events)}</dd>
        <dt>Filters</dt><dd>${kvChips(c.filters)}</dd>
        <dt>Credentials</dt><dd>${creds(c.credentials)}</dd>
        <dt>Delivered</dt><dd>${c.sent} sent · ${c.failed ? `<span class="bad-t">${c.failed} failed</span>` : "0 failed"}${c.last_ok ? ` · last ${when(c.last_ok)}` : ""}</dd>
        ${c.last_error ? `<dt>Last error</dt><dd class="bad-t">${short(c.last_error)}</dd>` : ""}
      </dl>
      <div class="values" style="margin-top:8px">${esc(c.values || "")}</div></div>`).join("") || '<div class="card empty">No notification channel configured: incidents are only logged.</div>'}</div>`;
  document.querySelectorAll("[data-test]").forEach((b) => b.onclick = async () => {
    b.disabled = true;
    try {
      const r = await api(`/api/notifications/${encodeURIComponent(b.dataset.test)}/test`, { method: "POST" });
      toast(r.status === "sent" ? `Test sent to ${r.channel}` : `Failed: ${r.detail}`);
    } catch (err) { toast(`Failed: ${err.message}`); }
    viewNotifications();
  });
}

// ---------- models ----------
async function viewModels() {
  const [s, i] = [await api("/api/stats"), state.info || (await api("/api/info"))];
  const gw = i.gateway && i.gateway.enabled ? await api("/api/gateway").catch(() => ({ enabled: true, models: [], error: "gateway metrics unreachable" })) : null;
  $app.innerHTML = `
    <div class="pagehead"><h1>Models</h1><span class="sub">Local models are tried in order; the cloud is asked only when the local evidence is weak</span></div>
    <div class="grid two">
      <div class="card"><h2>Configured</h2>
        <table><thead><tr><th>#</th><th>Name</th><th>Model</th><th>Where</th></tr></thead><tbody>
          ${i.local_models.map((m, n) => `<tr><td>${n + 1}</td><td>${esc(m.name)}</td><td class="mono">${esc(m.model)}</td><td>${badge("Local AI", "b-local")}</td></tr>`).join("") || '<tr><td colspan="4" class="muted">No local model (rules only)</td></tr>'}
          <tr><td>☁</td><td>${i.cloud.enabled ? "second opinion" : "cloud"}</td><td class="mono">${esc(i.cloud.model || "–")}</td><td>${i.cloud.enabled ? badge(`Cloud AI · ${i.cloud.provider}`, "b-cloud") : badge("off")}</td></tr>
        </tbody></table>
        <p class="muted">Cloud is asked when min(confidence, evidence score) &lt; ${pct(i.cloud.min_local_confidence)}.${i.cloud.local_only_namespaces.length ? ` Never for: ${i.cloud.local_only_namespaces.map((n) => `<span class="chip">${esc(n)}</span>`).join("")}` : ""}</p>
      </div>
      <div class="card"><h2>Accuracy by answering model</h2>${answererTable(s.answered_by)}</div>
      <div class="card" style="grid-column:1/-1"><h2>Model calls</h2>
        ${s.models.length ? `<div class="tablewrap"><table><thead><tr><th>Model</th><th class="num">Calls</th><th class="num">Success</th><th class="num">p50</th><th class="num">p95</th><th class="num">max</th><th class="num">Avg tokens in</th><th class="num">Avg tokens out</th></tr></thead><tbody>
          ${s.models.map((m) => `<tr><td>${badge(kindLabel[m.kind] || m.kind, `b-${m.kind}`)} <span class="mono">${esc(m.name)}</span></td><td class="num">${m.calls}</td><td class="num">${pct(m.success_rate)}</td><td class="num">${ms(m.latency_ms.p50)}</td><td class="num">${ms(m.latency_ms.p95)}</td><td class="num">${ms(m.latency_ms.max)}</td><td class="num">${m.avg_prompt_tokens == null ? "–" : Math.round(m.avg_prompt_tokens)}</td><td class="num">${m.avg_completion_tokens == null ? "–" : Math.round(m.avg_completion_tokens)}</td></tr>`).join("")}
        </tbody></table></div>` : '<div class="empty">No model calls yet</div>'}
      </div>
      ${gw ? gatewayCard(gw) : ""}
    </div>`;
}

// Per-model usage from the LLM gateway's metrics (ADR 0008): all traffic through it, since it started.
function gatewayCard(gw) {
  const n = (x) => (x == null ? "–" : Number(x).toLocaleString());
  const usd = (x) => (x == null ? "–" : `$${Number(x).toFixed(x > 0 && x < 0.01 ? 4 : 2)}`);
  const rows = gw.models || [];
  return `<div class="card" style="grid-column:1/-1"><h2>LLM gateway usage</h2>
    <p class="muted"><span>Every model call goes through Agentgateway.</span> ${gw.url ? `<span class="mono">${esc(gw.url)}</span> ` : ""}<span>Totals since the gateway started.</span></p>
    ${gw.error ? `<div class="empty">${esc(gw.error)}</div>` : rows.length ? `<div class="tablewrap"><table><thead><tr><th>Model</th><th>Provider</th><th class="num">Requests</th><th class="num">Errors</th><th class="num">Avg latency</th><th class="num">Tokens in</th><th class="num">Tokens out</th><th class="num">Cost</th></tr></thead><tbody>
      ${rows.map((m) => `<tr><td class="mono">${esc(m.model)}</td><td>${m.providers.map((p) => `<span class="chip">${esc(p)}</span>`).join("") || "–"}</td><td class="num">${n(m.requests)}</td><td class="num">${m.errors ? `${n(m.errors)} (${pct(m.error_rate, 1)})` : "0"}</td><td class="num">${ms(m.avg_latency_ms)}</td><td class="num">${n(m.input_tokens)}</td><td class="num">${n(m.output_tokens)}</td><td class="num">${usd(m.cost_usd)}</td></tr>`).join("")}
    </tbody></table></div>` : '<div class="empty">No requests through the gateway yet</div>'}
  </div>`;
}

// ---------- router ----------
async function route() {
  const h = location.hash.replace(/^#\/?/, "");
  const [page, arg] = h.split("?")[0].split("/");
  const key = page === "incident" ? "incidents" : page || "dashboard";
  document.querySelectorAll(".sidenav a").forEach((a) => a.classList.toggle("active", a.dataset.route === key));
  document.getElementById("sidenav").classList.remove("open");
  try {
    if (page === "incident" && arg) await viewIncident(decodeURIComponent(arg));
    else if (page === "incidents") await viewIncidents();
    else if (page === "alerts") await viewAlerts();
    else if (page === "models") await viewModels();
    else if (page === "knowledge") await viewKnowledge();
    else if (page === "reports") await viewReports();
    else if (page === "inputs") await viewInputs();
    else if (page === "collectors") await viewCollectors();
    else if (page === "actions") await viewActions();
    else if (page === "notifications") await viewNotifications();
    else await viewDashboard();
  } catch (err) {
    $app.innerHTML = `<div class="card empty">Could not load: ${esc(err.message)}</div>`;
  }
}

function schedule() {
  clearInterval(state.timer);
  const on = document.getElementById("autorefresh").checked;
  store.set("aiops.live", on ? "1" : "0");
  if (on) state.timer = setInterval(() => {
    // Don't refresh under the operator's hands while they type feedback or a search.
    const a = document.activeElement;
    if (a && (a.tagName === "TEXTAREA" || a.tagName === "INPUT")) return;
    if (location.hash.startsWith("#/incident/")) return;
    route(); loadInfo();
  }, 10000);
}

document.getElementById("autorefresh").checked = store.get("aiops.live", "1") === "1";
document.getElementById("autorefresh").onchange = schedule;
document.getElementById("menuBtn").onclick = () => document.getElementById("sidenav").classList.toggle("open");
window.addEventListener("hashchange", route);
loadInfo().then(route);
schedule();
