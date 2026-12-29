/* Safe DOM-only dashboard script (zero innerHTML interpolation of untrusted data). */

(() => {
  "use strict";

  const SOURCE_LABELS = {
    playwright_site: "Website",
    ats_hiring: "Job board",
    github_public: "GitHub",
    huggingface_public: "Hugging Face",
    hn_news: "Hacker News",
    encyclopedia: "Encyclopedia",
  };

  const state = {
    activeTab: "companies",
    activeCompanyId: null,
    pollTimer: null,
    fitProfile: "lh2",
    companies: [],
    runs: [],
    rubricLoaded: false,
    sheetCheck: null,
    sheetCheckAt: 0,
  };

  function el(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [key, val] of Object.entries(attrs)) {
      if (val === null || val === undefined) continue;
      if (key === "className") {
        node.className = val;
      } else if (key === "text") {
        node.textContent = String(val);
      } else if (key.startsWith("on") && typeof val === "function") {
        node.addEventListener(key.slice(2).toLowerCase(), val);
      } else {
        node.setAttribute(key, String(val));
      }
    }
    const list = Array.isArray(children) ? children : [children];
    for (const child of list) {
      if (child === null || child === undefined) continue;
      node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
    }
    return node;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function safeUrl(raw) {
    if (!raw || typeof raw !== "string") return null;
    try {
      const parsed = new URL(raw);
      return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
    } catch {
      return null;
    }
  }

  function fmtDateShort(iso) {
    if (!iso) return "—";
    const d = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(iso) ? iso : iso + "Z");
    if (Number.isNaN(d.getTime())) return "—";
    return d.toLocaleDateString("en-US", { month: "short", day: "numeric" });
  }

  function fmtDateTime(iso) {
    if (!iso) return "—";
    const d = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(iso) ? iso : iso + "Z");
    if (Number.isNaN(d.getTime())) return "—";
    return d.toISOString().replace("T", " ").slice(0, 16) + " UTC";
  }

  function fmtFit(val) {
    if (val === "STRONG_FIT") return "Strong fit";
    if (val === "MODERATE_FIT") return "Moderate fit";
    if (val === "WEAK_FIT") return state.fitProfile === "lh2" ? "Weak fit" : "Not fit";
    if (val === "INSUFFICIENT_DATA") return "Insufficient data";
    return fmtLabel(val);
  }

  function fmtLabel(val) {
    if (!val) return "—";
    const text = String(val).replace(/_/g, " ").toLowerCase();
    return text.charAt(0).toUpperCase() + text.slice(1);
  }

  function fmtSource(key) {
    return SOURCE_LABELS[key] || fmtLabel(key);
  }

  function showBanner(text, kind = "info") {
    const banner = document.getElementById("banner");
    banner.className = `banner ${kind === "error" ? "error" : kind === "success" ? "success" : ""}`;
    clear(banner);
    banner.appendChild(el("span", { text }));
    banner.appendChild(
      el("button", {
        type: "button",
        className: "btn btn-ghost btn-sm",
        text: "Dismiss",
        onClick: () => banner.classList.add("hidden"),
      })
    );
  }

  function setAnalyzeOpen(open) {
    const panel = document.getElementById("analyze-panel");
    const btn = document.getElementById("toggle-analyze-btn");
    panel.classList.toggle("hidden", !open);
    btn.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) {
      document.getElementById("analyze-name").focus();
    }
  }

  async function apiFetch(url, options = {}) {
    const res = await fetch(url, {
      ...options,
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    });
    const text = await res.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { detail: text };
    }
    if (!res.ok) {
      if (Array.isArray(data.detail)) throw new Error(data.detail.map((e) => e.msg).join(" "));
      throw new Error(data.detail || data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  async function loadHealth() {
    const badge = document.getElementById("health-badge");
    try {
      const h = await apiFetch("/api/health");
      const ok = h.status === "ok" && h.database && h.database.ok;
      state.fitProfile = h.fit_profile || "lh2";

      const isLh2 = state.fitProfile === "lh2";
      document.getElementById("kpi-moderate-card").classList.toggle("hidden", !isLh2);
      document.getElementById("track-filter").classList.toggle("hidden", !isLh2);
      document.getElementById("kpi-other-label").textContent = isLh2 ? "Weak / Unclear" : "Not fit / Unclear";

      if (h.sheets?.configured && !h.demo_csv && Date.now() - state.sheetCheckAt > 120000) {
        state.sheetCheck = await apiFetch("/api/sheets/status").catch(() => ({ connected: false }));
        state.sheetCheckAt = Date.now();
      }
      const sheet = h.sheets?.configured && !h.demo_csv ? state.sheetCheck : null;
      const configured = h.llm?.ready && (sheet?.connected || h.demo_csv);
      badge.className = `status-pill ${ok && configured ? "status-ok" : "status-warn"}`;
      badge.textContent = !ok ? "Degraded" : !h.llm?.ready ? "LLM setup needed" :
        h.demo_csv ? "Local CSV demo" : !h.sheets?.configured ? "Sheet setup needed" :
        sheet?.connected ? "Sheet connected" : "Sheet access failed";

      // Populate collapsed System details panel in footer
      document.getElementById("meta-db").textContent = h.database?.dialect || "unknown";
      document.getElementById("meta-browser").textContent = h.playwright?.installed
        ? `playwright (${h.playwright.browser_mode})`
        : "missing";
      document.getElementById("meta-llm").textContent =
        h.llm?.configured_providers?.length > 0 ? h.llm.configured_providers[0] : "not configured";
      document.getElementById("meta-scheduler").textContent = h.scheduler?.running
        ? `every ${h.scheduler.interval_minutes}m`
        : "disabled";

      const sheetLink = document.getElementById("sheet-link");
      const sheetHref = safeUrl(h.sheets?.sheet_url);
      document.getElementById("source-help").textContent = h.demo_csv
        ? "Using local CSV demo. Run the pipeline or add a single company to review verdicts."
        : sheet?.connected
        ? "Add companies to the Google Sheet or analyze one directly to review fit and evidence."
        : sheet?.detail || "Analyze a company directly, or connect a Google Sheet to process rows automatically.";

      if (h.demo_csv) {
        sheetLink.href = "/api/demo/worksheet";
        sheetLink.textContent = "Demo CSV ↗";
        sheetLink.classList.remove("hidden");
      } else if (sheetHref) {
        sheetLink.textContent = "Google Sheet ↗";
        sheetLink.href = sheetHref;
        sheetLink.classList.remove("hidden");
      } else {
        sheetLink.classList.add("hidden");
      }

      const runBtn = document.getElementById("run-pipeline-btn");
      if (!state.pollTimer) {
        runBtn.disabled = !configured || h.require_trigger_key;
        runBtn.title = !configured ? "Connect a sheet and LLM provider to run a batch." :
          h.require_trigger_key ? "Triggered via scheduled automation." : "";
      }
      if (h.active_run_id && !state.pollTimer) {
        startPollingRun(h.active_run_id);
      }
    } catch {
      badge.className = "status-pill status-warn";
      badge.textContent = "Unreachable";
    }
  }

  async function loadStats() {
    try {
      const s = await apiFetch("/api/stats");
      document.getElementById("kpi-total").textContent = String(s.total_companies ?? 0);
      document.getElementById("kpi-pending").textContent = s.pending_companies
        ? `${s.pending_companies} pending`
        : "";
      document.getElementById("kpi-strong").textContent = String(s.fit_counts?.STRONG_FIT ?? 0);
      document.getElementById("kpi-moderate").textContent = String(s.fit_counts?.MODERATE_FIT ?? 0);
      const weakInsuf = (s.fit_counts?.WEAK_FIT ?? 0) + (s.fit_counts?.INSUFFICIENT_DATA ?? 0);
      document.getElementById("kpi-weak").textContent = String(weakInsuf);
      document.getElementById("kpi-errors").textContent = s.error_companies
        ? `${s.error_companies} failed`
        : "";
      document.getElementById("kpi-conf").textContent = s.avg_confidence != null ? `${s.avg_confidence}%` : "—";
    } catch {
      // Quiet on transient stats errors
    }
  }

  function renderConfidenceCell(verdict, { showRaw = false } = {}) {
    if (!verdict) return el("span", { className: "cell-muted", text: "—" });
    const c = Number(verdict.confidence || 0);
    const tier = c >= 70 ? "high" : c >= 45 ? "mid" : "low";
    const changed = showRaw && verdict.raw_confidence !== verdict.confidence;
    return el("div", { className: "conf-wrap" }, [
      el("div", { className: "conf-num", text: changed ? `${c}% (raw ${verdict.raw_confidence}%)` : `${c}%` }),
      el("div", { className: "conf-track" }, [
        el("div", { className: `conf-fill ${tier}`, style: `width: ${Math.max(0, Math.min(100, c))}%` }),
      ]),
    ]);
  }

  async function loadCompanies() {
    const tbody = document.getElementById("companies-tbody");
    const params = new URLSearchParams();
    const fit = document.getElementById("fit-filter").value;
    const track = document.getElementById("track-filter").value;
    const q = document.getElementById("search-input").value.trim();
    if (fit) params.set("fit_call", fit);
    if (track && state.fitProfile === "lh2") params.set("fit_track", track);
    if (q) params.set("q", q);

    try {
      const companies = await apiFetch(`/api/companies?${params.toString()}`);
      state.companies = companies;
      clear(tbody);

      if (!companies.length) {
        tbody.appendChild(
          el("tr", {}, [
            el("td", {
              colSpan: 6,
              className: "empty-cell",
              text: "No companies found. Add one above or adjust your filters.",
            }),
          ])
        );
        return;
      }

      for (const c of companies) {
        const v = c.status === "done" ? c.latest_verdict : null;
        const href = safeUrl(c.website_url);
        const companyCell = el("td", {}, [
          el("div", { className: "company-name", text: c.name }),
          href
            ? el("a", {
                className: "company-domain",
                href,
                target: "_blank",
                rel: "noopener noreferrer",
                text: c.domain || href,
                onClick: (ev) => ev.stopPropagation(),
              })
            : el("div", { className: "company-domain", text: c.domain || "No website" }),
        ]);

        const fitBadge = v
          ? el("span", { className: `badge badge-${v.fit_call}`, text: fmtFit(v.fit_call) })
          : el("span", { className: `badge badge-${c.status}`, text: fmtLabel(c.status) });

        const qText = v ? v.follow_up_question : c.last_error || "Pending review";

        const tr = el("tr", { className: "company-row", onClick: () => openDrawer(c.id) }, [
          companyCell,
          el("td", {}, [fitBadge]),
          el("td", {}, [renderConfidenceCell(v)]),
          el("td", {}, [el("div", { className: "q-preview", text: qText })]),
          el("td", { className: "cell-muted", text: fmtDateShort(c.last_enriched_at || c.updated_at) }),
          el("td", { className: "col-action" }, [
            el("button", {
              type: "button",
              className: "btn btn-ghost btn-sm",
              text: "Inspect",
              onClick: (ev) => {
                ev.stopPropagation();
                openDrawer(c.id);
              },
            }),
          ]),
        ]);
        tbody.appendChild(tr);
      }
    } catch (err) {
      clear(tbody);
      tbody.appendChild(
        el("tr", {}, [el("td", { colSpan: 6, className: "empty-cell", text: `Unable to load companies: ${err.message}` })])
      );
    }
  }

  async function loadRuns() {
    const tbody = document.getElementById("runs-tbody");
    try {
      const runs = await apiFetch("/api/runs?limit=30");
      state.runs = runs;
      clear(tbody);

      if (!runs.length) {
        tbody.appendChild(
          el("tr", {}, [el("td", { colSpan: 6, className: "empty-cell", text: "No runs recorded yet." })])
        );
        return;
      }

      for (const r of runs) {
        const processedText = r.companies_failed
          ? `${r.companies_succeeded} ok, ${r.companies_failed} failed`
          : `${r.companies_processed} of ${r.companies_seen}`;
        const notesParts = [];
        if (r.duplicates_detected) notesParts.push(`${r.duplicates_detected} duplicate`);
        if (r.error_summary) notesParts.push(r.error_summary);

        tbody.appendChild(
          el("tr", {}, [
            el("td", { className: "cell-muted", title: `Run ID: ${r.id}`, text: fmtDateTime(r.started_at) }),
            el("td", { text: fmtLabel(r.trigger_type) + (r.metadata_json?.demo_csv ? " (CSV)" : "") }),
            el("td", {}, [el("span", { className: `badge badge-${r.status}`, text: fmtLabel(r.status) })]),
            el("td", { text: processedText }),
            el("td", { text: r.sheet_rows_updated ? `${r.sheet_rows_updated} updated` : "—" }),
            el("td", {}, [el("div", { className: "q-preview", text: notesParts.join(" · ") || "—" })]),
          ])
        );
      }
    } catch (err) {
      clear(tbody);
      tbody.appendChild(
        el("tr", {}, [el("td", { colSpan: 6, className: "empty-cell", text: `Unable to load runs: ${err.message}` })])
      );
    }
  }

  async function loadRubric() {
    if (state.rubricLoaded) return;
    const target = document.getElementById("rubric-content");
    try {
      const rubric = await apiFetch("/api/rubric");
      clear(target);
      target.appendChild(el("h2", { text: rubric.title }));
      target.appendChild(el("p", { className: "subtitle", text: rubric.context }));

      target.appendChild(el("h3", { text: "Verdicts" }));
      const vGrid = el("div", { className: "rubric-grid" });
      for (const v of rubric.verdicts || []) {
        vGrid.appendChild(
          el("div", { className: "rubric-card" }, [
            el("div", { style: "margin-bottom:6px;" }, [
              el("span", { className: `badge badge-${v.key}`, text: v.label }),
            ]),
            el("p", { text: v.criteria }),
          ])
        );
      }
      target.appendChild(vGrid);

      if (rubric.tracks && rubric.tracks.length > 0) {
        target.appendChild(el("h3", { text: "Tracks" }));
        const tGrid = el("div", { className: "rubric-grid" });
        for (const t of rubric.tracks) {
          tGrid.appendChild(
            el("div", { className: "rubric-card" }, [
              el("h4", { text: t.label }),
              el("p", { text: t.description }),
            ])
          );
        }
        target.appendChild(tGrid);
      }

      if (rubric.confidence_caps && rubric.confidence_caps.length > 0) {
        target.appendChild(
          el("details", { className: "tech-details" }, [
            el("summary", { text: "How confidence is calibrated" }),
            el("table", {}, [
              el("thead", {}, [
                el("tr", {}, [
                  el("th", { text: "Condition" }),
                  el("th", { text: "Adjustment" }),
                  el("th", { text: "Reason" }),
                ]),
              ]),
              el(
                "tbody",
                {},
                rubric.confidence_caps.map((row) =>
                  el("tr", {}, [
                    el("td", { text: row.condition }),
                    el("td", { className: "mono", text: String(row.cap) }),
                    el("td", { text: row.note }),
                  ])
                )
              ),
            ]),
          ])
        );
      }
      state.rubricLoaded = true;
    } catch (err) {
      target.textContent = `Unable to load rubric: ${err.message}`;
    }
  }

  function renderDrawer(detail) {
    document.getElementById("drawer-name").textContent = detail.name;
    const meta = document.getElementById("drawer-meta");
    clear(meta);
    const href = safeUrl(detail.website_url);
    if (href) {
      meta.appendChild(
        el("a", {
          href,
          target: "_blank",
          rel: "noopener noreferrer",
          className: "company-domain",
          text: detail.domain || href,
        })
      );
    }
    if (detail.sheet_row_number) {
      meta.appendChild(el("span", { text: `Row ${detail.sheet_row_number}` }));
    }
    if (detail.last_enriched_at) {
      meta.appendChild(el("span", { text: `Checked ${fmtDateShort(detail.last_enriched_at)}` }));
    }

    const body = document.getElementById("drawer-body");
    clear(body);

    const v = detail.latest_verdict;
    if (v) {
      const verdictBadges = [
        el("span", { className: `badge badge-${v.fit_call}`, text: fmtFit(v.fit_call) }),
      ];
      if (state.fitProfile === "lh2" && v.fit_track && v.fit_track !== "NONE") {
        verdictBadges.push(el("span", { className: "badge badge-INSUFFICIENT_DATA", text: fmtLabel(v.fit_track) }));
      }

      body.appendChild(
        el("div", { className: "verdict-summary" }, [
          el("div", { style: "display:flex; gap:8px; flex-wrap:wrap; align-items:center;" }, verdictBadges),
          renderConfidenceCell(v, { showRaw: v.raw_confidence !== v.confidence }),
        ])
      );

      body.appendChild(
        el("div", { className: "drawer-section" }, [
          el("h3", { text: "Reasoning" }),
          el("div", { className: "reasoning-box", text: v.reasoning }),
        ])
      );

      body.appendChild(
        el("div", { className: "drawer-section" }, [
          el("h3", { text: "Follow-up question" }),
          el("div", { className: "followup-box" }, [
            el("span", { text: v.follow_up_question }),
            el("button", {
              type: "button",
              className: "btn btn-ghost btn-sm",
              text: "Copy",
              onClick: async (ev) => {
                try {
                  await navigator.clipboard.writeText(v.follow_up_question);
                  ev.target.textContent = "Copied";
                  setTimeout(() => (ev.target.textContent = "Copy"), 1500);
                } catch {
                  ev.target.textContent = "Select text";
                }
              },
            }),
          ]),
        ])
      );

      if (v.grounding_issues && v.grounding_issues.length > 0) {
        body.appendChild(
          el("div", { className: "drawer-section" }, [
            el("div", { className: "note-box" }, [
              el("strong", { text: "Confidence notes" }),
              el(
                "ul",
                {},
                v.grounding_issues.map((issue) => el("li", { text: issue }))
              ),
            ]),
          ])
        );
      }

      body.appendChild(
        el("div", { className: "drawer-section" }, [
          el("h3", { text: `Supporting evidence (${(v.evidence || []).length})` }),
          ...(v.evidence && v.evidence.length
            ? v.evidence.map((evItem) => {
                const evHref = safeUrl(evItem.source_url);
                return el("div", { className: "evidence-card" }, [
                  el("div", { className: "evidence-source", text: fmtSource(evItem.source_type) }),
                  el("div", { className: "evidence-claim", text: evItem.claim || "" }),
                  evItem.quote_or_fact
                    ? el("div", { className: "evidence-fact", text: evItem.quote_or_fact })
                    : null,
                  evHref
                    ? el("a", {
                        className: "evidence-url",
                        href: evHref,
                        target: "_blank",
                        rel: "noopener noreferrer",
                        text: evHref,
                      })
                    : null,
                ]);
              })
            : [el("div", { className: "cell-muted", text: "No supporting citations recorded." })]),
        ])
      );
    } else if (detail.last_error) {
      body.appendChild(el("div", { className: "note-box", text: detail.last_error }));
    } else {
      body.appendChild(el("div", { className: "empty-cell", text: "No verdict yet for this company." }));
    }

    // Internal/diagnostic details tucked behind a single collapsed disclosure
    const techChildren = [el("summary", { text: "Technical details" })];
    if (v) {
      techChildren.push(
        el("div", {
          className: "provenance-line",
          text: `run=${v.run_id.slice(0, 8)} · source=${detail.source} · model=${v.llm_provider}/${v.llm_model} · prompt=${v.prompt_version} · latency=${v.latency_ms}ms · signals=${v.signals_ok}/${v.signals_total} · grounding=${v.grounding_status}`,
        })
      );
    }
    if (detail.signals && detail.signals.length > 0) {
      for (const sig of detail.signals) {
        techChildren.push(
          el("details", { className: "signal-card" }, [
            el("summary", {}, [
              el("span", { style: "display:flex; gap:8px; align-items:center;" }, [
                el("strong", { text: fmtSource(sig.signal_key) }),
                el("span", { className: "mono", style: "color:#64748b;", text: `${sig.signal_ref} · ${sig.engine}` }),
              ]),
              el("span", { style: "display:flex; gap:8px; align-items:center;" }, [
                el("span", { className: "mono", style: "color:#64748b;", text: `${sig.elapsed_ms}ms` }),
                el("span", { className: `badge badge-${sig.status}`, text: fmtLabel(sig.status) }),
              ]),
            ]),
            el("div", { className: "signal-body" }, [
              el("p", { style: "margin-top:0;", text: sig.summary || "" }),
              sig.error_message
                ? el("p", { style: "color:#be123c;", text: sig.error_message })
                : null,
              safeUrl(sig.source_url)
                ? el("p", {}, [
                    el("a", {
                      href: safeUrl(sig.source_url),
                      target: "_blank",
                      rel: "noopener noreferrer",
                      className: "evidence-url",
                      text: sig.source_url,
                    }),
                  ])
                : null,
              el("pre", { className: "signal-json", text: JSON.stringify(sig.data_json || {}, null, 2) }),
            ]),
          ])
        );
      }
    }
    body.appendChild(el("details", { className: "tech-details" }, techChildren));
  }

  async function openDrawer(companyId) {
    state.activeCompanyId = companyId;
    document.getElementById("drawer-backdrop").classList.remove("hidden");
    document.getElementById("detail-drawer").classList.remove("hidden");
    const body = document.getElementById("drawer-body");
    clear(body);
    body.appendChild(el("div", { className: "empty-cell", text: "Loading details…" }));
    try {
      const detail = await apiFetch(`/api/companies/${companyId}`);
      if (state.activeCompanyId === companyId) renderDrawer(detail);
    } catch (err) {
      clear(body);
      body.appendChild(el("div", { className: "note-box", text: err.message }));
    }
  }

  function closeDrawer() {
    document.getElementById("drawer-backdrop").classList.add("hidden");
    document.getElementById("detail-drawer").classList.add("hidden");
    state.activeCompanyId = null;
  }

  function startPollingRun(runId) {
    if (state.pollTimer) clearInterval(state.pollTimer);
    const btn = document.getElementById("run-pipeline-btn");
    btn.disabled = true;
    btn.textContent = "Running…";

    state.pollTimer = setInterval(async () => {
      try {
        const run = await apiFetch(`/api/runs/${runId}`);
        if (["completed", "partial_failure", "failed"].includes(run.status)) {
          clearInterval(state.pollTimer);
          state.pollTimer = null;
          btn.disabled = false;
          btn.textContent = "Run Pipeline";
          const kind = run.status === "completed" ? "success" : "error";
          showBanner(
            `Run ${run.status}: ${run.companies_succeeded} succeeded, ${run.companies_failed} failed.`,
            kind
          );
          refreshAll();
        }
      } catch {
        clearInterval(state.pollTimer);
        state.pollTimer = null;
        btn.disabled = false;
        btn.textContent = "Run Pipeline";
      }
    }, 2500);
  }

  async function refreshAll() {
    await Promise.all([loadHealth(), loadStats(), loadCompanies(), loadRuns()]);
  }

  // Event bindings
  document.getElementById("toggle-analyze-btn").addEventListener("click", () => {
    const isHidden = document.getElementById("analyze-panel").classList.contains("hidden");
    setAnalyzeOpen(isHidden);
  });
  document.getElementById("cancel-analyze-btn").addEventListener("click", () => {
    document.getElementById("analyze-form").reset();
    setAnalyzeOpen(false);
  });

  document.querySelectorAll(".tab").forEach((tabBtn) => {
    tabBtn.addEventListener("click", () => {
      const name = tabBtn.dataset.tab;
      state.activeTab = name;
      document.querySelectorAll(".tab").forEach((t) => {
        const active = t.dataset.tab === name;
        t.classList.toggle("active", active);
        t.setAttribute("aria-selected", active ? "true" : "false");
      });
      document.getElementById("tab-companies").classList.toggle("hidden", name !== "companies");
      document.getElementById("tab-runs").classList.toggle("hidden", name !== "runs");
      document.getElementById("tab-rubric").classList.toggle("hidden", name !== "rubric");
      document.getElementById("companies-filters").classList.toggle("hidden", name !== "companies");
      if (name === "runs") loadRuns();
      if (name === "rubric") loadRubric();
    });
  });

  document.getElementById("run-pipeline-btn").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/runs/trigger", {
        method: "POST",
        headers: { "X-Trigger-Source": "dashboard" },
        body: JSON.stringify({ force: false, retry_failed: true }),
      });
      showBanner("Pipeline run started. Updating results automatically…");
      startPollingRun(res.run_id);
    } catch (err) {
      showBanner(err.message, "error");
    }
  });

  document.getElementById("analyze-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const btn = document.getElementById("analyze-btn");
    const name = document.getElementById("analyze-name").value.trim();
    const website_url = document.getElementById("analyze-url").value.trim() || null;
    const notes = document.getElementById("analyze-notes").value.trim() || null;
    if (!name) return;

    btn.disabled = true;
    btn.textContent = "Analyzing…";
    try {
      const res = await apiFetch("/api/companies/analyze", {
        method: "POST",
        body: JSON.stringify({ name, website_url, notes, force: true }),
      });
      if (res.status === "error") {
        showBanner(`Could not analyze ${name}: ${res.error}`, "error");
      } else {
        showBanner(res.error || `Finished analyzing ${name}.`, res.error ? "error" : "success");
        document.getElementById("analyze-form").reset();
        setAnalyzeOpen(false);
        await refreshAll();
        if (res.company && res.company.id) {
          renderDrawer(res.company);
          state.activeCompanyId = res.company.id;
          document.getElementById("drawer-backdrop").classList.remove("hidden");
          document.getElementById("detail-drawer").classList.remove("hidden");
        }
      }
    } catch (err) {
      showBanner(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "Analyze";
    }
  });

  document.getElementById("drawer-close-btn").addEventListener("click", closeDrawer);
  document.getElementById("drawer-backdrop").addEventListener("click", closeDrawer);
  document.getElementById("drawer-rerun-btn").addEventListener("click", async () => {
    if (!state.activeCompanyId) return;
    const btn = document.getElementById("drawer-rerun-btn");
    btn.disabled = true;
    btn.textContent = "Running…";
    try {
      const res = await apiFetch(`/api/companies/${state.activeCompanyId}/refresh`, { method: "POST" });
      if (res.company) renderDrawer(res.company);
      showBanner(res.error || "Company updated.", res.error ? "error" : "success");
      refreshAll();
    } catch (err) {
      showBanner(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "Re-run";
    }
  });

  let searchDebounce = null;
  document.getElementById("search-input").addEventListener("input", () => {
    clearTimeout(searchDebounce);
    searchDebounce = setTimeout(loadCompanies, 250);
  });
  document.getElementById("fit-filter").addEventListener("change", loadCompanies);
  document.getElementById("track-filter").addEventListener("change", loadCompanies);
  document.getElementById("refresh-btn").addEventListener("click", () => {
    state.sheetCheckAt = 0;
    refreshAll();
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && state.activeCompanyId) closeDrawer();
  });
  setInterval(() => {
    if (!document.hidden && !state.pollTimer) refreshAll();
  }, 30000);
  refreshAll();
})();
