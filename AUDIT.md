# LH2 pipeline verification

The local implementation covers all eight engineering requirements. Public deployment and live integration checks remain open. This report describes the working tree, including the pre-existing dashboard, upload and public-view edits. No external deployment, account setup or sharing was performed.

| Requirement | Local evidence | Live evidence still needed |
|---|---|---|
| 1. Sheet input | In `tests/test_end_to_end.py`, two invocations of the same running APScheduler job picked up a new row and its duplicate. The test advanced the job time. | Add a row to the shared Google tab and observe a natural poll. |
| 2. Independent public sources | Real Chromium rendered a loopback JavaScript page, discovered its job board and stopped on a separate challenge fixture. The end-to-end test used a mocked Ashby response and three HTTP 429 responses. | Verify reachability and attribution on representative public companies. |
| 3. Database | Temporary SQLite files and a disposable PostgreSQL 16 container retained results after reopening. In PostgreSQL, two polls produced one company, one blocked signal and one synced insufficient-data verdict. The duplicate received its own marker. | Verify the hosted database survives an app redeploy and check its free-plan retention. |
| 4. Grounded fit | [README](README.md) defines buyer and partner tracks. A structured model fixture scored 97. The verifier recovered two source passages, capped confidence at 68 and preserved the follow-up. Tests also cover guessed accounts, repeated sources, weak evidence and unsupported figures. | Confirm model availability and quotas. Review whether the reasoning follows from the quotations. Citation checks alone cannot measure business accuracy. |
| 5. Authenticated write-back | Mocked the Google credential and authorization boundaries. Exercised the installed gspread batch writer with a mocked HTTP client. Tested raw cells, sorted rows, missing evidence, partial batches, force flags and an acknowledged write with missing DB confirmation. | Read the actual tab and confirm an Editor write to the correct row. A header read proves read access only. |
| 6. Scheduled and on-demand runs | Tested APScheduler, authenticated trigger and status polling, dashboard navigation, API analysis and refresh, file upload, CLI, filtering and recovery. The API restored a cleared evidence cell with no second model request. | Compare a live Sheet run ID with the API and dashboard. |
| 7. Container and hosting | Validated both Compose configurations. Built the source layers offline using cached `lh2intel-app:latest` and the project copy and launch instructions. Chromium 161.0.8219.4 executed JavaScript. Uvicorn on port 8123 served health, dashboard, JavaScript, runs and companies against isolated PostgreSQL. Checked Render configuration consistency and prepared 44 Space files in dry-run mode. | Remaining: hosting validation, public HTTPS URL and cold-start checks. The offline build reused the cached runtime. |
| 8. GitHub | Parsed the two workflows and checked all 10 shell blocks with Bash. Mocked cron rejected a missing key and an HTTP origin. A simulated busy response followed by authenticated acceptance and completion succeeded. | Run push CI and observe a scheduled event on the default branch. Confirm the actual run and synced row. |
On 2026-12-30, a clean `docker build --no-cache --pull` completed with downloaded dependencies. A subsequent cached build included the dashboard attribution notice. These are local builds, not deployment. The rebuilt image served health and dashboard HTTP 200 with networking and scheduler disabled; Chromium captured `about:blank`. The current local suite passed 138 tests.

## Grounding limitation

The `verified` status means deterministic attribution checks passed; it does not prove that the model's claim, strength or reasoning follows from the quoted text. Review those interpretations against the sources.

## Lease and recovery

- With a two-minute lease and a 240-second company timeout, the heartbeat runs every 40 seconds during long awaits. The tests advance the database clock by 180 seconds and shorten timer waits. Reads, enrichment, judgment and Sheet writes each retained exclusive ownership.
- `tests/test_run_lease.py` also covers replacement during judgment, loss before header creation, between retries and after a remote write, double cancellation, uploads and single-company analysis. The old owner cannot renew an expired lease, mark an unconfirmed write synced or release a successor's lease.
- Database changes check ownership in the same transaction. Sheet writes recheck ownership before dispatch. An in-flight external request cannot be withdrawn. Recovery compares every managed cell and the refresh flag before confirming or repairing the saved result. Concurrent human editing remains possible between a Sheet read and write. If a process is suspended past lease expiry, an already-dispatched request can complete after a successor begins: Sheets does not fence writes by lease token. Avoid independent writers and reconcile the managed fields after such a failure.

## Checks run

| Check | Result |
|---|---|
| Python 3.11.9, `python -m pytest -ra --durations=5` | 138 passed in 60.15 seconds, including 28 additional test cases over the isolated baseline |
| `python -m ruff check app tests scripts` | Passed |
| `python -m compileall -q app tests scripts` | Passed |
| `python -m pip check` | No broken requirements |
| `node --check app/static/app.js` and `git diff --check` | Passed |
| Docker Compose v5.8.1, base and key-file override | Both passed configuration validation in a separate directory without local environment files |
| Offline Docker context | Scratch COPY matched all 42 intended files and no extras; this was not a clean dependency-downloading Dockerfile build. |

## Submission dependencies

Use public demo data only. The hosted configuration protects POST endpoints and hides the Sheet link. The server and the scheduled workflow require a matching private trigger key. The workflow needs the HTTPS service origin in `APP_BASE_URL`. The [walkthrough](DEMO.md) covers the live app, editable Sheet, repository access and 3–5 minute recording. None of those external deliverables was published or verified here.
