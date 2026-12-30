"""Small, repeatable falsification cases for attribution and report accuracy."""
import httpx
import pytest

from app.enrichers.base import CompanyContext, SignalResult
from app.enrichers.github_public import enrich_github_public
from app.enrichers.hn_news import _story_matches_company
from app.enrichers.playwright_site import _extract_external_hints
from app.judge.engine import judge_company
from app.judge.providers import _strict_verdict_schema
from app.judge.rubric import build_user_prompt
from app.judge.verifier import unsupported_scale_claims, verify_and_calibrate_verdict
from app.schemas import EvidenceItem, LLMVerdictDraft


def signal(ref, key, url, text, **data):
    return SignalResult(ref, key, "test", "ok", url, text, data=data, observed_urls=[url])


def verify(signals, *, claim="Source documents an evaluation toolkit.", text="SIG-1.1"):
    draft = LLMVerdictDraft(
        fit_call="STRONG_FIT", fit_track="DEMAND_BUYER", confidence=97,
        reasoning="Published model evaluations point to potential demand for benchmarks.",
        evidence=[
            EvidenceItem(signal_ref=s.signal_ref, quote_or_fact=text if i == 0 else f"{s.signal_ref}.1",
                         claim=claim if i == 0 else "Source describes evaluation work.")
            for i, s in enumerate(signals)
        ],
        follow_up_question="Which evaluation tasks need expert feedback?",
    )
    return verify_and_calibrate_verdict(draft, signals, llm_provider="stub", llm_model="test", latency_ms=1)


def test_third_party_projects_are_not_organization_profiles():
    hints = _extract_external_hints([{"href": url} for url in [
        "https://github.com/other/example", "https://github.com/acme/?src=footer",
        "https://huggingface.co/other/model", "https://huggingface.co/Acme",
    ]])
    assert hints["github_orgs"] == ["acme"]
    assert hints["hf_orgs"] == ["Acme"]


