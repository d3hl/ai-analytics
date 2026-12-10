"use strict";
(function () {
  const AGENTS = ["claude", "codex", "antigravity"];
  const NAMES = { claude: "Claude", codex: "Codex", antigravity: "Antigravity" };
  const PLAN_NAMES = { claude: "Claude", codex: "Codex", antigravity: "AI Pro" };
  const DAY = 86400000;

  const state = {
    days: 30, from: null, to: null,        // range: preset days, or explicit from/to (YYYY-MM-DD)
    status: null, limits: null, compare: null, runaways: null, projects: null, plan: null,
    sessions: { agent: "", project: "", sort: "started", col: "started", dir: -1, rows: null },
    calibrated: {},                         // agent -> ms of our own last calibration POST
  };
  const charts = {};

  // ---------- DOM helpers (textContent only; server strings are never parsed as HTML) ----------
  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v == null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else el.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) {
      if (kid == null || kid === false) continue;
      el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
    }
    return el;
  }
  const $ = (id) => document.getElementById(id);

  // ---------- formatting ----------
  function unpriced(tip) {
    return h("span", { class: "unpriced", title: tip || "No list price for some or all models" }, "unpriced");
  }
  function usd(v) {
    if (v == null) return null;
    if (v > 0 && v < 0.01) return "<$0.01";
    return "$" + v.toLocaleString("en-US", { minimumFractionDigits: v >= 1000 ? 0 : 2, maximumFractionDigits: v >= 1000 ? 0 : 2 });
  }
  function money(v, partial) {   // node: $ amount, or "unpriced"; never $0 for null
    return h("span", null, v == null ? unpriced() : usd(v), partial && v != null ? partialTag() : null);
  }
  function moneyText(v) { return v == null ? "unpriced" : usd(v); }
  function partialTag() { return h("span", { class: "tag", title: "Some turns have no list price and are not counted" }, "partial"); }
  function compact(n) {
    if (n == null) return "—";
    const a = Math.abs(n);
    if (a >= 1e9) return (n / 1e9).toFixed(1) + "B";
    if (a >= 1e6) return (n / 1e6).toFixed(1) + "M";
    if (a >= 1e3) return (n / 1e3).toFixed(1) + "k";
    return String(n);
  }
  function ago(iso) {
    if (!iso) return "never";
    const s = Math.max(0, (Date.now() - Date.parse(iso)) / 1000);
    if (s < 60) return "just now";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    if (s < 86400) return Math.floor(s / 3600) + "h ago";
    return Math.floor(s / 86400) + "d ago";
  }
  function countdown(iso) {
    const s = (Date.parse(iso) - Date.now()) / 1000;
    if (s <= 0) return "reset due";
    const d = Math.floor(s / 86400), hh = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
    return "resets in " + (d ? d + "d " + hh + "h" : hh ? hh + "h " + m + "m" : m + "m");
  }
  // Project names: last path segment, with parent segments added only where two known paths collide.
  const knownPaths = new Set();
  function notePaths(list) { for (const p of list) if (p) knownPaths.add(p); }
  const segs = (p) => p.replace(/[\\/]+$/, "").split(/[\\/]/).filter(Boolean);
  function plabel(path, fallback) {
    if (!path) return fallback || "unknown";
    const mine = segs(path);
    for (let k = 1; k <= mine.length; k++) {
      const cand = mine.slice(-k).join("/");
      const clash = [...knownPaths].some((o) => o !== path && segs(o).slice(-k).join("/") === cand);
      if (!clash) return cand;
    }
    return mine.join("/");
  }
  function when(iso) { return iso ? iso.slice(0, 16).replace("T", " ") : "—"; }
  function plural(n, w) { return n + " " + w + (n === 1 ? "" : "s"); }
  function iso(d) { return d.toISOString().slice(0, 10); }

  // ---------- range ----------
  function rangeDates() {
    if (state.from || state.to) return { from: state.from, to: state.to };
    const to = new Date(), from = new Date(Date.now() - (state.days - 1) * DAY);
    return { from: iso(from), to: iso(to) };
  }
  function rangeDays() {
    if (!state.from && !state.to) return state.days;
    const f = state.from ? Date.parse(state.from) : Date.now() - 365 * DAY;
    return Math.min(36500, Math.max(1, Math.ceil((Date.now() - f) / DAY) + 1));
  }
  // compare and runaways only accept `days`, so they run "since from" and ignore `to`.
  function sinceLabel() {
    return state.from || state.to ? "since " + (state.from || rangeDates().from) : state.days + "d";
  }
  function rangeLabel() {
    return state.from || state.to ? (state.from || "start") + " to " + (state.to || "today") : state.days + "d";
  }
  function rangeQuery() {
    const r = rangeDates();
    return "from=" + r.from + "&to=" + r.to;
  }
  function syncRangeUI() {
    const r = rangeDates();
    $("range-from").value = r.from || "";
    $("range-to").value = r.to || "";
    document.querySelectorAll(".presets button").forEach((b) =>
      b.setAttribute("aria-pressed", String(!state.from && !state.to && +b.dataset.days === state.days)));
  }

  // ---------- fetch ----------
  async function api(path) {
    const r = await fetch(path);
    let body = null;
    try { body = await r.json(); } catch (e) { /* non-JSON */ }
    if (!r.ok) throw new Error((body && body.error) || (path + " failed: " + r.status));
    return body;
  }
  const loaders = {
    status: async () => { state.status = await api("/api/status"); renderChips(); renderFootnote(); },
    limits: async () => { state.limits = await api("/api/limits"); renderIf("limits"); },
    compare: async () => { state.compare = await api("/api/compare?days=" + rangeDays()); renderIf("compare"); },
    runaways: async () => { state.runaways = await api("/api/runaways?days=" + rangeDays()); notePaths(state.runaways.sessions.map((x) => x.project)); renderIf("runaways"); },
    projects: async () => { state.projects = await api("/api/projects?" + rangeQuery()); notePaths(state.projects.map((p) => p.path)); renderIf("projects"); },
    plan: async () => { state.plan = await api("/api/plan-value"); renderPlan(); },
  };
  const errors = {};
  // One at a time: the server's analytics are CPU-bound, and parallel requests were measured
  // to take far longer in total than the same requests in sequence.
  async function load(names) {
    for (const n of names) {
      try { await loaders[n](); errors[n] = null; }
      catch (e) { errors[n] = e.message; renderIf(n); }
    }
  }
  const ALL = ["limits", "status", "compare", "runaways", "projects", "plan"];

  // ---------- charts ----------
  function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
  function agentColor(a) { return css("--" + a); }
  function killChart(id) { if (charts[id]) { charts[id].destroy(); delete charts[id]; } }
  function makeChart(id, canvas, cfg) {
    killChart(id);
    Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
    Chart.defaults.color = css("--muted");
    Chart.defaults.borderColor = css("--line");
    cfg.options = Object.assign({ responsive: true, maintainAspectRatio: false, animation: false }, cfg.options);
    charts[id] = new Chart(canvas, cfg);
  }

  // ---------- panels ----------
  // A panel renderer fills `box`; `big` is true in a full view.
  const panels = {
    limits: { title: "Limits", sub: () => "", render: renderLimits, shown: () => state.limits },
    compare: { title: "Agents compared", sub: () => " · " + sinceLabel(), render: renderCompare, shown: () => state.compare },
    runaways: { title: "Blew up", sub: () => " · ≥" + ((state.runaways && state.runaways.multiplier) || 3) + "× typical", render: renderRunaways, shown: () => state.runaways },
    projects: { title: "Projects", sub: () => " · " + rangeLabel(), render: renderProjects, shown: () => state.projects },
  };
  const boxes = {};   // panel name -> {el, big}

  function makePanel(name, big) {
    const p = panels[name];
    const body = h("div", { class: "body" });
    const el = h("section", { class: "panel" + (big ? " big" : ""), "aria-labelledby": "h-" + name },
      h("header", null,
        h("h2", { id: "h-" + name },
          big ? p.title : h("a", { href: "#/" + name, "aria-label": p.title + ", open full view" }, p.title),
          h("span", { class: "sub", "data-sub": name }, p.sub())),
        big ? null : h("a", { class: "open", href: "#/" + name }, "full view")),
      body);
    boxes[name] = { el, body, big };
    renderIf(name);
    return el;
  }
  function renderIf(name) {
    const b = boxes[name];
    if (!b || !document.body.contains(b.el)) return;
    const sub = b.el.querySelector("[data-sub]");
    if (sub) sub.textContent = panels[name].sub();
    killChart(name);
    const active = document.activeElement;
    b.body.replaceChildren();
    if (errors[name]) { b.body.append(h("div", { class: "err", role: "alert" }, errors[name])); return; }
    if (!panels[name].shown()) { b.body.append(h("div", { class: "empty" }, "Loading…")); return; }
    panels[name].render(b.body, b.big);
    if (active && active !== document.body && b.body.contains(active)) active.focus();
  }

  // ----- Limits -----
  function agentNote(a) {
    const st = state.status && state.status.agents[a];
    if (!st) return null;
    if (!st.fields.length && st.total > 0 && st.done >= st.total) return "no token data";
    return null;
  }
  function renderLimits(body) {
    const cards = state.limits;
    const wrap = h("div", { class: "limits" });
    for (const a of AGENTS) {
      const mine = cards.filter((c) => c.agent === a);
      if (!mine.length) continue;
      const card = h("div", { class: "lcard" },
        h("h3", null, h("span", { class: "dot c-" + a }), NAMES[a],
          agentNote(a) ? h("span", { class: "tag plain" }, agentNote(a)) : null,
          mine.some((c) => !c.rule_confirmed) ? h("span", { class: "tag", title: "The window rule for this agent has not been confirmed in limits.toml" }, "rule unconfirmed") : null));
      for (const c of mine) card.append(limitRow(c));
      card.append(calibForm(a));
      wrap.append(card);
    }
    body.append(wrap);
  }
  function limitRow(c) {
    const wl = h("div", { class: "wlabel" }, c.window);
    const readings = h("span", null, plural(c.ceiling.n_readings, "reading") + ", " + plural(c.ceiling.n_cutoffs, "cut-off"));
    // Vendor-reported window that has already reset: no active window, so no usage figure.
    if (c.percent_source === "vendor" && !c.resets_at) {
      return h("div", { class: "lrow" }, wl, h("div", null,
        h("div", null, h("strong", null, "no active window"), " ", h("span", { class: "tag plain", title: "The vendor's last window has reset; usage shows again with the next reading" }, "vendor %")),
        h("div", { class: "bar nofill", role: "img", "aria-label": c.window + " window: no active window" }),
        h("div", { class: "lmeta" }, c.ceiling.value != null ? h("span", null, "ceiling ", h("strong", null, usd(c.ceiling.value))) : null, readings)));
    }
    const pct = c.used_percent;
    const hasCeil = c.ceiling.value != null;
    const scale = Math.max(100, pct || 0);
    const usedNode = c.used_value == null ? unpriced("Usage in this window has no list price")
      : h("span", null, usd(c.used_value), c.used_partial ? partialTag() : null);
    const bar = h("div", {
      class: "bar" + (pct == null ? " nofill" : ""), role: "img",
      "aria-label": c.window + " window: " + (pct == null ? "no percentage yet" : Math.round(pct) + " percent used"),
    });
    if (pct != null) bar.append(h("div", { class: "fill c-" + c.agent, style: "width:" + Math.min(100, (pct / scale) * 100) + "%" }));
    if (hasCeil) bar.append(h("div", {
      class: "tick" + (c.ceiling.tentative ? " tentative" : ""), style: "left:" + (10000 / scale) + "%;margin-left:-3px",
      title: "Learned ceiling " + usd(c.ceiling.value) + (c.ceiling.tentative ? " (tentative)" : "") + (c.ceiling.partial ? " (partial)" : ""),
    }));
    const head = h("div", null,
      pct != null
        ? [h("strong", null, Math.round(pct) + "%"), " ",
           h("span", { class: "tag plain", title: c.percent_source === "vendor" ? "Reported by the vendor" : "Estimated from the learned ceiling" },
             c.percent_source === "vendor" ? "vendor %" : "est."),
           c.percent_source !== "vendor" && c.used_partial ? partialTag() : null]
        : [h("strong", null, usedNode), " used", hasCeil ? "" : ", no ceiling yet"]);
    const meta = h("div", { class: "lmeta" },
      pct != null ? h("span", null, h("strong", null, usedNode), " used") : null,
      hasCeil ? h("span", null, "ceiling ", h("strong", null, usd(c.ceiling.value)), c.ceiling.tentative ? " (tentative)" : "", c.ceiling.partial ? h("span", { class: "tag plain", title: "Some samples include usage with no price, so the ceiling is a lower bound" }, "partial") : null) : null,
      readings,
      c.resets_at ? h("span", { "data-reset": c.resets_at }, countdown(c.resets_at)) : null);
    return h("div", { class: "lrow" }, wl, h("div", null, head, bar, meta));
  }
  const calibForms = {};   // one form per agent, reused across re-renders so typing and focus survive live refresh
  function calibForm(agent) {
    if (calibForms[agent]) return calibForms[agent];
    const pid = "cp-" + agent, wid = "cw-" + agent;
    const msg = h("div", { class: "msg", role: "status", "aria-live": "polite" });
    const input = h("input", { type: "number", id: pid, min: "0.1", max: "100", step: "any", required: true, inputmode: "decimal" });
    const win = h("select", { id: wid, "aria-label": "Window" }, h("option", { value: "5h" }, "5h"), h("option", { value: "week" }, "week"));
    const form = h("form", { class: "calib", onsubmit: async (e) => {
      e.preventDefault();
      msg.className = "msg"; msg.textContent = "";
      try {
        const r = await fetch("/api/calibration", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ agent, window: win.value, percent: Number(input.value) }),
        });
        const body = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(body.error || ("Request failed: " + r.status));
        state.calibrated[agent] = Date.now();
        await load(["limits"]);
        // the card was rebuilt; report on the fresh form
        msg.className = "msg good"; msg.textContent = "Saved " + input.value + "% of " + win.value + ".";
        input.value = "";
      } catch (err) {
        msg.className = "msg bad"; msg.textContent = err.message;
      }
    } },
      h("label", { for: pid }, "vendor says"), input, h("span", null, "% of"), win,
      h("button", { type: "submit" }, "Save reading"));
    msg.id = "cm-" + agent;
    form.append(msg);
    calibForms[agent] = form;
    return form;
  }

  // ----- Compare -----
  function renderCompare(body, big) {
    const data = state.compare;
    const stats = h("div", { class: "stats" });
    for (const a of AGENTS) {
      const c = data[a];
      stats.append(h("div", { class: "stat " + a },
        h("div", { class: "l" }, NAMES[a] + " · median per session"),
        h("div", { class: "n" }, c.sessions ? money(c.median_value, c.partial) : "—"),
        h("div", { class: "l" }, plural(c.sessions, "session"))));
    }
    body.append(stats);
    const dates = [...new Set(AGENTS.flatMap((a) => data[a].daily.map((d) => d.date)))].sort();
    if (!dates.length) { body.append(h("div", { class: "empty" }, "No sessions in this range.")); return; }
    const canvas = h("canvas", { role: "img", "aria-label": "Daily API value per agent, " + sinceLabel() + ". Numbers are in the table below." });
    body.append(h("div", { class: "chartbox" }, canvas));
    const idx = Object.fromEntries(AGENTS.map((a) => [a, Object.fromEntries(data[a].daily.map((d) => [d.date, d.value]))]));
    makeChart("compare", canvas, {
      type: "line",
      data: { labels: dates, datasets: AGENTS.filter((a) => data[a].daily.length).map((a) => ({
        label: NAMES[a], borderColor: agentColor(a), backgroundColor: agentColor(a), borderWidth: 2, pointRadius: dates.length > 45 ? 0 : 3,
        pointHoverRadius: 5, tension: 0.2, data: dates.map((d) => (d in idx[a] ? idx[a][d] : null)), spanGaps: false,
        })) },
      options: {
        interaction: { mode: "index", intersect: false },
        plugins: { legend: { display: false }, tooltip: { callbacks: { label: (it) => it.dataset.label + ": " + moneyText(it.parsed.y) } } },
        scales: { y: { beginAtZero: true, title: { display: true, text: "API value per day" }, ticks: { callback: (v) => "$" + v } },
                  x: { ticks: { maxTicksLimit: 8 } } },
      },
    });
    const rows = dates.map((d) => h("tr", null, h("td", null, d),
      AGENTS.map((a) => h("td", { class: "num" }, d in idx[a] ? money(idx[a][d]) : "—"))));
    body.append(h("details", big ? { open: true } : null, h("summary", null, "Daily values"),
      h("div", { class: "tablewrap" }, h("table", null,
        h("thead", null, h("tr", null, h("th", null, "Day"), AGENTS.map((a) => h("th", { class: "num" }, NAMES[a])))),
        h("tbody", null, rows.reverse())))));
  }

  // ----- Runaways -----
  function renderRunaways(body, big) {
    const r = state.runaways;
    if (!r.sessions.length) { body.append(h("div", { class: "empty" }, "Nothing at " + r.multiplier + "× the typical session or above.")); return; }
    const shown = big ? r.sessions : r.sessions.slice(0, 7);
    const ul = h("ul", { class: "runs" });
    for (const s of shown) {
      ul.append(h("li", null, h("a", { href: sessionHref(s.agent, s.session_id) },
        h("span", { class: "proj", title: s.project || "unknown project" },
          h("span", { class: "dot c-" + s.agent, title: NAMES[s.agent] }), NAMES[s.agent], h("span", { class: "sep" }, " · "), plabel(s.project, s.label)),
        h("span", { class: "num", title: "tokens" }, compact(s.tokens) + " tok"),
        h("span", { class: "num" }, money(s.value, s.partial)),
        h("span", { class: "num ratio", title: "Times the typical session for this agent" }, Math.round(s.ratio) + "×"))));
    }
    body.append(ul);
    if (!big && r.sessions.length > shown.length)
      body.append(h("p", { class: "note" }, h("a", { href: "#/runaways" }, "+" + (r.sessions.length - shown.length) + " more")));
  }

  // ----- Projects -----
  function renderProjects(body, big) {
    const all = state.projects;
    if (!all.length) { body.append(h("div", { class: "empty" }, "No sessions in this range.")); return; }
    const rows = all.slice(0, big ? 40 : 8);
    const legend = h("div", { class: "legend" }, AGENTS.filter((a) => rows.some((r) => a in r.values))
      .map((a) => h("span", null, h("span", { class: "dot c-" + a }), NAMES[a])));
    body.append(legend);
    const canvas = h("canvas", { role: "img", "aria-label": "API value per project, stacked by agent. Numbers are in the table below." });
    const hgt = Math.max(rows.length * 28 + 50, big ? 300 : 240);
    body.append(h("div", { class: "chartbox tall", style: "height:" + hgt + "px" }, canvas));
    const labels = rows.map((r) => plabel(r.path, r.label) + (r.partial ? " *" : ""));
    makeChart("projects", canvas, {
      type: "bar",
      data: { labels, datasets: AGENTS.filter((a) => rows.some((r) => a in r.values)).map((a) => ({
        label: NAMES[a], backgroundColor: agentColor(a), borderColor: css("--panel"), borderWidth: 2, borderRadius: 3,
        data: rows.map((r) => (a in r.values ? r.values[a] : null)) })) },
      options: {
        indexAxis: "y",
        plugins: { legend: { display: false }, tooltip: { callbacks: {
          title: (items) => { const r = rows[items[0].dataIndex]; return r.path || r.label; },
          label: (it) => it.dataset.label + ": " + moneyText(it.parsed.x),
          footer: (items) => (rows[items[0].dataIndex].partial ? "partial: some sessions are unpriced" : "") } } },
        scales: { x: { stacked: true, ticks: { callback: (v) => "$" + v }, title: { display: true, text: "API value" } },
                  y: { stacked: true, ticks: { autoSkip: false } } },
      },
    });
    body.append(h("p", { class: "note" }, "* partial: some sessions are unpriced and not counted."));
    const tr = rows.map((r) => h("tr", null,
      h("td", { title: r.path || "unknown project" }, plabel(r.path, r.label), r.partial ? partialTag() : null),
      AGENTS.map((a) => h("td", { class: "num" }, a in r.values ? money(r.values[a]) : "—"))));
    body.append(h("details", big ? { open: true } : null, h("summary", null, "Values by project"),
      h("div", { class: "tablewrap" }, h("table", null,
        h("thead", null, h("tr", null, h("th", null, "Project"), AGENTS.map((a) => h("th", { class: "num" }, NAMES[a])))),
        h("tbody", null, tr)))));
  }

  // ---------- plan strip, chips, footnote ----------
  function renderPlan() {
    const el = $("plan");
    if (!el || !state.plan) return;
    el.replaceChildren(h("b", null, "Plan value this month"));
    for (const a of AGENTS) {
      const p = state.plan[a];
      if (!p) continue;
      el.append(h("span", null, h("strong", null, PLAN_NAMES[a]), " ", (usd(p.price) || "no") + " plan, ",
        p.value == null ? (p.turns === 0 ? h("span", null, "no usage") : unpriced()) : usd(p.value), " of API value", p.partial && p.value != null ? partialTag() : null));
    }
  }
  function renderChips() {
    const box = $("chips");
    box.replaceChildren();
    if (!state.status) return;
    for (const a of AGENTS) {
      const st = state.status.agents[a];
      const chip = h("div", { class: "chip" });
      chip.append(h("div", null, h("span", { class: "dot c-" + a }), h("strong", null, NAMES[a]), " ",
        st ? h("span", { class: "state " + st.state }, st.state) : h("span", { class: "state" }, "not configured")));
      if (st) {
        chip.append(h("div", { class: "meta" }, "last seen " + ago(st.last_seen)));
        if (st.state === "importing" || (st.total && st.done < st.total)) {
          chip.append(h("div", { class: "meta" }, "importing " + st.done + "/" + st.total + " files"),
            h("progress", { max: st.total || 1, value: st.done, "aria-label": NAMES[a] + " import progress" }));
        }
        if (st.state === "error" || st.last_error) {
          chip.append(h("div", st.state === "error" ? { class: "errtext", role: "alert" } : { class: "meta", title: "warning" }, st.last_error || "error",
            st.state === "error" && st.error_count > 1 ? " (" + st.error_count + " errors)" : ""));
        }
        const f = new Set(st.fields), notes = [];
        if (!f.size) notes.push(st.total > 0 && st.done >= st.total ? "no token data" : "no data yet");
        else {
          if (!f.has("input") || !f.has("output")) notes.push("totals only");
          if (!f.has("cache_read")) notes.push("no cache split");
        }
        if (notes.length) chip.append(h("div", { class: "meta" }, notes.join(", ")));
        else chip.append(h("div", { class: "meta", title: st.fields.join(", ") }, "tokens: " + st.fields.length + " fields"));
      }
      box.append(chip);
    }
  }
  function renderFootnote() {
    const el = $("footnote");
    if (!state.status) return;
    const checked = Object.entries(state.status.prices_checked || {}).map(([v, d]) => v + " " + d).join(", ");
    el.replaceChildren("API value at list prices checked " + (checked || "on an unknown date") +
      "; long-context surcharges not included.");
    const u = state.status.unpriced_models || [];
    if (u.length) el.append(" Unpriced models (shown as “unpriced”): ", u.join(", "), ".");
  }

  // ---------- views ----------
  function sessionHref(agent, id) { return "#/session/" + encodeURIComponent(agent) + "/" + encodeURIComponent(id); }

  function viewOverview(main) {
    // Layout C quadrants: Limits over Blew up on the left, Compare over Projects on the right.
    const grid = h("div", { class: "grid" },
      h("div", { class: "col" }, makePanel("limits", false), makePanel("runaways", false)),
      h("div", { class: "col" }, makePanel("compare", false), makePanel("projects", false)));
    main.append(grid, h("section", { class: "plan", id: "plan", "aria-label": "Plan value this month" }));
    renderPlan();
  }
  function viewPanel(main, name) {
    main.append(h("p", { class: "crumbs" }, h("a", { class: "back", href: "#/" }, "Back to overview")), makePanel(name, true));
  }

  async function viewSessions(main) {
    const s = state.sessions;
    const tbody = h("tbody");
    const info = h("p", { class: "note", role: "status" });
    const agentSel = h("select", { id: "f-agent", onchange: () => { s.agent = agentSel.value; s.project = ""; fetchRows(); } },
      h("option", { value: "" }, "All agents"), AGENTS.map((a) => h("option", { value: a }, NAMES[a])));
    const projSel = h("select", { id: "f-proj", onchange: () => { s.project = projSel.value; fetchRows(); } }, h("option", { value: "" }, "All projects"));
    agentSel.value = s.agent;
    const cols = [["agent", "Agent"], ["label", "Project"], ["started", "Started"], ["turns", "Turns", 1], ["tokens", "Tokens", 1],
                  ["value", "API value", 1], ["subagent_value", "Subagent value", 1]];
    const thead = h("thead", null, h("tr", null, cols.map(([k, l, num]) => {
      const sorted = s.col === k;
      return h("th", { class: num ? "num" : "", "aria-sort": sorted ? (s.dir > 0 ? "ascending" : "descending") : "none" },
        h("button", { type: "button", onclick: () => { s.dir = sorted ? -s.dir : (num || k === "started" ? -1 : 1); s.col = k; paint(); } },
          l, sorted ? (s.dir > 0 ? " ▲" : " ▼") : ""));
    })));
    function paint() {
      const rows = (s.rows || []).slice();
      const key = s.col;
      rows.sort((a, b) => {
        const x = a[key], y = b[key];
        if (x == null && y == null) return 0;
        if (x == null) return 1;          // unpriced always last
        if (y == null) return -1;
        return (x < y ? -1 : x > y ? 1 : 0) * s.dir;
      });
      tbody.replaceChildren(...rows.map((r) => h("tr", { class: "click", tabindex: "0",
        onclick: () => { location.hash = sessionHref(r.agent, r.session_id); },
        onkeydown: (e) => { if (e.key === "Enter") location.hash = sessionHref(r.agent, r.session_id); } },
        h("td", null, h("span", { class: "dot c-" + r.agent }), NAMES[r.agent]),
        h("td", { title: r.project || "unknown project" }, plabel(r.project, r.label)),
        h("td", null, when(r.started)), h("td", { class: "num" }, r.turns), h("td", { class: "num" }, compact(r.tokens)),
        h("td", { class: "num" }, money(r.value, r.partial)),
        h("td", { class: "num" }, money(r.subagent_value)))));
      thead.querySelectorAll("th").forEach((th, i) => {
        const sorted = cols[i][0] === s.col;
        th.setAttribute("aria-sort", sorted ? (s.dir > 0 ? "ascending" : "descending") : "none");
        th.firstChild.textContent = cols[i][1] + (sorted ? (s.dir > 0 ? " ▲" : " ▼") : "");
      });
      info.textContent = rows.length ? plural(rows.length, "session") + " in " + rangeLabel() + (rows.length >= 500 ? " (first 500 shown)" : "") : "No sessions match.";
    }
    async function fetchRows() {
      try {
        const q = new URLSearchParams({ sort: "started", limit: "500" });
        const r = rangeDates();
        if (r.from) q.set("from", r.from);
        if (r.to) q.set("to", r.to);
        if (s.agent) q.set("agent", s.agent);
        if (s.project) q.set("project", s.project);
        s.rows = await api("/api/sessions?" + q);
        notePaths(s.rows.map((x) => x.project));
        paint();
      } catch (e) { info.textContent = e.message; }
    }
    state.refetchSessions = fetchRows;
    main.append(h("p", { class: "crumbs" }, h("a", { class: "back", href: "#/" }, "Back to overview")),
      h("section", { class: "panel big" },
        h("header", null, h("h2", null, "Sessions", h("span", { class: "sub" }, " · " + rangeLabel()))),
        h("div", { class: "filters" },
          h("label", null, "Agent", agentSel), h("label", null, "Project", projSel)),
        h("div", { class: "tablewrap" }, h("table", { id: "sess-table" }, thead, tbody)), info));
    // project filter options come from the projects endpoint (full path as value)
    try {
      const ps = state.projects || await api("/api/projects?" + rangeQuery());
      notePaths(ps.map((p) => p.path));
      for (const p of ps) if (p.path) projSel.append(h("option", { value: p.path, title: p.path }, plabel(p.path, p.label)));
      projSel.value = s.project;
    } catch (e) { /* filter stays "All projects" */ }
    await fetchRows();
  }

  async function viewSession(main, agent, sid) {
    const box = h("section", { class: "panel big" }, h("div", { class: "empty" }, "Loading…"));
    main.append(h("p", { class: "crumbs" }, h("a", { class: "back", href: "#/sessions" }, "Back to sessions")), box);
    state.refetchSession = () => fillSession(box, agent, sid);
    await fillSession(box, agent, sid);
  }
  async function fillSession(box, agent, sid) {
    let turns;
    try { turns = await api("/api/sessions/" + encodeURIComponent(agent) + "/" + encodeURIComponent(sid) + "/turns"); }
    catch (e) { box.replaceChildren(h("div", { class: "err", role: "alert" }, e.message)); return; }
    killChart("session");
    const total = turns.reduce((n, t) => n + (t.tokens || 0), 0);
    const priced = turns.filter((t) => t.value != null);
    const value = priced.length ? priced.reduce((n, t) => n + t.value, 0) : null;
    const partial = priced.length > 0 && priced.length < turns.length;
    const subs = turns.filter((t) => t.is_subagent).length;
    const canvas = h("canvas", { role: "img", "aria-label": "Tokens per turn for this session. Largest turns are listed in the table below." });
    const top = turns.map((t, i) => Object.assign({ i: i + 1 }, t)).sort((a, b) => (b.tokens || 0) - (a.tokens || 0)).slice(0, 10);
    box.replaceChildren(
      h("header", null, h("h2", null, NAMES[agent] || agent, h("span", { class: "sub" }, " · session " + sid))),
      h("div", { class: "stats" },
        h("div", { class: "stat " + agent }, h("div", { class: "l" }, "API value"), h("div", { class: "n" }, money(value, partial))),
        h("div", { class: "stat " + agent }, h("div", { class: "l" }, "Tokens"), h("div", { class: "n" }, compact(total))),
        h("div", { class: "stat " + agent }, h("div", { class: "l" }, "Turns"), h("div", { class: "n" }, turns.length),
          h("div", { class: "l" }, subs + " by subagents"))),
      h("div", { class: "legend" },
        h("span", null, h("span", { class: "dot c-" + agent }), "Main turns"),
        h("span", null, h("span", { class: "dot c-" + agent, style: "opacity:.35" }), "Subagent turns (tinted)")),
      h("div", { class: "chartbox" }, canvas),
      h("details", { open: true }, h("summary", null, "Largest turns"),
        h("div", { class: "tablewrap" }, h("table", null,
          h("thead", null, h("tr", null, h("th", null, "Turn"), h("th", null, "Time"), h("th", { class: "num" }, "Tokens"), h("th", { class: "num" }, "API value"), h("th", null, "Kind"))),
          h("tbody", null, top.map((t) => h("tr", null, h("td", null, "#" + t.i), h("td", null, when(t.ts)), h("td", { class: "num" }, compact(t.tokens)),
            h("td", { class: "num" }, money(t.value)), h("td", null, t.is_subagent ? "subagent" : "main"))))))));
    const col = agentColor(agent);
    makeChart("session", canvas, {
      type: "bar",
      data: { labels: turns.map((_, i) => i + 1), datasets: [{
        label: "Tokens", data: turns.map((t) => t.tokens),
        backgroundColor: turns.map((t) => (t.is_subagent ? col + "59" : col)), borderWidth: 0, borderRadius: 2, maxBarThickness: 36 }] },
      options: {
        plugins: { legend: { display: false }, tooltip: { callbacks: {
          title: (it) => "Turn " + it[0].label + " · " + when(turns[it[0].dataIndex].ts),
          label: (it) => compact(it.parsed.y) + " tokens" + (turns[it.dataIndex].is_subagent ? " (subagent)" : ""),
          afterLabel: (it) => "API value: " + moneyText(turns[it.dataIndex].value) } } },
        scales: { y: { beginAtZero: true, title: { display: true, text: "Tokens" }, ticks: { callback: (v) => compact(v) } },
                  x: { title: { display: true, text: "Turn" }, ticks: { maxTicksLimit: 12 } } },
      },
    });
  }

  // ---------- router ----------
  const validPanels = new Set(Object.keys(panels));
  async function route() {
    const main = $("main");
    for (const k of Object.keys(charts)) killChart(k);
    for (const k of Object.keys(boxes)) delete boxes[k];
    state.refetchSessions = state.refetchSession = null;
    main.replaceChildren();
    const parts = location.hash.replace(/^#\/?/, "").split("/").map(decodeURIComponent);
    let section = "overview";
    if (parts[0] === "session" && parts.length >= 3) { section = "sessions"; await viewSession(main, parts[1], parts.slice(2).join("/")); }
    else if (parts[0] === "sessions") { section = "sessions"; await viewSessions(main); }
    else if (validPanels.has(parts[0])) { section = "panel"; viewPanel(main, parts[0]); }
    else viewOverview(main);
    document.querySelectorAll("[data-nav]").forEach((a) =>
      a.dataset.nav === section ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current"));
  }

  // ---------- range controls ----------
  async function rangeChanged() {
    syncRangeUI();
    await load(["compare", "runaways", "projects"]);
    if (state.refetchSessions) state.refetchSessions();
  }
  document.querySelectorAll(".presets button").forEach((b) => b.addEventListener("click", () => {
    state.days = +b.dataset.days; state.from = state.to = null; rangeChanged();
  }));
  for (const id of ["range-from", "range-to"]) {
    $(id).addEventListener("change", () => {
      const f = $("range-from").value, t = $("range-to").value;
      if (f && t && t < f) { $(id).setCustomValidity("The end date must not be before the start date."); $(id).reportValidity(); return; }
      $("range-from").setCustomValidity(""); $("range-to").setCustomValidity("");
      state.from = f || null; state.to = t || null;
      if (!f && !t) state.days = 30;
      rangeChanged();
    });
  }

  // ---------- live updates ----------
  let pending = new Set(), timer = null;
  function onChange(agents) {
    agents.forEach((a) => pending.add(a));
    clearTimeout(timer);
    timer = setTimeout(flush, 500);
  }
  async function flush() {
    const agents = [...pending]; pending = new Set();
    // An event that is only the echo of our own calibration touches limits and nothing else.
    const echo = agents.length && agents.every((a) => state.calibrated[a] && Date.now() - state.calibrated[a] < 5000);
    if (echo) { await load(["status"]); return; }
    // Every panel spans all agents, so any agent's new turns affect all of them.
    await load(ALL);
    if (state.refetchSessions) state.refetchSessions();
    if (state.refetchSession && agents.length) state.refetchSession();
  }
  function connect() {
    const live = $("live");
    const es = new EventSource("/events");
    es.addEventListener("open", () => { live.textContent = "live"; live.className = "live on"; });
    es.addEventListener("error", () => { live.textContent = "reconnecting"; live.className = "live off"; });
    es.addEventListener("change", (e) => {
      let agents = [];
      try { agents = JSON.parse(e.data).agents || []; } catch (err) { /* ignore malformed */ }
      onChange(agents);
    });
  }

  // ---------- boot ----------
  function tickCountdowns() {
    document.querySelectorAll("[data-reset]").forEach((el) => { el.textContent = countdown(el.dataset.reset); });
    renderChips();
  }
  window.addEventListener("hashchange", route);
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    for (const n of Object.keys(boxes)) renderIf(n);
  });
  syncRangeUI();
  route();
  load(ALL);
  connect();
  setInterval(tickCountdowns, 30000);
})();
