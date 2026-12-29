"""Qualification, fault recovery and provenance regressions."""

import asyncio

import httpx
import pytest
from sqlalchemy import select

from app.db import session_scope
from app.enrichers.ats_hiring import _board_identity
from app.enrichers.base import CompanyContext, SignalResult
from app.enrichers.runner import _run_with_timeout
from app.judge import engine, providers
from app.judge.rubric import B2B_PROMPT_VERSION, build_user_prompt
from app.judge.verifier import unsupported_scale_claims, verify_and_calibrate_verdict
from app.models import Company, Verdict
from app.pipeline.orchestrator import run_pipeline
from app.schemas import EvidenceItem, LLMVerdictDraft
from app.sheets.client import GoogleSheetsClient
from tests.test_pipeline_orchestrator import _fake_signals, _make_fake_judge
from tests.test_sheets_sync import FakeWorksheet


def draft(count=1):
    return LLMVerdictDraft(
        fit_call="STRONG_FIT",
        confidence=90,
        reasoning="Software and integrations are actively maintained.",
        evidence=[
            EvidenceItem(
                signal_ref=f"SIG-{i}",
                claim="Source confirms product activity",
                quote_or_fact=f"SIG-{i}.1",
            )
            for i in range(1, count + 1)
        ],
        follow_up_question="Which product workflows would benefit from automation?",
    )


@pytest.mark.parametrize(
    "text",
    [
        "The company has hundreds of thousands of employees.",
        "It employs 250,000 workers.",
        "This is a Fortune 500 company.",
        "It has over 1,000 staff.",
        "Its headcount is well below 1,000.",
        "It is a large enterprise.",
    ],
)
def test_scale_requires_its_own_citation(text):
    quote = EvidenceItem(
        claim="The board is hiring", signal_ref="SIG-2", quote_or_fact="1,000 vacancies"
    )
    assert unsupported_scale_claims(text, [quote])
    assert not unsupported_scale_claims(text, [quote.model_copy(update={"quote_or_fact": text})])


def test_claim_cannot_borrow_a_number_from_other_signals(test_settings):
    signals = _fake_signals(
        CompanyContext("x", "North", "https://north.test", "north.test"), test_settings
    )
    raw = draft(2)
    raw.evidence[0].claim = "They employ 15,000 people."
    checked = verify_and_calibrate_verdict(
        raw, signals, llm_provider="stub", llm_model="test", latency_ms=1
    )
    assert checked.fit_call == "INSUFFICIENT_DATA"
    assert checked.confidence <= 35
    assert "15,000" not in checked.model_dump_json()


def test_exact_board_identity():
    assert _board_identity("https://jobs.ashbyhq.com/Example/open-position") == ("ashby", "example")
    assert _board_identity("https://jobs.lever.co/example-plus") != ("lever", "example")
    assert _board_identity("https://jobs.lever.co/example") != ("ashby", "example")
    assert _board_identity("https://unrelated.test/jobs.lever.co/example") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("revised_count", [1, 2])
async def test_review_single_source_once_without_counting_unused_signals(
    test_settings, monkeypatch, revised_count
):
    settings = test_settings.model_copy(update={"fit_profile": "b2b"})
    ctx = CompanyContext("x", "North", "https://north.test", "north.test")
    signals = _fake_signals(ctx, settings)
    signals.append(
        SignalResult(
            "SIG-3",
            "github_public",
            "http",
            "ok",
            None,
            "private guess",
            {"matched_by": "slug_guess"},
        )
    )
    assert "private guess" not in build_user_prompt(ctx, signals)
    calls = []

    async def fake(cfg, system, prompt):
        assert "private guess" not in prompt
        calls.append(system)
        result = draft(1 if len(calls) == 1 else revised_count)
        return providers.LLMCallResult(result, "test", "model", result.model_dump_json(), 2)

    monkeypatch.setattr(engine, "invoke_llm_with_fallback", fake)
    checked = await engine.judge_company(ctx, signals, settings)
    assert len(calls) == 2 and "another confirmed signal" in calls[1]
    assert checked.fit_call == ("STRONG_FIT" if revised_count == 2 else "INSUFFICIENT_DATA")
    assert len(checked.evidence) == revised_count