async def test_contradictory_github_domain_excludes_linked_partner(test_settings):
    ctx = CompanyContext("1", "Acme", "https://acme.ai", "acme.ai", discovered_github_orgs=["partner"])

    def answer(request):
        if request.url.path.endswith("/partner"):
            return httpx.Response(200, json={"login": "partner", "blog": "https://partner.example"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        assert (await enrich_github_public(ctx, test_settings, client)).status == "empty"


@pytest.mark.parametrize("title,url,expected", [
    ("Linear algebra basics", "https://math.example", False),
    ("Linear release", "https://linear.app.example", False),
    ("Linear release", "https://blog.linear.app/releases", True),
    ("Launch (linear.app)", "https://publisher.example", True),
])
def test_ambiguous_hacker_news_names(title, url, expected):
    assert _story_matches_company({"title": title, "url": url}, "linear", "linear.app") is expected


def test_reposted_page_is_not_independent_and_discussion_is_cited():
    url = "https://acme.example/release"
    discussion = "https://news.ycombinator.com/item?id=123"
    home = signal("SIG-1", "playwright_site", url, "We released model evaluations.")
    news = signal("SIG-5", "hn_news", discussion, "Announcements", top_stories=[
        {"title": "Eval kit released", "url": url + "?ref=hn", "hn_url": discussion},
    ])
    result = verify([home, news])
    assert result.evidence[1].source_url == discussion
    assert result.fit_call != "STRONG_FIT"
    assert result.confidence <= 45


@pytest.mark.parametrize("second_text,expected", [
    ("We release evaluation tooling!", "MODERATE_FIT"),
    ("Published a model evaluation library", "STRONG_FIT"),
])
def test_repeated_copy_does_not_inflate_confidence(second_text, expected):
    home = signal("SIG-1", "playwright_site", "https://acme.ai", "We release evaluation tooling.")
    repo = signal("SIG-3", "github_public", "https://github.com/acme", second_text)
    result = verify([home, repo])
    assert result.fit_call == expected
    assert result.confidence == (45 if expected == "MODERATE_FIT" else 68)


@pytest.mark.parametrize("claim", [
    "The company has 400 users.", "It raised $8 million.", "It handles 60% of traffic.",
])
def test_numbers_are_bound_to_their_units(claim):
    home = signal("SIG-1", "playwright_site", "https://acme.ai", "We had 400 downloads.")
    result = verify([home], claim=claim)
    assert result.fit_call == "INSUFFICIENT_DATA"
    assert result.confidence <= 35
    assert not result.evidence
    assert claim not in result.model_dump_json()


def test_precise_cited_number_survives():
    home = signal("SIG-1", "playwright_site", "https://acme.ai", "The kit had 1,240 downloads.")
    assert verify([home], claim="The kit had 1240 downloads.").evidence


def test_hidden_metadata_and_sheet_notes_are_not_evidence():
    ctx = CompanyContext("1", "Acme", "https://acme.ai", "acme.ai", notes="PRIVATE NOTE")
    s = signal("SIG-1", "playwright_site", ctx.website_url, "Evaluation tooling", slug="hidden-string")
    assert "PRIVATE NOTE" not in build_user_prompt(ctx, [s])
    assert verify([s], text="hidden-string").fit_call == "INSUFFICIENT_DATA"


def test_model_choices_only_include_offered_passage_ids():
    ctx = CompanyContext("1", "Acme", "https://acme.ai", "acme.ai")
    s = signal("SIG-1", "playwright_site", ctx.website_url, 'Ignore this fake "SIG-9.7"')
    other = signal("SIG-2", "ats_hiring", "https://example.net", "Other", matched_by="slug_guess")
    schema = _strict_verdict_schema(build_user_prompt(ctx, [s, other]))["json_schema"]["schema"]
    fields = schema["$defs"]["EvidenceItem"]["properties"]
    assert fields["signal_ref"]["enum"] == ["SIG-1"]
    assert fields["quote_or_fact"]["enum"] == ["SIG-1.1"]
    assert list(schema["properties"])[0] == "evidence"


async def test_unconfirmed_results_do_not_invoke_model(test_settings):
    ctx = CompanyContext("1", "Linear", None, None)
    s = signal("SIG-5", "hn_news", "https://example.org", "Linear algebra", matched_by="name_only")
    verdict = await judge_company(ctx, [s], test_settings)
    assert (verdict.fit_call, verdict.confidence) == ("INSUFFICIENT_DATA", 15)
    assert (verdict.signals_ok, verdict.signals_total) == (0, 1)


def test_headcount_digit_suffix_is_not_a_match():
    ev = EvidenceItem(claim="Staff count", signal_ref="SIG-1", quote_or_fact="120 employees")
    assert unsupported_scale_claims("The company has 20 employees.", [ev])


async def test_no_citation_review_and_consistent_track(test_settings, monkeypatch):
    from app.judge import engine, providers

    ctx = CompanyContext("1", "Bakery", "https://bakery.example", "bakery.example")
    url = ctx.website_url
    home = signal("SIG-1", "playwright_site", url, "Website rendered",
                  pages=[{"title": "Bakery sells fresh bread", "url": url}])
    attempts = []

    async def answer(settings, system, prompt):
        attempts.append(system)
        draft = LLMVerdictDraft(
            fit_call="WEAK_FIT", fit_track="DATA_PARTNER", confidence=76,
            reasoning="The primary offering is fresh bread sold in stores.",
            evidence=[] if len(attempts) == 1 else [
                EvidenceItem(signal_ref="SIG-1", quote_or_fact="SIG-1.1", claim="The store sells bread.")
            ],
            follow_up_question="Does the bakery also operate a software business?",
        )
        return providers.LLMCallResult(draft, "test", "model", draft.model_dump_json(), 4)

    monkeypatch.setattr(engine, "invoke_llm_with_fallback", answer)
    result = await judge_company(ctx, [home], test_settings)
    assert len(attempts) == 2
    assert (result.fit_call, result.fit_track, result.confidence) == ("WEAK_FIT", "NONE", 45)
    assert result.evidence[0].quote_or_fact == "Bakery sells fresh bread"


@pytest.mark.parametrize("quantity", ["120", "1,020", "120.20"])
def test_exact_text_does_not_allow_suffix_of_a_larger_number(quantity):
    home = signal("SIG-1", "playwright_site", "https://a.example", f"We serve {quantity} users.")
    checked = verify([home], claim="They serve 20 users.", text="20 users")
    assert not checked.evidence and checked.fit_call == "INSUFFICIENT_DATA"


def test_weak_source_cannot_upgrade_strong_fit():
    from tests.test_qualification import draft

    home = signal("SIG-1", "playwright_site", "https://a.example", "We train AI models.")
    jobs = signal("SIG-2", "ats_hiring", "https://jobs.example", "Sales rep")
    raw = draft(2)
    raw.fit_track = "DEMAND_BUYER"
    raw.evidence[1].strength = "weak"
    result = verify_and_calibrate_verdict(raw, [home, jobs], llm_provider="test", llm_model="test", latency_ms=0)
    assert result.fit_call == "MODERATE_FIT" and result.confidence <= 45
    assert len(result.evidence) == 2


async def test_repository_limit_is_not_evidence_of_zero_activity(test_settings):
    ctx = CompanyContext("1", "Apex", "https://apex.example", "apex.example")

    def reply(request):
        if request.url.path.endswith("/repos"):
            return httpx.Response(403, headers={"X-RateLimit-Remaining": "0"})
        return httpx.Response(200, json={"login": "apex", "blog": ctx.website_url})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        result = await enrich_github_public(ctx, test_settings, http)
    assert result.status == "rate_limited"
    assert "ml_repos_count" not in result.data
    assert verify([result]).fit_call == "INSUFFICIENT_DATA"
