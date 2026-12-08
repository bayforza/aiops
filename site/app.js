/* AIOps Copilot Academy: a tiny, dependency-free player for animated topology lessons. */
(() => {
  "use strict";
  const SVG = "http://www.w3.org/2000/svg";
  const { NODES, REGIONS, EDGES, LESSONS, KPI_LABELS } = window.ACADEMY;
  const ALIAS = window.ACADEMY.ALIAS || {};
  const R = (id) => ALIAS[id] || id; // lesson ids that were merged into another box
  const COLORS = {
    alert: "var(--c-alert)", data: "var(--c-data)", ai: "var(--c-ai)", mem: "var(--c-mem)",
    ok: "var(--c-ok)", bad: "var(--c-bad)", cloud: "var(--c-cloud)", ui: "var(--accent)",
  };
  const RAW = { alert: "#ff9f43", data: "#2ed1c3", ai: "#a78bfa", mem: "#f5c542", ok: "#3ddc84", bad: "#ff5d6c",
    cloud: "#ff6bd5", ui: "#5b9dff" };
  const NW = 144, NH = 54;
  const $ = (id) => document.getElementById(id);
  const stage = $("stage");

  let lessonIdx = 0, stepIdx = 0, playing = true, speed = 1, stepStart = 0, stepDur = 7000, pausedAt = 0;
  let packets = [];

  const el = (tag, attrs = {}, parent) => {
    const e = document.createElementNS(SVG, tag);
    for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
    if (parent) parent.appendChild(e);
    return e;
  };

  function pathD(a, b) {
    const A = NODES[a], B = NODES[b];
    const dx = B.x - A.x, dy = B.y - A.y;
    if (Math.abs(dx) >= Math.abs(dy)) {
      return `M${A.x},${A.y} C${A.x + dx * 0.5},${A.y} ${B.x - dx * 0.5},${B.y} ${B.x},${B.y}`;
    }
    return `M${A.x},${A.y} C${A.x},${A.y + dy * 0.5} ${B.x},${B.y - dy * 0.5} ${B.x},${B.y}`;
  }

  // ---------- static topology ----------
  const gRegions = el("g", {}, stage), gEdges = el("g", {}, stage), gFlows = el("g", {}, stage);
  const gPackets = el("g", {}, stage), gNodes = el("g", {}, stage), gLabels = el("g", {}, stage);
  const gBadges = el("g", {}, stage);

  for (const r of REGIONS) {
    const g = el("g", { class: "region" + (r.outside ? " outside" : "") }, gRegions);
    el("rect", { x: r.x, y: r.y, width: r.w, height: r.h, rx: 16 }, g);
    const t = el("text", { x: r.x + 14, y: r.y + 20 }, g);
    t.textContent = r.label;
  }
  const edgeEls = {};
  for (const [a, b] of EDGES) {
    edgeEls[a + ">" + b] = el("path", { class: "edge", d: pathD(a, b) }, gEdges);
  }
  const nodeEls = {};
  for (const [id, n] of Object.entries(NODES)) {
    const g = el("g", { class: "node", transform: `translate(${n.x - NW / 2},${n.y - NH / 2})` }, gNodes);
    el("rect", { width: NW, height: NH }, g);
    const ico = el("text", { class: "ico", x: 12, y: 33 }, g); ico.textContent = n.ico;
    const t = el("text", { class: "t", x: 38, y: 24 }, g); t.textContent = n.t;
    const s = el("text", { class: "s", x: 38, y: 40 }, g); s.textContent = n.s;
    if (n.no) {
      el("circle", { class: "no", cx: 0, cy: 0, r: 10 }, g);
      const no = el("text", { class: "no", x: 0, y: 4, "text-anchor": "middle" }, g); no.textContent = n.no;
    }

    const title = el("title", {}, g); title.textContent = n.d || `${n.t}: ${n.s}`;
    nodeEls[id] = g;
  }

  // ---------- sidebar ----------
  const side = $("side");
  let lastChapter = null;
  LESSONS.forEach((L, i) => {
    if (L.chapter !== lastChapter) {
      const h = document.createElement("h4"); h.textContent = L.chapter; side.appendChild(h); lastChapter = L.chapter;
    }
    const a = document.createElement("a");
    a.href = `#${L.id}-1`; a.dataset.i = i;
    a.innerHTML = `<span class="n">${String(i + 1).padStart(2, "0")}</span><span>${L.title}</span>` +
      (L.tag ? `<span class="tag">${L.tag}</span>` : "");
    side.appendChild(a);
  });

  // ---------- state across steps (kpis, log) ----------
  function accumulated(L, upto) {
    const kpi = Object.assign({}, L.kpi || {});
    const log = [];
    let changed = new Set();
    for (let i = 0; i <= upto; i++) {
      const st = L.steps[i];
      changed = new Set();
      for (const [k, v] of Object.entries(st.kpi || {})) {
        const nv = typeof v === "string" && /^[+-]\d+$/.test(v) ? (kpi[k] || 0) + parseInt(v, 10) : v;
        if (nv !== kpi[k]) changed.add(k);
        kpi[k] = nv;
      }
      for (const line of st.log || []) log.push(line);
    }
    return { kpi, log, changed };
  }

  // ---------- render a step ----------
  function render() {
    const L = LESSONS[lessonIdx], st = L.steps[stepIdx];
    document.title = `${L.title} · AIOps Copilot Academy`;
    $("chapter").textContent = `${L.chapter} · Lesson ${lessonIdx + 1} of ${LESSONS.length}`;
    $("title").textContent = L.title;
    $("lead").innerHTML = L.lead;
    $("learn").innerHTML = L.learn.map((x) => `<li>${x}</li>`).join("");
    side.querySelectorAll("a").forEach((a) => a.classList.toggle("active", +a.dataset.i === lessonIdx));

    $("stepNo").textContent = `STEP ${stepIdx + 1} / ${L.steps.length}`;
    $("stepTitle").innerHTML = st.title;
    $("stepText").innerHTML = st.text;
    const dots = $("dots"); dots.innerHTML = "";
    L.steps.forEach((_, i) => {
      const b = document.createElement("button");
      b.className = i === stepIdx ? "cur" : i < stepIdx ? "done" : "";
      b.title = L.steps[i].title.replace(/<[^>]+>/g, "");
      b.onclick = () => go(lessonIdx, i);
      dots.appendChild(b);
    });
    $("prevBtn").disabled = lessonIdx === 0 && stepIdx === 0;
    const last = stepIdx === L.steps.length - 1;
    $("nextBtn").textContent = last ? (lessonIdx < LESSONS.length - 1 ? "Next lesson →" : "Start over ↺") : "Next →";

    // card
    $("cardTitle").textContent = st.card ? st.card.title : "Details";
    $("cardBody").textContent = st.card ? st.card.body : "";
    $("dataCard").style.display = st.card ? "" : "none";

    // kpis + log
    const acc = accumulated(L, stepIdx);
    const kp = $("kpis"); kp.innerHTML = "";
    for (const [k, v] of Object.entries(acc.kpi)) {
      const d = document.createElement("div");
      d.className = "kpi" + (acc.changed.has(k) ? " bump" : "");
      d.innerHTML = `${KPI_LABELS[k] || k}<b>${v}</b>`;
      kp.appendChild(d);
    }
    const log = $("log"); log.innerHTML = "";
    acc.log.slice(-40).forEach((line) => {
      const li = document.createElement("li");
      const m = line.match(/^(\S+)\s+(\S+)(.*)$/);
      li.innerHTML = m ? `${m[1]} <span class="ev">${m[2]}</span>${escapeHtml(m[3])}` : escapeHtml(line);
      log.appendChild(li);
    });
    if (!acc.log.length) log.innerHTML = '<li class="muted">No audit events yet in this lesson.</li>';
    log.scrollTop = log.scrollHeight;

    // topology
    const on = new Set((st.on || []).map(R));
    const flows = (st.flows || []).map(([a, b, ...rest]) => [R(a), R(b), ...rest]);
    flows.forEach(([a, b]) => { on.add(a); on.add(b); });
    const pulse = (st.pulse || []).map(R);
    const glows = {};
    for (const [id, c] of Object.entries(st.glow || {})) glows[R(id)] = c;
    stage.classList.toggle("dim", on.size > 0);
    for (const [id, g] of Object.entries(nodeEls)) {
      g.classList.toggle("on", on.has(id));
      g.classList.toggle("pulse", pulse.includes(id));
      const glow = glows[id] || null;
      g.style.setProperty("--glow", glow ? RAW[glow] : RAW.ui);
    }
    for (const [key, p] of Object.entries(edgeEls)) {
      const [a, b] = key.split(">");
      p.classList.toggle("on", on.has(a) && on.has(b));
    }
    gFlows.innerHTML = ""; gPackets.innerHTML = ""; gLabels.innerHTML = ""; gBadges.innerHTML = "";
    packets = [];
    flows.forEach(([a, b, color = "data", label], fi) => {
      if (!NODES[a] || !NODES[b]) { console.warn("unknown node in flow", a, b); return; }
      if (a === b) return; // both ends merged into one box
      const raw = RAW[color] || color;
      const p = el("path", { d: pathD(a, b), fill: "none", stroke: raw, "stroke-width": 2.2,
        "stroke-opacity": 0.55, "stroke-dasharray": color === "cloud" ? "6 5" : "" }, gFlows);
      const len = p.getTotalLength();
      const n = Math.max(2, Math.min(4, Math.round(len / 160)));
      for (let i = 0; i < n; i++) {
        const c = el("circle", { r: i === 0 ? 5.5 : 4, fill: raw, class: "packet", style: `color:${raw}` }, gPackets);
        packets.push({ c, p, len, off: i / n, delay: fi * 0.18 });
      }
      if (label) {
        const mid = p.getPointAtLength(len / 2);
        const g = el("g", { class: "flow-label", style: `color:${raw}` }, gLabels);
        const t = el("text", { x: mid.x, y: mid.y + 4, "text-anchor": "middle" }, g);
        t.textContent = label;
        const w = label.length * 6.2 + 14;
        const r = el("rect", { x: mid.x - w / 2, y: mid.y - 10, width: w, height: 20 }, g);
        g.insertBefore(r, t);
      }
    });
    for (const [id, [text, color = "mem"]] of Object.entries(st.badges || {})) {
      const n = NODES[R(id)]; if (!n) continue;
      const w = text.length * 6.6 + 14;
      const g = el("g", { class: "badge" }, gBadges);
      el("rect", { x: n.x + NW / 2 - w + 8, y: n.y - NH / 2 - 12, width: w, height: 19, fill: RAW[color] || color }, g);
      const t = el("text", { x: n.x + NW / 2 - w / 2 + 8, y: n.y - NH / 2 + 2, "text-anchor": "middle" }, g);
      t.textContent = text;
    }

    stepDur = Math.max(6500, (st.text.replace(/<[^>]+>/g, "").length) * 52) * speed;
    stepStart = performance.now();
    pausedAt = playing ? 0 : stepStart;
    history.replaceState(null, "", `#${L.id}-${stepIdx + 1}`);
  }

  function escapeHtml(s) {
    return s.replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
  }

  function go(li, si) {
    lessonIdx = Math.max(0, Math.min(LESSONS.length - 1, li));
    stepIdx = Math.max(0, Math.min(LESSONS[lessonIdx].steps.length - 1, si));
    render();
  }
  function next(auto) {
    const L = LESSONS[lessonIdx];
    if (stepIdx < L.steps.length - 1) return go(lessonIdx, stepIdx + 1);
    if (auto) { setPlaying(false); return; }
    go(lessonIdx < LESSONS.length - 1 ? lessonIdx + 1 : 0, 0);
  }
  function prev() {
    if (stepIdx > 0) return go(lessonIdx, stepIdx - 1);
    if (lessonIdx > 0) go(lessonIdx - 1, LESSONS[lessonIdx - 1].steps.length - 1);
  }
  function setPlaying(v) {
    const now = performance.now();
    if (v && !playing && pausedAt) stepStart += now - pausedAt;
    if (!v) pausedAt = now;
    playing = v;
    $("playBtn").textContent = playing ? "❚❚ Pause" : "▶ Play";
  }

  // ---------- animation loop ----------
  function tick(now) {
    const t = playing ? now : (pausedAt || now);
    const period = 1700 * speed;
    for (const k of packets) {
      const f = ((t / period) + k.off + k.delay) % 1;
      const pt = k.p.getPointAtLength(f * k.len);
      k.c.setAttribute("cx", pt.x); k.c.setAttribute("cy", pt.y);
      k.c.setAttribute("opacity", f < 0.08 ? f / 0.08 : f > 0.92 ? (1 - f) / 0.08 : 1);
    }
    const prog = Math.min(1, (t - stepStart) / stepDur);
    $("bar").style.width = (prog * 100).toFixed(1) + "%";
    if (playing && prog >= 1) next(true);
    requestAnimationFrame(tick);
  }

  // ---------- routing ----------
  function fromHash() {
    const h = location.hash.slice(1);
    const m = h.match(/^(.*)-(\d+)$/);
    const id = m ? m[1] : h, step = m ? parseInt(m[2], 10) - 1 : 0;
    const i = LESSONS.findIndex((L) => L.id === id);
    go(i >= 0 ? i : 0, i >= 0 ? step : 0);
  }
  window.addEventListener("hashchange", () => {
    const L = LESSONS[lessonIdx];
    if (location.hash !== `#${L.id}-${stepIdx + 1}`) { fromHash(); setPlaying(true); }
  });

  // ---------- controls ----------
  $("nextBtn").onclick = () => next(false);
  $("prevBtn").onclick = prev;
  $("playBtn").onclick = () => setPlaying(!playing);
  $("replayBtn").onclick = () => { go(lessonIdx, 0); setPlaying(true); };
  $("speedSel").onchange = (e) => { speed = parseFloat(e.target.value); render(); };
  $("menuBtn").onclick = () => side.classList.toggle("open");
  side.addEventListener("click", (e) => { if (e.target.closest("a")) { side.classList.remove("open"); setPlaying(true); } });

  // ---------- search palette ----------
  const pal = $("palette"), input = $("searchInput"), results = $("results");
  let sel = 0, hits = [];
  const index = [];
  LESSONS.forEach((L, li) => {
    index.push({ li, si: 0, title: L.title, sub: L.chapter, text: (L.title + " " + L.lead).toLowerCase() });
    L.steps.forEach((s, si) => index.push({ li, si, title: s.title.replace(/<[^>]+>/g, ""), sub: L.title,
      text: (s.title + " " + s.text).replace(/<[^>]+>/g, "").toLowerCase() }));
  });
  function openPal() { pal.hidden = false; input.value = ""; search(); input.focus(); }
  function closePal() { pal.hidden = true; }
  function search() {
    const q = input.value.trim().toLowerCase();
    hits = (q ? index.filter((x) => q.split(/\s+/).every((w) => x.text.includes(w))) : index.filter((x) => x.si === 0)).slice(0, 30);
    sel = 0; drawHits();
  }
  function drawHits() {
    results.innerHTML = "";
    hits.forEach((h, i) => {
      const li = document.createElement("li");
      li.className = i === sel ? "sel" : "";
      li.innerHTML = `${h.title}<small>${h.sub}${h.si ? " · step " + (h.si + 1) : ""}</small>`;
      li.onclick = () => { closePal(); go(h.li, h.si); setPlaying(true); };
      results.appendChild(li);
    });
  }
  input.addEventListener("input", search);
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") { sel = Math.min(hits.length - 1, sel + 1); drawHits(); e.preventDefault(); }
    if (e.key === "ArrowUp") { sel = Math.max(0, sel - 1); drawHits(); e.preventDefault(); }
    if (e.key === "Enter" && hits[sel]) { closePal(); go(hits[sel].li, hits[sel].si); setPlaying(true); }
    if (e.key === "Escape") closePal();
  });
  pal.addEventListener("click", (e) => { if (e.target === pal) closePal(); });
  $("searchBtn").onclick = openPal;

  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openPal(); return; }
    if (!pal.hidden || e.target.tagName === "INPUT" || e.target.tagName === "SELECT") return;
    if (e.key === "ArrowRight") next(false);
    else if (e.key === "ArrowLeft") prev();
    else if (e.key === " ") { e.preventDefault(); setPlaying(!playing); }
    else if (e.key.toLowerCase() === "r") { go(lessonIdx, 0); setPlaying(true); }
  });

  fromHash();
  requestAnimationFrame(tick);
})();
