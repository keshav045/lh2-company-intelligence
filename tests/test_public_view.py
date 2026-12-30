"""Public Space is readable without giving visitors write access."""

from app.db import session_scope
from app.models import Company, PipelineRun
from tests.test_api import _seed_company


def test_locked_view_protects_inputs_and_mutations(client, test_settings):
    test_settings.require_trigger_key = True
    cid = _seed_company()
    with session_scope() as session:
        c = session.get(Company, cid)
        c.notes = c.last_error = "private-marker"
        run = session.get(PipelineRun, "run-seed-1")
        run.error_summary = "private-marker"
        run.metadata_json = {"filename": "private-marker"}
    for path in ["companies", f"companies/{cid}", "stats", "runs", "runs/run-seed-1"]:
        response = client.get("/api/" + path)
        assert response.status_code == 200
        assert "private-marker" not in response.text
    assert not client.get("/api/companies?q=private-marker").json()
    assert client.get(f"/api/companies/{cid}").json()["signals"][0]["data_json"] == {}
    assert client.post("/api/runs/trigger", json={}).status_code == 401
    assert client.post("/api/companies/analyze", json={"name": "Example"}).status_code == 401
    assert client.post(f"/api/companies/{cid}/refresh").status_code == 401
    assert client.post("/api/companies/upload", files={"file": ("list.csv", b"Company Name")}).status_code == 401
