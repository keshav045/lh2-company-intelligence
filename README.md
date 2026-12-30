# LH2 Company Intelligence Agent

An autonomous, fault-tolerant company-intelligence pipeline built for the **LH2 AI Labs — Founder's Office (Automation Intern)** application task.

Enter a company on the dashboard or add a row in Google Sheets. The pipeline collects evidence with **Playwright Chromium** and four public APIs, stores an audit trail in **PostgreSQL**, checks citations, caps confidence based on the evidence, and writes the verdict back to Google Sheets.

## Check a company

1. Open the [live dashboard](https://lh2-company-intel-agent-b3sh.onrender.com/). Enter the **Company name** and **Website** and select **Run analysis**. Only submit public information.
2. New domains get a Sheet row and an immediate analysis. An existing domain keeps its original Sheet inputs and reuses its assessment when unchanged. The results panel shows the fit, confidence, reasoning, evidence and sync status.
3. Choose **Download Excel** for that company or **Export Excel** above the table for all matching companies. The workbook includes **Companies** and **Evidence** sheets. The scheduled pipeline continues to process edits made directly in Google Sheets.

## Project video demo

**[Watch the demo (3:50)](https://raw.githubusercontent.com/keshav045/lh2-company-intelligence/main/docs/demo/lh2-company-intelligence.mp4)** · [Video file (MP4, 12 MB)](docs/demo/lh2-company-intelligence.mp4) · [English captions (SRT)](docs/demo/lh2-company-intelligence.srt)

Follow Mistral AI from a new Google Sheets row to a scheduled analysis. See why two cited sources capped confidence at 68%, then match the dashboard run ID to the verdict written back to the Sheet.

<a href="https://raw.githubusercontent.com/keshav045/lh2-company-intelligence/main/docs/demo/lh2-company-intelligence.mp4">
  <img src="docs/demo/preview.jpg" width="640" alt="Watch Keshav Agarwal's demo of the LH2 Company Intelligence Agent">
</a>

---

## Architecture

```mermaid
flowchart LR
    Sheet["Google Sheet\n(Source + Sync Back)"] -->|Poll / Service Account| Orch["Pipeline Orchestrator\n(Lease Lock + Dedup)"]
    Cron["GitHub Actions Cron\n(every 30m)"] -->|POST /api/runs/trigger| API["FastAPI App + Dashboard\n(Docker Container)"]
    Sched["APScheduler\n(in-app polling)"] --> Orch
    UI["Web Dashboard\n& REST API"] --> API
    API --> Orch

    subgraph Enrich["Fault-Isolated Enrichers (5 independent signals)"]
        S1["SIG-1: Playwright Chromium\n(public pages, SPA-aware, CAPTCHA-safe)"]
        S2["SIG-2: Public ATS APIs\n(Greenhouse / Lever / Ashby)"]
        S3["SIG-3: GitHub REST API\n(org, repos, ML/eval topics)"]
        S4["SIG-4: Hugging Face Hub API\n(models, datasets, downloads)"]
        S5["SIG-5: Hacker News Algolia API\n(launches & community mentions)"]
    end

    Orch --> S1
    S1 -->|Discovered org & ATS links| S2 & S3 & S4 & S5
    Enrich --> DB[("PostgreSQL\ncompanies · signals · verdicts\npipeline_runs · system_locks")]
    DB --> Judge["LLM Judge\n(Gemini → Groq → OpenAI-compat)"]
    Judge --> Verify["Deterministic Grounding Verifier\n(citation check + confidence caps)"]
    Verify --> DB
    Verify -->|Idempotent batch update| Sheet
```

---

## What "Fit" Means (LH2 AI Labs Thesis)

LH2 AI Labs builds specialized post-training data infrastructure, RL environments, evaluations, benchmarks, and expert-sourced / de-identified institutional datasets for frontier AI developers.

Each company is evaluated on **two strategic tracks** and assigned one **fit call**:

### Tracks
| Track | Meaning |
|---|---|
| `DEMAND_BUYER` | Builds, trains, post-trains, or evaluates LLMs, foundation/vertical models, or autonomous agents that need RL environments, evals, or expert data. |
| `DATA_PARTNER` | Holds proprietary non-public workflows, institutional corpora (clinical, legal, finance, engineering), or verified expert networks. |
| `BOTH` | Strong evidence for both building AI models and holding unique domain data or expert supply. |
| `NONE` | Neither track is supported by public evidence. |

### Fit Calls
| Verdict | Criteria |
|---|---|
| `STRONG_FIT` | Multiple independent signals corroborate active model/agent building, RL/eval/post-training hiring or releases, or deep proprietary domain data/expert pipelines. |
| `MODERATE_FIT` | Real AI productization or data moat cues exist, but key proof points (custom training vs. thin API wrapper, data rights, active ML hiring) remain partial. |
| `WEAK_FIT` | Evidence indicates a conventional business, retail brand, or SaaS/services product with minimal post-training data demand or unique data supply. |
| `INSUFFICIENT_DATA` | Too few reachable public signals exist to support a defensible judgment. |

### Evidence and confidence

Each confirmed source supplies numbered passages. The LLM selects those passages and explains what they imply for LH2. The server resolves the IDs to original text and source URLs. It also accepts exact text found in that signal. It discards unsupported quotes and citations to failed sources. These checks verify attribution. Reviewers still need to judge whether an interpretation follows from the evidence.

| Independent sources actually cited | Maximum confidence |
|---|---|
| None | 35, or 20 if no source succeeded |
| One | 45 |
| Two | 68 |
| Three | 85 |
| Four or more | 100 |

A guessed account name alone does not count as independent confirmation. Strong fit needs two independent confirmed sources with moderate or strong evidence. Weak citations remain visible but cannot raise the confidence cap. If all citations are weak, the cap is 35. A missing browser signal costs 12 points and each dropped citation costs 10 points. No surviving quotes means `INSUFFICIENT_DATA`. If no signal succeeds, the agent skips the LLM entirely and returns 15% confidence. A provider outage is an error that can be retried.

### How to review a decision

1. Open **Inspect** and compare the quoted passages with the linked pages. The Groq structured response selects from the passage IDs provided for that company. The server then verifies the signal and URL. A citation proves where the text came from. Check that the conclusion follows from it.
2. Check ownership. A job vacancy can support a hiring claim. It does not establish that the company can supply private data. Public projects hosted on a platform may belong to other publishers. A headline on Hacker News links to its discussion, and reposts of a cited page cannot increase independent coverage.
3. Check the confidence adjustments. Repeated quotations count once. The verifier checks selected quantities with their units, so a download count cannot substantiate a customer count. Missing citations, unsupported metrics or a strong decision based on one source can trigger one additional review.
4. Compare the follow-up question with what is still unknown. The score describes evidence strength. A score of 68 does not mean that 68% of similar decisions are correct.

The default profile is **lh2**. Sheet notes can trigger a refresh but are excluded from the LLM prompt. Use public information only. Open mode can display notes through the API. Protected mode hides notes, raw signal data, filenames, row numbers and internal errors. Company names, domains, summaries, citations, verdict history and run counts remain public. For a previously saved verdict, use **Force Refresh** once to apply new judgment rules.

### Measure accuracy on your own evaluation set

Choose a separate set of companies before changing the prompts. Include obvious buyers, potential data suppliers, conventional businesses and ambiguous names. Ask a reviewer to label one row per company using the four fit calls above, without looking at model predictions. Leave duplicate test rows unlabeled. Add those decisions in an **Expected Fit** column on a CSV export of the results.

Run `python scripts/score_verdicts.py reviewed.csv` locally. It prints the number reviewed, exact matches, missing results, strong-fit precision, the confusion matrix and row numbers to check. Missing or failed results count against the overall match rate. Unlabeled rows are ignored. A null precision means the model predicted no strong fits. Keep separate samples for tuning and final evaluation.

### What happens on a rerun

- The first row for a normalized domain wins. Without a website, a normalized name becomes the key. A duplicate gets a marker in its own row. The agent never appends verdict rows.
- Editing the company name, URL or notes triggers a fresh analysis. Set **Force Refresh** to **TRUE** for a fresh run on unchanged inputs.
- A failed Sheet write leaves the verdict in the database. The next poll retries that write without another model call. It also restores changed or cleared verdict cells from the saved result. Put manual comments in a separate column. Each write attempt rechecks inputs and header positions. Completed chunks retain their sync timestamps if a later chunk fails. Each row and its refresh flag are written together. Google Sheets does not provide an atomic compare-and-write here, so avoid sorting during an active run.
- Scheduled runs, API requests and uploads share a database lease. An API trigger reserves it before returning a run ID. Unchanged rows skip processing. Failed companies can retry on the next poll. The oldest pending work runs first, subject to the batch limit.

### Slow runs and recovery

The worker renews its lease every third of the configured lifetime while waiting on Chromium, public APIs, the judge and blocking Sheet operations. With `STALE_LOCK_MINUTES=2`, that is every 40 seconds, even if `COMPANY_TIMEOUT_SECONDS=240`. This timeout covers enrichment. Judgment has a separate 60-second budget. Each result transaction checks and renews the same unexpired owner and run ID. Sheet header changes, retries and batch writes also check ownership immediately before dispatch.

If renewal fails, the worker stops. Cancellation waits for outstanding Sheet calls to finish before releasing the lock. A new worker can reclaim an expired lease after a crash and mark the abandoned run failed. A request already accepted by Google cannot be recalled. The next poll reconciles managed cells against the saved verdict. A model request interrupted before persistence can incur another call. Keep worker clocks synchronized.

## Tool Choices & Why

| Component | Choice | Rationale |
|---|---|---|
| **Runtime / API** | Python 3.11 + FastAPI | Async I/O for concurrent signal enrichment, native Pydantic v2 schema enforcement, automatic OpenAPI docs at `/docs`, single container serving both API and dashboard. |
| **Browser Automation** | Playwright (headless Chromium) | Reliable modern SPA rendering, clean request interception (blocks images/fonts/media to cut memory on free tiers), and explicit JS DOM link harvesting to feed ATS/GitHub/HF enrichers. |
| **Database** | PostgreSQL (Neon / Supabase free tier) | Real relational persistence with JSON columns for raw signals, foreign keys, unique `canonical_key` constraints for duplicate prevention, and a lease-based `system_locks` table preventing overlapping runs across scheduler and cron. SQLite is supported only for local quick tests. |
| **LLM Judge** | Google Gemini (`google-genai`) + Groq fallback | Both support structured output. The deployment uses Groq by default. Configuring a second provider allows fallback during quota or validation errors. |
| **Google Sheets Auth** | Service Account (`gspread`) | A dedicated identity can read and edit just the shared demonstration Sheet without an interactive login. |
| **Signals** | ATS + GitHub + Hugging Face + HN Algolia | Four independent, keyless public APIs specifically relevant to AI builders and institutional data holders — zero paid enrichment APIs needed. |
| **Dashboard UI** | Vanilla JS + CSS served by FastAPI | Zero Node build chain in the Docker image, instant cold loads, and strict DOM-only rendering (`textContent`, never `innerHTML`) so scraped web text cannot trigger XSS. |

### What I Would Change Next
1. **Separate Browser Worker Queue**: Move Playwright execution onto a dedicated worker (e.g., Celery/Arq/Redis or serverless browser runner) so the web API runs in <128 MB RAM while heavy Chromium jobs scale independently.
2. **Alembic Migrations**: Replace startup `Base.metadata.create_all` with versioned Alembic migrations for safe production schema evolution.
3. **Structured Observability**: Add OpenTelemetry traces, Prometheus metrics (per-signal latency/error rates, LLM token cost), and Slack/email alerting when a company flips from `MODERATE_FIT` to `STRONG_FIT`.
4. **Richer Domain Signals**: Add public SEC/regulatory filings, arXiv paper authorship lookup (keyless API), and `robots.txt`/`llms.txt` crawling to deepen technical due diligence.
5. **Human-in-the-Loop Feedback**: Let Founder's Office reviewers mark verdicts `Agree / Disagree` in the dashboard or Sheet to build an internal golden eval set for calibrating prompts and confidence thresholds (very meta for LH2 AI Labs).

---

## Run locally

Copy `.env.example` to `.env` if it does not already exist. On Windows use `Copy-Item .env.example .env` for a new setup. Keep all credentials out of Git. Supply a free-plan `GROQ_API_KEY` for on-demand analyses. Alternatively configure Gemini or an OpenAI-compatible endpoint. Use an unbilled project and check the provider's quota settings before running batches.

```bash
docker compose -p lh2intel up -d --build --wait
docker compose -p lh2intel ps
docker compose -p lh2intel exec app python -m app.cli status
```

The [dashboard](http://127.0.0.1:8018) and [API reference](http://127.0.0.1:8018/docs) run on port 8018. Compose publishes PostgreSQL on loopback port 55432 and uses a named volume. The local database credentials in Compose are for that isolated service only. After changing `.env`, run `docker compose -p lh2intel up -d --force-recreate app`. Sheet row changes need no restart.

### Local Python and tests

Use Python 3.11. Activate the virtual environment with `.venv\Scripts\Activate.ps1` on Windows or `source .venv/bin/activate` on Linux or macOS.

```bash
python -m venv .venv
# Activate the environment here
python -m pip install -r requirements-dev.txt
python -m playwright install --only-shell chromium
python -m ruff check app tests scripts
python -m pytest -ra
python -m uvicorn app.api.main:app --host 127.0.0.1 --port 8018
```

Python defaults to a file-backed SQLite database under `data/`. For Linux hosts missing Chromium libraries add `--with-deps` to the Playwright installation. The automated tests use a temporary database, in-memory worksheet fixtures and real Chromium for local pages. They do not require live accounts. Run an actual analysis with `python -m app.cli analyze --name "Hugging Face" --url https://huggingface.co`.

## Run the sample CSV locally

Set `LOCAL_DEMO_CSV=true` with the Google Sheet ID and both credential settings empty. Compose persists the sample in the `demodata` volume at `/app/data/demo_companies.csv`. The first poll copies the bundled CSV. Later polls use the saved rows and results. Choose **Run Pipeline** and open **Demo rows** to inspect the data. The badge says **Local CSV demo**, and `/api/sheets/status` stays disconnected. This mode exercises the normal Chromium, API, LLM, persistence and scheduling logic without proving Google access.

Setting a Google Sheet ID or either credential setting disables the CSV mode. After configuring Google, recreate the app container and verify the live connection. No demo CSV contents are automatically uploaded to Google.

To use a local service account file with Docker, set `GOOGLE_SERVICE_ACCOUNT_FILE` to its absolute path on the host (use forward slashes on Windows). Leave `GOOGLE_SERVICE_ACCOUNT_JSON` empty. The optional Compose override binds only that file, read-only, into the app.

```bash
docker compose -p lh2intel -f docker-compose.yml -f docker-compose.key-file.yml up -d --build --wait
```

## Connect a demonstration Sheet

1. Enable the Google Sheets API in your Google Cloud project. Create a dedicated service account and keep its JSON key outside the repository.
2. Create a Google Sheet and import [the starter CSV](scripts/sample_sheet_companies.csv). Use a tab named `Sheet1` or configure the exact tab name in `GOOGLE_SHEET_WORKSHEET`. Set `GOOGLE_SHEET_ID` to the spreadsheet ID from its URL.
3. Share **only that Sheet** with the service account's `client_email` as Editor. Give the intended reviewers Editor access separately. Use public company information only. The Sheet link is hidden by default. Enable `EXPOSE_SHEET_URL` only for a public demo Sheet. This setting does not grant Google access.
4. For native Python, `GOOGLE_SERVICE_ACCOUNT_FILE` can point to the JSON key. For Docker without the key-file override or for hosting, set `GOOGLE_SERVICE_ACCOUNT_JSON` to the single-line base64 encoding of the JSON file. Base64 is sensitive just like the original. Never paste it into a ticket or README.
5. Check `GET /api/sheets/status` for `connected: true`. Add a new company with a website and wait for a poll, or choose **Run Pipeline**. Verify the original row contains the reasoning, citations, confidence, and follow-up. Inspect that company on the dashboard and compare its run ID to the Sheet.
6. Trigger a second run unchanged. Confirm the processed count is zero, then edit a note and verify a new verdict appears. Check **Pipeline Runs** for any errors.

## Deploy on free resources

1. Connect the private GitHub repository to Render and use [the Blueprint](render.yaml). It requests a free Docker web service and a free PostgreSQL database in Oregon. Check the plan before applying. [Free Render databases expire after 30 days](https://render.com/docs/free). For a longer deployment use a separate persistent free Postgres instance and set `DATABASE_URL` instead of the Blueprint database reference.
2. Set `GROQ_API_KEY`, `GOOGLE_SHEET_ID`, `GOOGLE_SERVICE_ACCOUNT_JSON` and a random `TRIGGER_API_KEY` as private environment variables. Match the tab name. The Blueprint runs a single worker, limits batches to eight and polls every 10 minutes while awake.
3. Verify `/api/health`, `/api/sheets/status` and one complete row. A health response verifies the database and reports configuration. It cannot prove live model access or Sheet edit permissions.
4. Set the repository Actions variable `APP_BASE_URL` to the HTTPS origin and the Actions secret `TRIGGER_API_KEY` to the same private value as the service. The [scheduled workflow](.github/workflows/pipeline-cron.yml) runs every 30 minutes on the default branch. Without an origin the job is skipped. It requires Google Sheets and a configured model, rejects demo CSV, retries busy responses and checks the authenticated run ID through completion. A partial run produces a warning. Check the synced count and the Sheet itself.
5. Render uses `REQUIRE_TRIGGER_KEY=true` for batch runs, uploads, direct analysis and refreshes. The separate public form accepts only a name and public website. It can append a row and consume model quota. The default limits are 10 submissions per IP and 20 across the worker per hour. These in-memory limits reset on restart. Set `DASHBOARD_SUBMISSIONS_ENABLED=false` alongside `REQUIRE_TRIGGER_KEY=true` for a read-only dashboard. Excel downloads only include dashboard results and citations.

The optional Space packager prepares an allowlisted runtime. Its publish path requires an externally reachable PostgreSQL URL and the same private trigger key as Actions. Avoid pointing deployments with separate databases at the same Sheet. They cannot coordinate their leases.

### Local verification

- `python -m pytest -ra` ignores local application settings and uses temporary SQLite files, synthetic workbooks and mocked service boundaries. `tests/test_end_to_end.py` advances a real scheduler job, renders a loopback JavaScript site in Chromium, mocks Google authorization and HTTP providers, reopens the DB, and checks authenticated repair. `tests/test_run_lease.py` advances the DB clock and accelerates heartbeats to exercise expiry, cancellation and competing writers.
- [CI](.github/workflows/ci.yml) checks every push and pull requests to main. The image job runs `scripts/smoke_postgres.py` through stdin against a disposable, initially empty PostgreSQL database. It verifies duplicate handling, persistence, a blocked site and a no-op second poll. The script creates tables and synthetic rows. Never point it at a shared database.
- Live benchmarks and deployment scripts are separate from pytest. They can load local settings and make external calls. Offline tests cannot establish live account permissions or real-world verdict accuracy.

### Checks before a live demo

- Run `python -m app.cli status` in the same environment as the app. Check the source, profile, database and configured providers. A local CSV can exercise the pipeline while the Sheets connection is absent.
- For the live demonstration, use PostgreSQL and the LH2 profile. The dashboard should show **Sheet connected**. It reads the Sheet header to check access and caches that result in the browser for two minutes. Click **Refresh** to check again. A 403 can mean the Sheet has not been shared with the exact service account or the Sheets API is disabled.
- To prove edit access, add a new public company to the dedicated demo Sheet. Check that the same row receives a verdict, compare its run ID with the dashboard, and run again without edits. Expect no new judgment for that row. Clear just its evidence cell and check that the next poll restores it without a model call.
- Check the separate scheduled workflow on GitHub and match its run ID with the dashboard. A passing push check alone cannot establish that scheduling works.

### Operational limits

Chromium visits public pages and stops at challenges. A page can block automation or return a partial snapshot. Public account names may be ambiguous, and platform activity is a lead for review. Run untrusted browsing in an isolated environment with network egress controls. The free host can sleep and cold starts can delay scheduled work.

## Demonstration guide

See [the four-minute walkthrough](DEMO.md) for a live run, failure recovery checks, and a submission checklist.

## API Reference (Highlights)

| Method & Path | Purpose |
|---|---|
| `GET /` | Interactive Founder's Office web dashboard |
| `GET /docs` | Interactive OpenAPI / Swagger UI |
| `GET /api/health` | DB connectivity, browser package, provider configuration and scheduler state |
| `GET /api/stats` | KPI rollups, fit counts, avg confidence, active run |
| `GET /api/rubric` | Structured LH2 fit thesis & confidence cap table |
| `GET /api/companies` | Filterable list (`?fit_call=`, `?fit_track=`, `?q=`) |
| `POST /api/companies/submit` | Submit `name` and `website_url` for a targeted Sheet run. Returns HTTP 202 with the run ID, status URL and canonical key. |
| `GET /api/export.xlsx` | Download the filtered dashboard or select one result with `?company_id=`. |
| `GET /api/companies/{id}` | Full dossier: verdict, evidence, grounding adjustments, raw signals |
| `POST /api/companies/analyze` | Analyze one company. Unchanged input returns the matching saved decision and original run ID unless `force=true`. |
| `POST /api/companies/{id}/refresh` | Re-run enrichment & judgment for an existing company |
| `POST /api/runs/trigger` | Queue a full Sheet → DB → Judge → Sheet run (`202` + `run_id`) |
| `GET /api/runs` & `GET /api/runs/{id}` | Pipeline run history & audit metrics |
| `GET /api/sheets/status` | Authenticated header read. A verdict write proves edit permission. |
| `POST /api/companies/upload` | Optional multipart CSV or XLSX import. Re-upload for the next batch. Sheet inputs take precedence. |
