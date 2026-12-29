/* Safe DOM-only dashboard script (zero innerHTML interpolation of untrusted scraped data). */

(() => {
  "use strict";

  const state = {
    activeTab: "companies",
    activeCompanyId: null,
    pollTimer: null,
    companies: [],
    runs: [],
    rubricLoaded: false,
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

  function fmtDate(iso) {
    if (!iso) return "—";
    const d = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(iso) ? iso : iso + "Z");
    if (Number.isNaN(d.getTime())) return "—";
    return d.toISOString().replace("T", " ").slice(0, 16);
  }

  function fmtLabel(val) {
    if (!val) return "—";
    return String(val).replace(/_/g, " ");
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
      if (Array.isArray(data.detail)) throw new Error(data.detail.map(e => e.msg).join(" "));
      throw new Error(data.detail || data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  async function loadHealth() {
    const badge = document.getElementById("health-badge");
    try {
      const h = await apiFetch("/api/health");
      const ok = h.status === "ok" && h.database && h.database.ok;
      const configured = h.llm?.ready && (h.sheets?.configured || h.demo_csv);
      badge.className = `status-pill ${ok && configured ? "status-ok" : "status-warn"}`;
      badge.textContent = !ok ? "Degraded" : !h.llm?.ready ? "LLM setup needed" :
        h.demo_csv ? "Local CSV demo" : !h.sheets?.configured ? "Sheet setup needed" : "Ready";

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
        ? "This demo reads and updates a local CSV. Run the pipeline to process the starter companies, or analyze a company below."
        : "Add companies to the Google Sheet or analyze one below. Inspect a verdict to review its evidence.";
      if (h.demo_csv) {
        sheetLink.href = "/api/demo/worksheet";
        sheetLink.textContent = "Demo rows ↗";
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
        runBtn.title = !configured ? "Configure a data source and LLM to run a batch." :
          h.require_trigger_key ? "Use the API with the trigger key." : "";
      }
      if (h.active_run_id && !state.pollTimer) {
        startPollingRun(h.active_run_id);
      }
    } catch (err) {
      badge.className = "status-pill status-warn";
      badge.textContent = "Unreachable";
    }
  }

  async function loadStats() {
    try {
      const s = await apiFetch("/api/stats");
      document.getElementById("kpi-total").textContent = String(s.total_companies ?? 0);
      document.getElementById("kpi-pending").textContent = `${s.pending_companies ?? 0} pending`;
      document.getElementById("kpi-strong").textContent = String(s.fit_counts?.STRONG_FIT ?? 0);
      document.getElementById("kpi-moderate").textContent = String(s.fit_counts?.MODERATE_FIT ?? 0);
      const weakInsuf = (s.fit_counts?.WEAK_FIT ?? 0) + (s.fit_counts?.INSUFFICIENT_DATA ?? 0);
      document.getElementById("kpi-weak").textContent = String(weakInsuf);
      document.getElementById("kpi-errors").textContent = `${s.error_companies ?? 0} errors`;
      document.getElementById("kpi-conf").textContent = s.avg_confidence != null ? `${s.avg_confidence}%` : "—";
    } catch {
      // Keep UI quiet on transient stats hiccup
    }
  }

  function renderConfidenceCell(verdict) {
    if (!verdict) return el("span", { className: "mono", text: "—" });
    const c = Number(verdict.confidence || 0);
    const tier = c >= 70 ? "high" : c >= 45 ? "mid" : "low";
    const changed = verdict.raw_confidence !== verdict.confidence;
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
    if (track) params.set("fit_track", track);
    if (q) params.set("q", q);

    try {
      const companies = await apiFetch(`/api/companies?${params.toString()}`);
      state.companies = companies;
      clear(tbody);

      if (!companies.length) {
        tbody.appendChild(
          el("tr", {}, [
            el("td", {
              colSpan: 9,
              className: "empty-cell",
              text: "No companies found. Try a different filter or run an analysis.",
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
              })
            : el("div", { className: "company-domain", text: c.domain || c.source }),
        ]);

        const fitBadge = v
          ? el("span", { className: `badge badge-${v.fit_call}`, text: fmtLabel(v.fit_call) })
          : el("span", { className: `badge badge-${c.status}`, text: fmtLabel(c.status) });

        const trackNode = v
          ? el("span", { className: "track-chip", text: fmtLabel(v.fit_track) })
          : el("span", { text: "—" });

        const signalsNode = v
          ? el("span", { className: "mono", text: `${v.signals_ok}/${v.signals_total}` })
          : el("span", { text: "—" });

        const groundNode = v
          ? el("span", { className: `badge badge-${v.grounding_status}`, text: fmtLabel(v.grounding_status) })
          : el("span", { text: "—" });

        const qText = v ? v.follow_up_question : c.last_error || "Awaiting run";

        const tr = el("tr", {}, [
          companyCell,
          el("td", {}, [fitBadge]),
          el("td", {}, [trackNode]),
          el("td", {}, [renderConfidenceCell(v)]),
          el("td", {}, [signalsNode]),
          el("td", {}, [groundNode]),
          el("td", {}, [el("div", { className: "q-preview", text: qText })]),
          el("td", {}, [el("span", { className: "mono", text: fmtDate(c.last_enriched_at || c.updated_at) })]),
          el("td", {}, [
            el("button", {
              type: "button",
              className: "btn btn-ghost btn-sm",
              text: "Inspect",
              onClick: () => openDrawer(c.id),
            }),
          ]),
        ]);
        tbody.appendChild(tr);
      }
    } catch (err) {
      clear(tbody);
      tbody.appendChild(
        el("tr", {}, [el("td", { colSpan: 9, className: "empty-cell", text: `Failed to load companies: ${err.message}` })])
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
          el("tr", {}, [el("td", { colSpan: 10, className: "empty-cell", text: "No pipeline runs recorded yet." })])
        );
        return;
      }

      for (const r of runs) {
        tbody.appendChild(
          el("tr", {}, [
            el("td", { className: "mono", text: r.id.slice(0, 8) }),
            el("td", { text: fmtLabel(r.trigger_type) + (r.metadata_json?.demo_csv ? " (CSV)" : "") }),
            el("td", {}, [el("span", { className: `badge badge-${r.status}`, text: fmtLabel(r.status) })]),
            el("td", { className: "mono", text: String(r.companies_seen) }),
            el("td", { className: "mono", text: String(r.companies_processed) }),
            el("td", { className: "mono", text: `${r.companies_succeeded} / ${r.companies_failed}` }),
            el("td", { className: "mono", text: String(r.duplicates_detected) }),
            el("td", { className: "mono", text: String(r.sheet_rows_updated) }),
            el("td", { className: "mono", text: fmtDate(r.started_at) }),
            el("td", {}, [el("div", { className: "q-preview", text: r.error_summary || "—" })]),
          ])
        );
      }
    } catch (err) {
      clear(tbody);
      tbody.appendChild(
        el("tr", {}, [el("td", { colSpan: 10, className: "empty-cell", text: `Failed to load runs: ${err.message}` })])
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

      target.appendChild(el("h3", { style: "margin-top:20px;", text: "Fit Verdicts" }));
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

      target.appendChild(el("h3", { text: "Strategic Tracks" }));
      const tGrid = el("div", { className: "rubric-grid" });
      for (const t of rubric.tracks || []) {
        tGrid.appendChild(
          el("div", { className: "rubric-card" }, [
            el("h4", { text: t.label }),
            el("p", { text: t.description }),
          ])
        );
      }
      target.appendChild(tGrid);

      target.appendChild(el("h3", { text: "Deterministic Confidence Caps" }));
      const tbl = el("table", { style: "min-width:0; border:1px solid #e2e8f0;" }, [
        el("thead", {}, [
          el("tr", {}, [
            el("th", { text: "Condition" }),
            el("th", { text: "Cap / Adjustment" }),
            el("th", { text: "Rationale" }),
          ]),
        ]),
        el(
          "tbody",
          {},
          (rubric.confidence_caps || []).map((row) =>
            el("tr", {}, [
              el("td", { text: row.condition }),
              el("td", { className: "mono", text: String(row.cap) }),
              el("td", { text: row.note }),
            ])
          )
        ),
      ]);
      target.appendChild(tbl);
      state.rubricLoaded = true;
    } catch (err) {
      target.textContent = `Failed to load rubric: ${err.message}`;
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
    meta.appendChild(el("span", { text: `Source: ${detail.source}` }));
    if (detail.sheet_row_number) meta.appendChild(el("span", { text: `${detail.source === "demo_csv" ? "CSV" : "Sheet"} row #${detail.sheet_row_number}` }));
    if (detail.last_synced_at) meta.appendChild(el("span", { text: `Synced: ${fmtDate(detail.last_synced_at)}` }));

    const body = document.getElementById("drawer-body");
    clear(body);

    if (detail.last_error && detail.latest_verdict) {
      body.appendChild(el("div", { className: "warning-box", text: "Last refresh failed. Showing the previous verdict. " + detail.last_error }));
    }
    const v = detail.latest_verdict;
    if (v) {
      body.appendChild(
        el("div", { className: "verdict-hero" }, [
          el("div", { style: "display:flex; gap:8px; flex-wrap:wrap; align-items:center;" }, [
            el("span", { className: `badge badge-${v.fit_call}`, text: fmtLabel(v.fit_call) }),
            el("span", { className: "track-chip", text: fmtLabel(v.fit_track) }),
            el("span", { className: `badge badge-${v.grounding_status}`, text: `Grounding: ${fmtLabel(v.grounding_status)}` }),
          ]),
          renderConfidenceCell(v),
        ])
      );

      body.appendChild(
        el("div", { className: "drawer-section" }, [
          el("h3", { text: "Analytical Reasoning" }),
          el("div", { className: "reasoning-box", text: v.reasoning }),
        ])
      );

      body.appendChild(
        el("div", { className: "drawer-section" }, [
          el("h3", { text: "Founder's Office Follow-up Question" }),
          el("div", { className: "followup-box" }, [
            el("span", { text: v.follow_up_question }),
            el("button", {
              type: "button",
              className: "btn btn-ghost btn-sm",
              text: "Copy",
              onClick: async (ev) => {
                try {
                  await navigator.clipboard.writeText(v.follow_up_question);
                  ev.target.textContent = "Copied!";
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
            el("div", { className: "warning-box" }, [
              el("strong", { text: "Grounding Verifier Adjustments" }),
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
          el("h3", { text: `Grounded Evidence (${(v.evidence || []).length})` }),
          ...(v.evidence && v.evidence.length
            ? v.evidence.map((evItem) => {
                const evHref = safeUrl(evItem.source_url);
                return el("div", { className: "evidence-card" }, [
                  el("div", { className: "evidence-top" }, [
                    el("span", { className: "sig-ref", text: evItem.signal_ref || "SIG" }),
                    el("span", { className: "track-chip", text: evItem.source_type || "signal" }),
                    el("span", { className: "track-chip", text: `strength: ${evItem.strength || "moderate"}` }),
                  ]),
                  el("div", { className: "evidence-claim", text: evItem.claim || "" }),
                  el("div", { className: "evidence-fact", text: evItem.quote_or_fact || "" }),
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
            : [el("div", { className: "empty-cell", text: "No grounded evidence citations recorded." })]),
        ])
      );

      body.appendChild(
        el("div", { className: "drawer-section" }, [
          el("h3", { text: "Model Provenance" }),
          el("div", {
            className: "mono",
            style: "color:#475569;",
            text: `provider=${v.llm_provider} · model=${v.llm_model} · prompt=${v.prompt_version} · latency=${v.latency_ms}ms · signals=${v.signals_ok}/${v.signals_total}`,
          }),
        ])
      );
    } else if (detail.last_error) {
      body.appendChild(
        el("div", { className: "warning-box", text: `Last error: ${detail.last_error}` })
      );
    } else {
      body.appendChild(el("div", { className: "empty-cell", text: "No verdict yet for this company." }));
    }

    body.appendChild(
      el("div", { className: "drawer-section" }, [
        el("h3", { text: `Collected Raw Signals (${(detail.signals || []).length})` }),
        ...(detail.signals || []).map((sig) =>
          el("details", { className: "signal-card" }, [
            el("summary", {}, [
              el("span", { style: "display:flex; gap:8px; align-items:center;" }, [
                el("span", { className: "sig-ref", text: sig.signal_ref }),
                el("span", { text: sig.signal_key }),
                el("span", { className: "mono", style: "color:#64748b;", text: sig.engine }),
              ]),
              el("span", { style: "display:flex; gap:8px; align-items:center;" }, [
                el("span", { className: "mono", style: "color:#64748b;", text: `${sig.elapsed_ms}ms` }),
                el("span", { className: `badge badge-${sig.status}`, text: fmtLabel(sig.status) }),
              ]),
            ]),
            el("div", { className: "signal-body" }, [
              el("p", { style: "margin-top:0;", text: sig.summary || "" }),
              sig.error_message
                ? el("p", { style: "color:#be123c;", text: `Error: ${sig.error_message}` })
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
        ),
      ])
    );
  }

  async function openDrawer(companyId) {
    state.activeCompanyId = companyId;
    document.getElementById("drawer-backdrop").classList.remove("hidden");
    document.getElementById("detail-drawer").classList.remove("hidden");
    const body = document.getElementById("drawer-body");
    clear(body);
    body.appendChild(el("div", { className: "empty-cell", text: "Loading intelligence dossier…" }));
    try {
      const detail = await apiFetch(`/api/companies/${companyId}`);
      if (state.activeCompanyId === companyId) renderDrawer(detail);
    } catch (err) {
      clear(body);
      body.appendChild(el("div", { className: "warning-box", text: err.message }));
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
            `Run ${run.id.slice(0, 8)} ${run.status}: processed ${run.companies_processed}, succeeded ${run.companies_succeeded}, failed ${run.companies_failed}, rows updated ${run.sheet_rows_updated}.`,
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
      showBanner(`Pipeline run ${res.run_id.slice(0, 8)} queued. Reading company rows and collecting evidence…`);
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
    btn.textContent = "Enriching…";
    try {
      const res = await apiFetch("/api/companies/analyze", {
        method: "POST",
        body: JSON.stringify({ name, website_url, notes, force: true }),
      });
      if (res.status === "error") {
        showBanner(`Analysis failed for ${name}: ${res.error}`, "error");
      } else {
        showBanner(res.error || `Completed live analysis for ${name}. Opening dossier…`, res.error ? "error" : "success");
        document.getElementById("analyze-form").reset();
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
      btn.textContent = "Analyze Now";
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
      showBanner(res.error || "Company re-enriched and re-judged.", res.error ? "error" : "success");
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
  document.getElementById("refresh-btn").addEventListener("click", refreshAll);

  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && state.activeCompanyId) closeDrawer();
  });
  setInterval(() => {
    if (!document.hidden && !state.pollTimer) refreshAll();
  }, 30000);
  refreshAll();
})();