@pytest.mark.asyncio
@pytest.mark.parametrize("codes", [[429, 200], [429, 429]])
async def test_provider_429_is_bounded(test_settings, monkeypatch, caplog, codes):
    seen = []
    real = httpx.AsyncClient

    def reply(req):
        seen.append(req.url.path)
        return httpx.Response(
            codes[len(seen) - 1],
            headers={"Retry-After": "0"},
            json={"choices": [{"message": {"content": draft().model_dump_json()}}]},
        )

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(reply), **kw)
    )
    cfg = test_settings.model_copy(update={"groq_api_key": "test-only", "groq_fallback_model": ""})
    if codes[-1] == 200:
        result = await providers.invoke_llm_with_fallback(cfg, "system", "prompt")
        assert result.draft.fit_call == "STRONG_FIT"
    else:
        with pytest.raises(providers.LLMJudgeError):
            await providers.invoke_llm_with_fallback(cfg, "system", "prompt")
    assert len(seen) == 2 and "429" in caplog.text and "test-only" not in caplog.text


@pytest.mark.asyncio
async def test_bad_json_retries_then_switches_model(test_settings, monkeypatch):
    models = []

    async def fake(base, key, model, system, prompt):
        models.append(model)
        return ("bad json" if model == "primary" else draft().model_dump_json(), 1)

    monkeypatch.setattr(providers, "_call_openai_compat", fake)
    cfg = test_settings.model_copy(
        update={"groq_api_key": "fake", "groq_model": "primary", "groq_fallback_model": "secondary"}
    )
    result = await providers.invoke_llm_with_fallback(cfg, "system", "prompt")
    assert models == ["primary", "primary", "secondary"] and result.model == "secondary"


@pytest.mark.asyncio
async def test_bad_inputs_cannot_overwrite_domain_or_create_records(test_settings):
    cfg = test_settings.model_copy(update={"fit_profile": "b2b"})
    ws = FakeWorksheet(
        [
            ["Name", "Website"],
            ["North", "north.test"],
            ["South", "north.test"],
            ["  NORTH ltd ", "www.north.test/"],
            ["North", ""],
            ["Wrong", "bad-url"],
        ]
    )
    client = GoogleSheetsClient(cfg, worksheet=ws)

    async def enrich(ctx, settings):
        return _fake_signals(ctx, settings)

    fake, calls = _make_fake_judge()

    async def judge(ctx, signals, settings):
        return (await fake(ctx, signals, settings)).model_copy(
            update={"prompt_version": B2B_PROMPT_VERSION}
        )

    async def run():
        return await run_pipeline(cfg, sheets_client=client, enrich_fn=enrich, judge_fn=judge)

    await run()
    assert [row[2] for row in ws.grid[1:]] == [
        "DONE",
        "MISMATCH",
        "DUPLICATE",
        "MISSING",
        "INVALID",
    ]
    assert (await run())["sheet_rows_updated"] == 0
    ws.grid[1], ws.grid[2] = ws.grid[2], ws.grid[1]
    await run()
    assert ws.grid[1][2] == "MISMATCH" and calls == ["North"]
    with session_scope() as session:
        assert session.scalars(select(Company)).one().name == "North"


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [1, 3])
async def test_browser_timeout_and_retryable_write_no_duplicates(
    test_settings, monkeypatch, caplog, failures
):
    ws = FakeWorksheet([["Name", "Website"], ["Slow", "slow.test"], ["Next", "next.test"]])
    client = GoogleSheetsClient(test_settings, worksheet=ws)
    original = ws.batch_update
    attempts = []
    delays = []

    def write(*args, **kwargs):
        attempts.append(1)
        if len(attempts) <= failures:
            raise RuntimeError("503 temporarily unavailable")
        return original(*args, **kwargs)

    monkeypatch.setattr(ws, "batch_update", write)
    from types import SimpleNamespace

    from app.sheets import client as sheet_module

    monkeypatch.setattr(sheet_module, "time", SimpleNamespace(sleep=delays.append))
    judge, calls = _make_fake_judge()

    async def enrich(ctx, settings):
        signals = _fake_signals(ctx, settings)
        if ctx.name == "Slow":
            signals[0] = await _run_with_timeout(
                "SIG-1", "playwright_site", "playwright_chromium", lambda: asyncio.sleep(1), 0.01
            )
            assert signals[0].status == "error" and "Timeout" in signals[0].error_message
        return signals

    async def run():
        return await run_pipeline(
            test_settings, sheets_client=client, enrich_fn=enrich, judge_fn=judge
        )

    first = await run()
    assert len(attempts) == min(failures + 1, 3) and "Retrying" in caplog.text
    assert delays == [1.0, 2.0][:failures]
    if failures == 3:
        assert first["status"] == "partial_failure" and first["error_summary"]
        assert (await run())["sheet_rows_updated"] == 2
    assert sorted(calls) == ["Next", "Slow"] and all(row[2] == "DONE" for row in ws.grid[1:])
    with session_scope() as session:
        assert len(session.scalars(select(Company)).all()) == 2
        assert len(session.scalars(select(Verdict)).all()) == 2
