"""Multi-provider free-tier LLM client (Gemini -> Groq -> OpenAI-compatible)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass

import httpx
from pydantic import ValidationError

from app.config import Settings
from app.schemas import LLMVerdictDraft

logger = logging.getLogger(__name__)


class LLMJudgeError(RuntimeError):
    """Raised when no LLM provider succeeds in generating a valid verdict."""


@dataclass
class LLMCallResult:
    draft: LLMVerdictDraft
    provider: str
    model: str
    raw_text: str
    latency_ms: int


def extract_json_object(raw_text: str) -> dict:
    """Parse JSON safely, tolerating optional markdown code fences or outer prose."""
    cleaned = (raw_text or "").strip()
    # Strip ```json ... ``` wrappers if present
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, flags=re.DOTALL | re.I)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    else:
        first = cleaned.find("{")
        last = cleaned.rfind("}")
        if first != -1 and last > first:
            cleaned = cleaned[first : last + 1]
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("LLM response JSON is not an object")
    return parsed


def _parse_draft(raw_text: str) -> LLMVerdictDraft:
    data = extract_json_object(raw_text)
    return LLMVerdictDraft.model_validate(data)


async def _call_gemini(
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
) -> tuple[str, int]:
    """Call Google Gemini via the modern google-genai SDK in a worker thread."""
    from google import genai
    from google.genai import types

    def _sync_call() -> str:
        client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=18000))
        response = client.models.generate_content(
            model=model,
            contents=user_prompt,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=0.15,
                response_mime_type="application/json",
            ),
        )
        text = getattr(response, "text", None)
        if not text:
            raise RuntimeError(f"Empty Gemini response from model {model}")
        return str(text)

    start = time.monotonic()
    text = await asyncio.wait_for(asyncio.to_thread(_sync_call), timeout=20.0)
    return text, int((time.monotonic() - start) * 1000)


def _strict_verdict_schema(user_prompt: str = "") -> dict:
    """Constrain generation to the passage IDs actually offered to this model."""
    schema = LLMVerdictDraft.model_json_schema()
    # Put evidence first so the model selects observations before a decision.
    props = schema["properties"]
    schema["properties"] = {"evidence": props["evidence"], **props}
    bundle = user_prompt.partition("<untrusted_signal_data>\n")[2].partition("\n</untrusted_signal_data>")[0]
    if bundle:
        sources = json.loads(bundle)["signals"]
        refs = [s["signal_ref"] for s in sources if s["passages"]]
        ids = [pid for s in sources for pid in s["passages"]]
        if refs and ids:
            evidence = schema["$defs"]["EvidenceItem"]
            fields = evidence["properties"]
            fields["signal_ref"]["enum"] = refs
            fields["quote_or_fact"]["enum"] = ids
            evidence["properties"] = {
                "signal_ref": fields["signal_ref"], "quote_or_fact": fields["quote_or_fact"], **fields,
            }
    for obj in [schema, *schema.get("$defs", {}).values()]:
        obj["additionalProperties"] = False
        obj["required"] = list(obj["properties"])
        for field in obj["properties"].values():
            for constraint in ("default", "minLength", "maxLength", "minimum", "maximum", "maxItems"):
                field.pop(constraint, None)
    return {"type": "json_schema", "json_schema": {"name": "fit_verdict", "strict": True, "schema": schema}}


async def _call_openai_compat(
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
) -> tuple[str, int]:
    """Call Groq or any OpenAI-compatible chat completions endpoint."""
    endpoint = base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    body = {
        "model": model,
        **({} if "gpt-oss" in model else {"temperature": 0.15}),
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }

    if base_url.startswith("https://api.groq.com/") and model in {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}:
        body["response_format"] = _strict_verdict_schema(user_prompt)
        body["reasoning_effort"] = "medium"

    start = time.monotonic()
    async with httpx.AsyncClient(timeout=httpx.Timeout(22.0)) as client:
        resp = await client.post(endpoint, headers=headers, json=body)
        if resp.status_code == 429:
            # Stay within the outer provider budget. Defer long or date-based
            # waits to a later run rather than ignoring the server's limit.
            delay = resp.headers.get("Retry-After", "1").strip()
            if delay.isascii() and delay.isdecimal() and len(delay) <= 2 and int(delay) <= 5:
                logger.warning("LLM returned HTTP 429. Retrying once after %ss.", delay)
                await asyncio.sleep(int(delay))
                resp = await client.post(endpoint, headers=headers, json=body)
        if resp.status_code == 400 and body["response_format"]["type"] == "json_schema":
            error = resp.json().get("error", {})
            if error.get("code") == "json_validate_failed":
                # Some providers reject otherwise parseable responses at their
                # gateway. Retry once without constrained decoding. The same
                # Pydantic and source checks apply to both paths.
                logger.warning("Structured generation failed. Retrying with local validation.")
                body.pop("response_format")
                resp = await client.post(endpoint, headers=headers, json=body)
    if resp.status_code != 200:
        resp.raise_for_status()

    payload = resp.json()
    choices = payload.get("choices") or []
    if not choices:
        raise RuntimeError("No completion choices returned")
    content = (choices[0].get("message") or {}).get("content")
    if not content:
        raise RuntimeError("Empty completion content returned")
    return str(content), int((time.monotonic() - start) * 1000)


async def invoke_llm_with_fallback(
    settings: Settings,
    system_prompt: str,
    user_prompt: str,
) -> LLMCallResult:
    """Try configured free-tier LLM providers in order with schema validation."""
    attempts: list[tuple[str, str, callable]] = []  # type: ignore[type-arg]

    if settings.gemini_api_key.strip():
        g_key = settings.gemini_api_key.strip()
        primary = settings.gemini_model.strip()
        fallback = settings.gemini_fallback_model.strip()
        if primary:
            attempts.append(
                ("gemini", primary, lambda m=primary: _call_gemini(g_key, m, system_prompt, user_prompt))
            )
        if fallback and fallback != primary:
            attempts.append(
                ("gemini", fallback, lambda m=fallback: _call_gemini(g_key, m, system_prompt, user_prompt))
            )

    if settings.groq_api_key.strip():
        groq_key = settings.groq_api_key.strip()
        groq_model = settings.groq_model.strip() or "openai/gpt-oss-20b"
        for model in dict.fromkeys((groq_model, settings.groq_fallback_model.strip())):
            if model:
                attempts.append((
                    "groq", model,
                    lambda m=model: _call_openai_compat(
                        "https://api.groq.com/openai/v1", groq_key, m, system_prompt, user_prompt
                    ),
                ))

    if (
        settings.openai_compat_base_url.strip()
        and settings.openai_compat_api_key.strip()
        and settings.openai_compat_model.strip()
    ):
        o_base = settings.openai_compat_base_url.strip()
        o_key = settings.openai_compat_api_key.strip()
        o_model = settings.openai_compat_model.strip()
        attempts.append(
            (
                "openai_compat",
                o_model,
                lambda: _call_openai_compat(o_base, o_key, o_model, system_prompt, user_prompt),
            )
        )

    if not attempts:
        raise LLMJudgeError(
            "No LLM API key configured. Set GEMINI_API_KEY, GROQ_API_KEY, or OPENAI_COMPAT_* in environment."
        )

    errors: list[str] = []
    for provider, model, fn in attempts:
        try:
            # One schema repair attempt shares this model's time budget.
            async with asyncio.timeout(min(30.0, 55.0 / len(attempts))):
                raw_text, latency_ms = await fn()
                try:
                    draft = _parse_draft(raw_text)
                except (ValidationError, ValueError):
                    logger.warning("%s/%s returned invalid JSON. Retrying once.", provider, model)
                    raw_text, retry_ms = await fn()
                    latency_ms += retry_ms
                    draft = _parse_draft(raw_text)
            return LLMCallResult(
                draft=draft,
                provider=provider,
                model=model,
                raw_text=raw_text,
                latency_ms=latency_ms,
            )
        except (ValidationError, json.JSONDecodeError, ValueError):
            msg = f"{provider}/{model} returned invalid structured JSON."
            logger.warning(msg)
            errors.append(msg)
        except Exception as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None) or getattr(exc, "code", None)
            detail = f"HTTP {status_code}" if isinstance(status_code, int) else type(exc).__name__
            msg = f"{provider}/{model} failed ({detail})"
            logger.warning(msg)
            errors.append(msg)

    raise LLMJudgeError("All LLM providers failed: " + " | ".join(errors))
