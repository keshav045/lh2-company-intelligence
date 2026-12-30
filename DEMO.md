# Four-minute walkthrough

Use the live Google Sheet for the final recording. A **Local CSV demo** badge means the Google connection is still missing. Rehearse with the CSV, then check `/api/sheets/status` and confirm a fresh Google row receives a verdict before recording. Keep the terminal, environment settings, and personal browser tabs out of the recording.

| Time | On screen | Talking points |
|---|---|---|
| 0:00–0:25 | Dashboard and fit rubric | Introduce yourself. Explain why model teams might need evaluation tasks and why domain specialists might supply valuable data. Use the rubric to distinguish strong fit from weak evidence. |
| 0:25–0:55 | Google Sheet | Add a company whose domain is absent from the Sheet. Type the name, website and one short public note. Let the scheduled poll start the run. Begin just before a poll. In protected mode the dashboard is read-only. For an on-demand example, trigger the authenticated workflow off screen and show the resulting run ID. |
| 0:55–1:30 | Architecture diagram and Pipeline Runs | Explain how the service account reads the Sheet, the lease prevents overlap, Chromium renders public pages, and four APIs add hiring, repository, model and community signals. Show the source and run ID. |
| 1:30–2:25 | Inspect a completed company | Open SIG-1 and one independent signal. Compare an original passage with the corresponding evidence. Explain why the signals suggest a fit and what the follow-up question tests. Show how the confidence cap reflects the sources actually cited. |
| 2:25–3:10 | Sheet and database-backed dashboard | Find the new verdict in the original row. Match its short run ID to the run in the dashboard. Show the unreachable site and duplicate markers. Show an unchanged poll and check that no companies need fresh analysis. |
| 3:10–3:45 | GitHub Actions | Show a passing push check and the separate scheduled workflow. Open a completed scheduled run and match the run ID to the dashboard. If the scheduled event has yet to run, describe the configuration accurately. |
| 3:45–4:00 | Dashboard | Explain one limitation, such as ambiguous account names, and one improvement, such as a dedicated browser worker. |

## Before sharing

- Verify the public URL from a separate browser. A temporary tunnel depends on the host machine, Docker, and the tunnel staying online.
- Confirm the intended reviewers have edit access to the demo Sheet and access to the private repository. Keep the repository private unless you decide to change its visibility.
- Check that the recording runs for 3–5 minutes, includes a live row change and contains no credentials.
- Provide four links covering the app, editable Sheet, Git repository and video.
