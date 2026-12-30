"""Prepare the public runtime only. Add --publish to create a new Hugging Face Space."""

import argparse
import base64
import json
import re
import tempfile
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
CARD = """---
title: LH2 Company Intelligence
emoji: 📊
colorFrom: blue
colorTo: indigo
sdk: docker
app_port: 8000
short_description: Explore company fit, supporting evidence, and pipeline activity
---

# LH2 Company Intelligence

Open **Companies** and select a company to inspect the evidence behind its assessment.
Use **Fit Rubric** to see the evaluation criteria and **Pipeline Runs** to check sync status.

The pipeline reads the configured Google Sheet, checks public websites with Chromium,
collects external signals, and verifies model citations before writing results back.
Confidence reflects evidence quality. It does not measure prediction accuracy.

The public dashboard is view-only. The owner manages inputs through Google Sheets.
The scheduler checks on startup and every ten minutes while the Space is awake.
A separate PostgreSQL database preserves decisions and run history across restarts.

## Configuration for a separate deployment

Use Space secrets for DATABASE_URL, GOOGLE_SHEET_ID, GOOGLE_SHEET_WORKSHEET,
GOOGLE_SERVICE_ACCOUNT_JSON (base64), GROQ_API_KEY and TRIGGER_API_KEY.
Set REQUIRE_TRIGGER_KEY=true, EXPOSE_SHEET_URL=false, LOCAL_DEMO_CSV=false,
SCHEDULER_ENABLED=true and SCHEDULER_RUN_ON_START=true.
Only use public company information. Keep confidential material out of the input sheet.
"""


def package(destination: Path) -> list[str]:
    names = [
        ".dockerignore", "requirements.txt", "Dockerfile", "scripts/sample_sheet_companies.csv",
        "app/templates/index.html", "app/static/app.js", "app/static/styles.css",
    ]
    names.extend(sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "app").rglob("*.py")))
    for name in names:
        src = ROOT / name
        if not src.resolve().is_relative_to(ROOT) or src.is_symlink():
            raise ValueError("Unexpected linked source")
        data = src.read_bytes()
        if re.search(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|gsk_[A-Za-z0-9]{25,}|hf_[A-Za-z0-9]{24,}", data):
            raise ValueError("Check sensitive content in " + name)
        out = destination / name
        out.parent.mkdir(exist_ok=True, parents=True)
        out.write_bytes(data)
    (destination / "README.md").write_text(CARD, encoding="utf-8")
    return names + ["README.md"]


def deploy(folder: Path, names: list[str]) -> None:
    from huggingface_hub import HfApi, get_token

    if not get_token():
        raise SystemExit("Sign in using hf auth login, then retry.")
    api = HfApi(endpoint="https://huggingface.co", token=True)
    owner = api.whoami()["name"]
    repo = owner + "/lh2-company-intelligence"
    if api.repo_exists(repo_id=repo, repo_type="space"):
        raise SystemExit("Space already exists. No changes made.")
    cfg = dotenv_values(ROOT / ".env", interpolate=False)
    account = cfg.get("GOOGLE_SERVICE_ACCOUNT_JSON") or ""
    if not account:
        account = (ROOT / cfg["GOOGLE_SERVICE_ACCOUNT_FILE"]).read_text(encoding="utf-8-sig")
    if not account.lstrip().startswith("{"):
        account = base64.b64decode(account).decode()
    info = json.loads(account)
    if info.get("type") != "service_account" or not info.get("private_key"):
        raise ValueError("Google service account missing")
    database = (cfg.get("DATABASE_URL") or "").strip()
    if not database.startswith(("postgres://", "postgresql://", "postgresql+psycopg://")):
        raise ValueError("Provide a persistent PostgreSQL database for hosting.")
    private = {
        "DATABASE_URL": database,
        "GOOGLE_SERVICE_ACCOUNT_JSON": base64.b64encode(account.encode()).decode(),
        "GOOGLE_SHEET_ID": cfg["GOOGLE_SHEET_ID"],
        "GOOGLE_SHEET_WORKSHEET": cfg.get("GOOGLE_SHEET_WORKSHEET") or "Sheet1",
        "GROQ_API_KEY": cfg["GROQ_API_KEY"],
        "TRIGGER_API_KEY": cfg.get("TRIGGER_API_KEY"),
    }
    if not all(private.values()):
        raise ValueError("Missing required secret")
    for name in names:
        data = (folder / name).read_text(encoding="utf-8")
        if any(s in data for s in [*private.values(), info["client_email"], info["private_key"]] if len(s) > 12):
            raise ValueError("Deployment contains private data")
    public = {
        "APP_ENV": "production", "PORT": "8000", "REQUIRE_TRIGGER_KEY": "true",
        "EXPOSE_SHEET_URL": "false", "LOCAL_DEMO_CSV": "false", "LOG_LEVEL": "WARNING",
        "SCHEDULER_ENABLED": "true", "SCHEDULER_INTERVAL_MINUTES": "10",
        "SCHEDULER_RUN_ON_START": "true", "GROQ_MODEL": cfg.get("GROQ_MODEL") or "openai/gpt-oss-20b",
        "MAX_COMPANIES_PER_RUN": "8", "FIT_PROFILE": "lh2",
    }
    api.create_repo(
        repo_id=repo, repo_type="space", space_sdk="docker", private=False, exist_ok=False,
        space_secrets=[dict(key=k, value=v) for k, v in private.items()],
        space_variables=[dict(key=k, value=v) for k, v in public.items()],
    )
    print("Created https://huggingface.co/spaces/" + repo, flush=True)
    api.upload_folder(
        repo_id=repo, repo_type="space", folder_path=folder, allow_patterns=names,
        commit_message="Deploy LH2 company intelligence dashboard and scheduled Sheet pipeline",
    )
    print("Uploaded", len(names), "runtime files. Check the build and verify Sheet sync.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        files = package(folder)
        print("Prepared", len(files), "public files.")
        if args.publish:
            try:
                deploy(folder, files)
            except Exception as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                raise SystemExit(f"Deployment stopped: {type(exc).__name__}, HTTP {status or 'n/a'}") from None


if __name__ == "__main__":
    main()
