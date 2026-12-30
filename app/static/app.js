(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const fits = { STRONG_FIT: "Strong fit", MODERATE_FIT: "Moderate fit", WEAK_FIT: "Weak fit", INSUFFICIENT_DATA: "Insufficient data" };
  const explanations = { STRONG_FIT: "Why this company fits", MODERATE_FIT: "Why this company may fit", WEAK_FIT: "Why this company is not a fit", INSUFFICIENT_DATA: "Why the evidence is inconclusive" };
  const tracks = { DEMAND_BUYER: "AI buyer", DATA_PARTNER: "Data partner", BOTH: "Both", NONE: "—" };
  const sources = { playwright_site: "Company website", github_public: "GitHub", hn_news: "Hacker News", huggingface_public: "Hugging Face", ats_hiring: "Job board", encyclopedia: "Company profile" };
  const paths = {
    download: "M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4",
    building: "M4 21V4a1 1 0 011-1h10v18M15 9h5v12M2 21h20M8 7h3M8 11h3M8 15h3M10 21v-2",
    activity: "M2 12h5l3-9 4 18 3-9h5",
    book: "M12 6C9 4 5 3 2 4v15c3-1 7 0 10 2 3-2 7-3 10-2V4c-3-1-7 0-10 2v15",
    sheet: "M5 3h9l5 5v13H5zM14 3v5h5M8 11h8v7H8zM8 14.5h8M12 11v7",
    external: "M6 18 18 6M7 6h11v11", play: "M6 4l13 8-13 8z", plus: "M12 4v16M4 12h16",
    gauge: "M3 18a10 10 0 1118 0M12 14l5-6M11 15a1 1 0 102 0 1 1 0 10-2 0",
    search: "M17 10.5a6.5 6.5 0 11-13 0 6.5 6.5 0 1113 0M15.5 15.5 21 21",
    down: "M6 9l6 6 6-6", right: "M9 6l6 6-6 6", x: "M6 6l12 12M18 6 6 18",
    filter: "M3 5h18M6 12h12M10 19h4",
    layers: "M2 7l10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5",
    refresh: "M20 5v5h-5M4 19v-5h5M20 10a8.3 8.3 0 00-15-3M4 14a8.3 8.3 0 0015 3",
    clock: "M21 12a9 9 0 11-18 0 9 9 0 1118 0M12 7v5l3 2",
    sort: "M8 20V4L4 8M8 4l4 4M16 4v16l4-4M16 20l-4-4",
    asc: "M12 20V4l-6 6M12 4l6 6", desc: "M12 4v16l6-6M12 20l-6-6",
    link: "M10 13a4 4 0 006 0l4-4a4.2 4.2 0 00-6-6l-2 2M14 11a4 4 0 00-6 0l-4 4a4.2 4.2 0 006 6l2-2",
    copy: "M8 8h12v13H8zM4 16H3V3h12v1",
  };
  function icon(name) {
    const ns = "http://www.w3.org/2000/svg", svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("aria-hidden", "true");
    const p = document.createElementNS(ns, "path");
    p.setAttribute("d", paths[name]); svg.append(p); return svg;
  }
  document.querySelectorAll("[data-icon]").forEach(n => n.prepend(icon(n.dataset.icon)));
  function node(tag, cls, ...contents) {
    const n = document.createElement(tag); if (cls) n.className = cls;
    for (const child of contents) if (child !== undefined && child !== null) n.append(child);
    return n;
  }
  const button = (cls, click, ...contents) => {
    const b = node("button", cls, ...contents); b.type = "button"; b.onclick = click; return b;
  };
  function url(raw) {
    try { const u = new URL(raw); if (["https:", "http:"].includes(u.protocol) && !u.username && !u.password) return u; } catch { }
    return null;
  }
  function link(raw, label) {
    const u = url(raw); if (!u) return node("span", "muted", label);
    const a = node("a", "out", label, icon("external")); a.href = u.href; a.target = "_blank"; a.rel = "noopener noreferrer"; return a;
  }
  const label = value => String(value || "—").replaceAll("_", " ");
  function date(iso) {
    if (!iso) return null;
    const d = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(iso) ? iso : iso + "Z");
    return isNaN(d) ? null : d;
  }
  const when = iso => date(iso)?.toLocaleString("en-US", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) || "—";
  function relative(iso) {
    const d = date(iso); if (!d) return "—";
    const minutes = Math.floor((Date.now() - d.getTime()) / 60000);
    return minutes < 1 ? "Just now" : minutes < 60 ? minutes + " min ago" : minutes < 1440 ? Math.floor(minutes / 60) + " hr ago" : d.toLocaleDateString("en-US", { month: "short", day: "numeric", year: d.getFullYear() === new Date().getFullYear() ? undefined : "numeric" });
  }
  async function api(path, options = {}) {
    const headers = options.body instanceof FormData ? {} : { "Content-Type": "application/json" };
    const r = await fetch("/api/" + path, { ...options, headers: { ...headers, ...options.headers } });
    const data = await r.json().catch(() => null);
    if (!r.ok || !data) {
      const info = data?.detail;
      throw Error(r.status >= 500 ? "Service unavailable. Try again shortly." : Array.isArray(info) ? info.map(d => d.msg.replace(/^Value error, /, "")).join(" ") : info || "Request failed. Please retry.");
    }
    return data;
  }
  const state = { tab: "companies", companies: [], runs: [], sort: "date", order: -1, active: null, poll: null, connected: false, ready: false, locked: false, busy: false, sheet: null, checked: 0 };
  function notify(text, warning = false) {
    const b = $("banner"); b.hidden = false; b.className = warning ? "warning" : "";
    const close = button("icon", () => b.hidden = true, icon("x")); close.ariaLabel = "Dismiss";
    b.replaceChildren(node("span", "", text), close);
  }
  function submissionStatus(text, cls = "") {
    const el = $("submission-status");
    el.className = cls; el.hidden = !text; el.textContent = text;
  }
  function controls() {
    const busy = state.busy || !!state.poll;
    $("submit-company").disabled = busy || !state.connected || !state.ready;
    $("company-name").readOnly = $("company-website").readOnly = !!state.submitting;
    $("submit-company").querySelector("span").textContent = state.submitting ? "Analyzing…" : busy ? "Run in progress" : "Run analysis";
    const destination = state.demo ? "the demo CSV" : "Google Sheets";
    $("submission-hint").textContent = !state.ready || !state.connected ? "Analysis requires a connected worksheet and model. Check the connection above." :
      "Company details and results are public and saved to " + destination + ". Existing websites reuse their latest assessment.";
    $("run-pipeline-btn").disabled = busy || state.locked || !state.connected || !state.ready;
    $("open-analyze").disabled = $("drawer-rerun-btn").disabled = busy || state.locked || !state.ready;
    $("run-pipeline-btn").querySelector("span").textContent = state.poll ? "Running…" : "Run pipeline";
    for (const id of ["open-analyze", "run-pipeline-btn", "drawer-rerun-btn"]) {
      $(id).title = state.locked ? "Requires an authenticated API request" : !state.ready ? "Model connection needed" : busy ? "An analysis is in progress" : "";
    }
  }
  function syncInfo() {
    const last = state.runs[0];
    const desc = [last ? "Last run " + relative(last.started_at).toLowerCase() : null, state.interval ? "Every " + state.interval + " min" : null].filter(Boolean);
    $("sync-info").replaceChildren(icon("clock"), desc.join("   ·   ") || "On demand");
  }
  async function health() {
    const badge = $("health-badge");
    try {
      const h = await api("health");
      state.interval = h.scheduler?.running ? h.scheduler.interval_minutes : null;
      state.ready = !!(h.database?.ok && h.llm?.ready); state.locked = h.require_trigger_key;
      state.demo = h.demo_csv;
      $("company-form").hidden = !h.dashboard_submissions_enabled || !(h.sheets?.configured || h.demo_csv);
      $("editor-actions").hidden = $("drawer-rerun-btn").hidden = !!state.locked;
      const a = $("sheet-link"), u = url(h.sheets?.sheet_url);
      a.hidden = !(h.demo_csv || u);
      a.href = h.demo_csv ? "/api/demo/worksheet" : u?.href || "#";
      a.querySelector("span").textContent = h.demo_csv ? "Demo rows" : "Google Sheet";
      if (h.active_run_id && !state.poll && !state.busy) poll(h.active_run_id);
      syncInfo();
      if (h.sheets?.configured && !h.demo_csv && Date.now() - state.checked > 120000) {
        state.checked = Date.now();
        state.sheet = await api("sheets/status").catch(() => ({ connected: false }));
      }
      state.connected = h.demo_csv || !!(h.sheets?.configured && state.sheet?.connected);
      badge.className = state.ready && state.connected ? "online" : "warn";
      badge.textContent = !h.database?.ok ? "Database offline" : !state.ready ? "LLM setup needed" : h.demo_csv ? "Local CSV demo" : !h.sheets?.configured ? "Sheet setup needed" : state.connected ? "Sheet connected" : "Sheet access failed";
      badge.title = state.connected ? "" : state.sheet?.detail || "Check Google Sheets settings.";
    } catch {
      badge.textContent = "Connection lost"; badge.className = "warn"; state.connected = state.ready = false;
    }
    controls();
  }
  const badge = key => node("span", "badge " + key, fits[key] || label(key));
  function confidence(v) {
    if (!v) return "—";
    const fill = node("span"); fill.style.width = Math.min(100, Math.max(0, v.confidence)) + "%";
    return node("div", "confidence", node("span", "meter", fill), v.confidence + "%");
  }
  function identity(c) {
    const code = (c.domain || c.name).split("").reduce((seed, ch) => (seed * 31 + ch.charCodeAt(0)) % 997, 0);
    const initials = c.name.trim().split(/\s+/).slice(0, 2).map(s => s[0]).join("").toUpperCase();
    const mark = node("span", "mark hue" + (code % 7), initials); mark.setAttribute("aria-hidden", "true");
    return node("div", "identity", mark, node("div", "names", node("strong", "", c.name), node("small", "", c.domain || "No website")));
  }
  function empty(tbody, cols, text) {
    const cell = node("td", "empty", text); cell.colSpan = cols; tbody.replaceChildren(node("tr", "", cell));
  }
  function overview(list) {
    const verdicts = list.map(c => c.latest_verdict).filter(Boolean);
    $("kpi-total").textContent = list.length;
    $("kpi-conf").textContent = verdicts.length ? Math.round(verdicts.reduce((sum, v) => sum + v.confidence, 0) / verdicts.length) + "%" : "—";
    $("assessed").textContent = verdicts.length === list.length ? "" : verdicts.length + " assessed";
    $("legend").replaceChildren(); $("bar").replaceChildren();
    for (const [key, title] of Object.entries(fits)) {
      const count = verdicts.filter(v => v.fit_call === key).length;
      if (count) { const piece = node("span", key); piece.style.flex = count; $("bar").append(piece); }
      const b = button(key, () => { $("fit-filter").value = $("fit-filter").value === key ? "" : key; renderCompanies(); }, node("i"), title, node("b", "", count));
      b.setAttribute("aria-pressed", $("fit-filter").value === key);
      $("legend").append(b);
    }
  }
  function renderCompanies() {
    const isTest = c => /\.(invalid|test|example)$/i.test(c.domain || "");
    $("test-toggle").hidden = !state.companies.some(isTest);
    const list = state.companies.filter(c => $("include-tests").checked || !isTest(c));
    overview(list);
    const q = $("search-input").value.trim().toLowerCase(), fit = $("fit-filter").value, track = $("track-filter").value;
    const shown = list.filter(c => (!fit || c.latest_verdict?.fit_call === fit) && (!track || c.latest_verdict?.fit_track === track) &&
      (!q || [c.name, c.domain].join(" ").toLowerCase().includes(q)));
    const params = new URLSearchParams();
    if (q) params.set("q", q);
    if (fit) params.set("fit_call", fit);
    if (track) params.set("fit_track", track);
    if ($("include-tests").checked) params.set("include_tests", "true");
    $("export-results").href = "/api/export.xlsx" + (params.size ? "?" + params : "");
    $("export-results").hidden = !shown.length;
    const value = c => ({ date: date(c.last_enriched_at || c.updated_at)?.getTime() || 0, name: c.name, confidence: c.latest_verdict?.confidence ?? -1, fit: Object.keys(fits).indexOf(c.latest_verdict?.fit_call) })[state.sort];
    shown.sort((a, b) => state.order * (state.sort === "name" ? value(a).localeCompare(value(b)) : value(a) - value(b)));
    document.querySelectorAll("[data-sort]").forEach(b => {
      const active = state.sort === b.dataset.sort;
      b.parentNode.setAttribute("aria-sort", active ? (state.order > 0 ? "ascending" : "descending") : "none");
      b.querySelector("svg")?.remove(); b.append(icon(active ? (state.order === 1 ? "asc" : "desc") : "sort"));
    });
    const tbody = $("companies-tbody");
    $("count").textContent = shown.length + " of " + list.length + (list.length === 1 ? " company" : " companies");
    tbody.replaceChildren();
    if (!shown.length) return empty(tbody, 7, list.length ? "No companies match these filters." : "Waiting for the first company assessment.");
    for (const c of shown) {
      const v = c.latest_verdict, checked = c.last_enriched_at || c.updated_at;
      const inspect = button("icon inspect", () => openCompany(c.id), icon("right"));
      inspect.ariaLabel = "Inspect " + c.name; inspect.title = "Inspect " + c.name;
      const time = node("td", "time", relative(checked)); time.title = when(checked);
      const row = node("tr", "company-row",
        node("td", "company", identity(c)), node("td", "fit", badge(v?.fit_call || c.status)),
        node("td", "track", tracks[v?.fit_track] || "—"), node("td", "score", confidence(v)),
        node("td", "evidence", v ? node("span", "inline", icon("link"), v.evidence?.length || 0) : "—"), time, node("td", "go", inspect));
      row.onclick = e => { if (!e.target.closest("button") && !window.getSelection()?.toString()) openCompany(c.id); };
      tbody.append(row);
    }
  }
  async function companies() {
    try { state.companies = await api("companies"); renderCompanies(); return state.companies; }
    catch { empty($("companies-tbody"), 7, "Could not load companies. Refresh to try again."); }
  }
  function renderRuns() {
    const list = state.runs.filter((r, i) => !i || $("include-idle").checked || r.status !== "completed" || r.companies_processed || r.sheet_rows_updated);
    const body = $("runs-tbody"); body.replaceChildren();
    if (!list.length) return empty(body, 7, "No runs yet.");
    for (const r of list) {
      const origin = { manual_api: "API", on_demand_api: "On demand", github_actions: "GitHub Actions", scheduler: "Scheduled", dashboard: "Dashboard", company_form: "Company form", excel_upload: "File upload" }[r.trigger_type] || label(r.trigger_type);
      const status = node("td", "", badge(r.status));
      if (r.error_summary) status.append(node("details", "", node("summary", "", "Details"), node("p", "", r.error_summary)));
      body.append(node("tr", "", node("td", "", when(r.started_at)), node("td", "", origin), status,
        ...[r.companies_processed, r.companies_failed, r.sheet_rows_updated].map(n => node("td", "", n)), node("td", "mono", r.id.slice(0, 8))));
    }
  }
  async function runs() {
    try { state.runs = await api("runs?limit=50"); renderRuns(); syncInfo(); }
    catch { empty($("runs-tbody"), 7, "Could not load activity."); }
  }
  async function rubric() {
    const out = $("rubric-content");
    try {
      const r = await api("rubric"); out.replaceChildren(node("h2", "", r.title), node("p", "muted", r.context));
      for (const v of r.verdicts) out.append(node("div", "rule", node("div", "", node("span", "badge " + v.key, v.label)), node("p", "", v.criteria)));
      if (r.tracks.length) {
        out.append(node("h2", "", "Fit tracks"));
        for (const t of r.tracks) out.append(node("div", "rule", node("strong", "", t.label), node("p", "", t.description)));
      }
      out.append(node("details", "", node("summary", "", "How confidence is calculated"),
        ...r.confidence_caps.map(x => node("p", "", node("strong", "", x.cap + " · " + x.condition + "  "), x.note))));
    } catch { out.textContent = "Could not load the fit rubric."; }
  }
  function renderDetail(c) {
    const v = c.latest_verdict, body = $("drawer-body");
    $("drawer-name").textContent = c.name;
    $("drawer-meta").replaceChildren(link(c.website_url, c.domain || "Website"), node("span", "", when(c.last_enriched_at)));
    body.replaceChildren(); body.scrollTop = 0;
    if (!v) { body.append(node("p", "warning", c.last_error || "Waiting for analysis.")); return; }
    const copy = button("icon", async () => {
      try { await navigator.clipboard.writeText(v.follow_up_question); copy.textContent = "Copied"; }
      catch { copy.textContent = "Select to copy"; }
      setTimeout(() => copy.replaceChildren(icon("copy")), 2000);
    }, icon("copy")); copy.ariaLabel = "Copy follow-up question";
    const download = node("a", "btn", icon("download"), "Download Excel");
    download.href = "/api/export.xlsx?company_id=" + encodeURIComponent(c.id);
    const sync = v.synced_to_sheet_at ? (c.source === "demo_csv" ? "Saved to demo CSV" : "Saved to Google Sheets")
      : ["sheet", "demo_csv"].includes(c.source) ? "Sheet sync pending" : "";
    body.append(node("div", "verdict", badge(v.fit_call), node("span", "", tracks[v.fit_track]), confidence(v)),
      node("div", "between result-export", sync, download),
      node("h3", "", explanations[v.fit_call] || "Reasoning"), node("p", "", v.reasoning),
      node("div", "question", node("div", "between", node("h3", "", "Follow-up question"), copy), v.follow_up_question),
      node("h3", "", "Evidence (" + v.evidence.length + ")"));
    if (!v.evidence.length) body.append(node("p", "muted", "No citations could be verified."));
    if (v.evidence.length) body.append(node("p", "muted", "Attribution is checked; review model interpretations against the sources."));
    for (const ev of v.evidence) {
      const source = sources[ev.source_type] || url(ev.source_url)?.hostname || ev.signal_ref;
      body.append(node("article", "", link(ev.source_url, source), node("strong", "", ev.claim), node("blockquote", "", ev.quote_or_fact)));
    }
    const audit = node("details", "audit", node("summary", "", "Analysis details"),
      node("p", "", "Run " + v.run_id.slice(0, 8) + " · " + label(c.source) + (c.sheet_row_number ? " · Row " + c.sheet_row_number : "")),
      node("p", "", v.signals_ok + " of " + v.signals_total + " usable signals · Initial confidence " + v.raw_confidence + "%"),
      node("p", "", v.llm_model + " · " + v.prompt_version));
    for (const issue of v.grounding_issues || []) audit.append(node("p", "", issue));
    for (const sig of c.signals || []) audit.append(node("details", "", node("summary", "", sources[sig.signal_key] || label(sig.signal_key), " · ", label(sig.status)), node("p", "", sig.summary), sig.source_url ? link(sig.source_url, "View source") : null));
    body.append(audit);
  }
  const drawer = $("detail-drawer"), modal = $("analyze-modal");
  async function openCompany(id, provided) {
    state.active = id; $("drawer-name").textContent = "Loading…"; $("drawer-meta").replaceChildren(); $("drawer-body").replaceChildren();
    drawer.showModal();
    try { const detail = provided || await api("companies/" + id); if (id === state.active) renderDetail(detail); }
    catch { $("drawer-body").textContent = "Unable to load this company."; }
  }
  drawer.onclose = () => { state.active = null; };
  document.querySelectorAll("[data-close]").forEach(b => b.onclick = () => b.closest("dialog").close());
  for (const d of [drawer, modal]) d.onclick = e => {
    const r = d.getBoundingClientRect();
    if (e.target === d && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)) d.close();
  };
  async function refresh() {
    await Promise.all([health(), companies(), runs()]);
  }
  async function showSubmission(run, key) {
    const [rows] = await Promise.all([companies(), runs(), health()]);
    const company = rows?.find(c => c.canonical_key === key);
    const v = company?.latest_verdict;
    if (run.status === "failed" || run.companies_failed) {
      submissionStatus("Analysis failed. Check the company and website, then try again.", "error");
      return;
    }
    if (!v || (run.companies_processed && v.run_id !== run.id)) {
      submissionStatus("Could not load the result. Refresh the company list to check its status.", "error");
      return;
    }
    const synced = run.status === "completed" && v.synced_to_sheet_at;
    const note = synced ? (state.demo ? "Saved to demo CSV." : "Saved to Google Sheets.") : "Sheet sync pending. You can download Excel now.";
    $("company-form").reset();
    submissionStatus(company.name + " · " + fits[v.fit_call] + " · " + v.confidence + "% confidence · " +
      (run.companies_processed ? "" : "Existing result. ") + note, synced ? "done" : "");
    if (!drawer.open && !modal.open && state.tab === "companies") openCompany(company.id);
  }
  function poll(id, key = null) {
    if (state.poll) return;
    state.poll = id; controls();
    let retries = 0;
    async function check() {
      try {
        const r = await api("runs/" + id);
        if (["queued", "running"].includes(r.status)) {
          retries = 0;
          if (key) submissionStatus("Checking public sources and assessing fit. This can take a minute.");
          setTimeout(check, 3000); return;
        }
        if (key) {
          await showSubmission(r, key);
          state.submitting = false; state.poll = null; controls(); return;
        }
        notify("Run " + label(r.status) + " · " + r.companies_processed + " analyzed · " + r.sheet_rows_updated + " synced" + (r.companies_failed ? " · " + r.companies_failed + " failed" : ""), r.status !== "completed");
        if (r.trigger_type === "excel_upload" && r.companies_skipped)
          notify(r.companies_processed + " analyzed. " + r.companies_skipped + " pending. Upload the same file again to continue.", true);
        state.poll = null; controls(); refresh();
      } catch {
        if (++retries <= 2) { setTimeout(check, 3000); return; }
        state.submitting = false; state.poll = null; controls();
        if (key) submissionStatus("Connection lost. Check Pipeline Runs for the latest status.", "error");
        else notify("Check Pipeline Runs for the latest status.", true);
      }
    }
    setTimeout(check, key ? 900 : 2300);
  }
  $("company-form").oninput = () => submissionStatus("");
  $("company-form").onsubmit = async e => {
    e.preventDefault();
    if ($("submit-company").disabled) return;
    const name = $("company-name").value.trim(), website_url = $("company-website").value.trim();
    if (!name || !website_url) return submissionStatus("Enter a company name and website.", "error");
    state.busy = state.submitting = true; controls();
    submissionStatus("Checking the website and looking for an existing result…");
    try {
      const r = await api("companies/submit", { method: "POST", body: JSON.stringify({ name, website_url }) });
      poll(r.run_id, r.canonical_key);
    } catch (err) {
      state.submitting = false; submissionStatus(err.message, "error");
    } finally { state.busy = false; controls(); }
  };
  $("run-pipeline-btn").onclick = async () => {
    state.busy = true; controls();
    try {
      const r = await api("runs/trigger", { method: "POST", headers: { "X-Trigger-Source": "dashboard" }, body: JSON.stringify({ force: false, retry_failed: true }) });
      notify("Checking the sheet for new or changed companies…"); poll(r.run_id);
    }
    catch (e) { notify(e.message, true); }
    finally { state.busy = false; controls(); }
  };
  function switchMode(upload) {
    $("analyze-form").hidden = upload; $("upload-form").hidden = !upload;
    $("single-mode").setAttribute("aria-pressed", String(!upload));
    $("upload-mode").setAttribute("aria-pressed", String(upload));
    $("modal-title").textContent = upload ? "Analyze a list" : "Analyze a company";
  }
  $("single-mode").onclick = () => switchMode(false);
  $("upload-mode").onclick = () => switchMode(true);
  $("open-analyze").onclick = () => {
    $("form-message").hidden = $("upload-message").hidden = true;
    switchMode(false); modal.showModal();
  };
  $("upload-form").onsubmit = async e => {
    e.preventDefault();
    const file = $("upload-file").files[0], message = $("upload-message"), btn = $("upload-btn");
    if (!file || state.busy || state.locked || state.poll) return;
    message.hidden = false;
    if (file.size > 5242880) { message.textContent = "Select a file under 5 MB."; return; }
    state.busy = true; controls(); btn.disabled = true; message.textContent = "Reading the company list…";
    try {
      const r = await api("companies/upload", { method: "POST", body: new FormData($("upload-form")) });
      modal.close(); $("upload-form").reset();
      notify((r.message || "List uploaded.") + (r.invalid ? " " + r.invalid + " invalid rows." : ""), !!r.invalid);
      if (r.run_id) poll(r.run_id);
    } catch (err) { if (modal.open) message.textContent = err.message; else notify(err.message, true); }
    finally { state.busy = false; controls(); btn.disabled = false; refresh(); }
  };
  $("analyze-form").onsubmit = async e => {
    e.preventDefault();
    if (state.busy || state.locked || state.poll) return;
    const name = $("analyze-name").value.trim(), message = $("form-message"), btn = $("analyze-btn");
    message.hidden = false;
    if (!name) { message.textContent = "Enter a company name."; return; }
    state.busy = true; controls(); btn.disabled = true; btn.textContent = "Analyzing…";
    message.textContent = "Collecting public evidence. This may take a minute.";
    try {
      const r = await api("companies/analyze", { method: "POST", body: JSON.stringify({ name, website_url: $("analyze-url").value.trim() || null, notes: $("analyze-notes").value.trim() || null, force: true }) });
      if (!r.company || r.status === "error") throw Error(r.error || "Analysis failed.");
      const show = modal.open; modal.close(); $("analyze-form").reset();
      if (show) openCompany(r.company.id, r.company);
      if (r.error || !show) notify(r.error || name + " analyzed.", !!r.error);
    } catch (err) { if (modal.open) message.textContent = err.message; else notify(err.message, true); }
    finally { state.busy = false; controls(); btn.disabled = false; btn.textContent = "Analyze company"; refresh(); }
  };
  $("drawer-rerun-btn").onclick = async () => {
    const id = state.active; if (!id) return;
    const b = $("drawer-rerun-btn"); state.busy = true; controls(); b.textContent = "Running…";
    try {
      const r = await api("companies/" + id + "/refresh", { method: "POST" });
      if (r.company && state.active === id) renderDetail(r.company);
      if (r.error) throw Error(r.error);
      if (!drawer.open) notify("Analysis updated.");
    } catch (e) {
      if (state.active === id) $("drawer-body").prepend(node("p", "warning", e.message)); else notify(e.message, true);
    } finally { state.busy = false; controls(); b.replaceChildren(icon("refresh"), "Re-run"); refresh(); }
  };
  const tabs = [...document.querySelectorAll("[data-tab]")];
  for (const [idx, b] of tabs.entries()) {
    b.onclick = () => {
      state.tab = b.dataset.tab;
      for (const t of tabs) {
        t.setAttribute("aria-selected", t === b); t.tabIndex = t === b ? 0 : -1; t.classList.toggle("active", t === b);
        $("tab-" + t.dataset.tab).hidden = t !== b;
      }
      $("page-title").textContent = { companies: "Company intelligence", runs: "Pipeline runs", rubric: "Fit rubric" }[state.tab];
      if (state.tab === "runs") runs(); if (state.tab === "rubric") rubric();
    };
    b.onkeydown = e => {
      if (!["ArrowLeft", "ArrowRight"].includes(e.key)) return;
      const target = tabs[(idx + (e.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length]; target.click(); target.focus();
    };
  }
  document.querySelectorAll("[data-sort]").forEach(b => b.onclick = () => {
    state.order = state.sort === b.dataset.sort ? -state.order : (b.dataset.sort === "name" || b.dataset.sort === "fit" ? 1 : -1);
    state.sort = b.dataset.sort; renderCompanies();
  });
  $("refresh-btn").onclick = async () => {
    state.checked = 0; const b = $("refresh-btn"); b.disabled = true; b.classList.add("spin"); await refresh(); b.disabled = false; b.classList.remove("spin");
  };
  $("include-idle").onchange = renderRuns;
  const compact = window.matchMedia("(max-width: 935px)");
  function searchHint() { $("search-input").placeholder = compact.matches ? "Search" : "Search companies or domains"; }
  compact.addEventListener("change", searchHint); searchHint();
  for (const id of ["fit-filter", "track-filter", "include-tests", "search-input"]) $(id).oninput = renderCompanies;
  setInterval(() => { if (!document.hidden && !state.busy && !state.poll && !document.querySelector("dialog[open]")) refresh(); }, 30000);
  refresh();
})();
