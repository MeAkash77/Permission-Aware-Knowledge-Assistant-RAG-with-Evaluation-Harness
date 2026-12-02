"""Groq chat completion client (buffered and streaming).

A single call may be attempted on several keys: `groq_keys` decides which
failures justify moving to the next key and which must not. The number of
attempts is bounded by the pool size plus the configured retry budget, so a
persistent outage fails fast instead of cycling.
"""
from __future__ import annotations

import json
import logging
import time

import requests

from . import config, groq_keys, rate_limit
from .deadline import check_deadline, record_retry, remaining_timeout
from .http_deadline import provider_deadline, session

logger = logging.getLogger(__name__)
HTTP = session()
# These HTTP statuses reject the request before inference. Other failures may
# arrive after Groq has used tokens, including some structured-output errors.
PRE_INFERENCE_REJECTIONS = {401, 402, 403, 404, 413, 429}
PRE_INFERENCE_ERROR_CODES = {"context_length_exceeded", "model_decommissioned", "model_not_found"}


class LLMError(RuntimeError):
    """Answer generation failed. The message is safe to log, not to return."""


def _headers(key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }


def _payload(messages: list[dict], max_tokens: int | None = None,
             temperature: float | None = None,
             response_format: dict | None = None) -> dict:
    payload = {
        "model": config.GROQ_MODEL,
        "messages": messages,
        "temperature": (config.GROQ_TEMPERATURE if temperature is None
                        else temperature),
        "max_tokens": max_tokens or config.GROQ_MAX_TOKENS,
    }
    if config.GROQ_REASONING_EFFORT:
        payload["reasoning_effort"] = config.GROQ_REASONING_EFFORT
    if response_format:
        payload["response_format"] = response_format
    return payload


def _fail(message: object) -> LLMError:
    return LLMError(groq_keys.pool().redact(message))


def _token_count(value) -> bool:
    return type(value) is int and value >= 0


def _provider_usage(body: dict) -> dict:
    extended = body.get("x_groq")
    for usage in (body.get("usage"), extended.get("usage") if isinstance(extended, dict) else None):
        if not isinstance(usage, dict):
            continue
        prompt = usage.get("prompt_tokens")
        completion = usage.get("completion_tokens")
        total = usage.get("total_tokens")
        if not _token_count(total) and _token_count(prompt) and _token_count(completion):
            total = prompt + completion
        if _token_count(total):
            return {"total_tokens": total, "prompt_tokens": prompt if _token_count(prompt) else None,
                    "completion_tokens": completion if _token_count(completion) else None}
    return {}


def _post(payload: dict, stream: bool):
    """POST to Groq, rotating keys only for key-specific failures.

    Returns the successful response and its reservation for reconciliation
    when the response body is read.
    """
    keys = groq_keys.pool()
    exhausted: set[str] = set()
    transient_retries = 0
    max_key_attempts = max(1, keys.size)
    credentials = None
    last_failure = ""

    for _ in range(max_key_attempts + config.GROQ_MAX_RETRIES + 1):
        if credentials is None:
            try:
                credentials = keys.acquire(exclude=exhausted)
            except groq_keys.NoAvailableKeyError as exc:
                raise _fail(f"{exc} {last_failure}".strip()) from exc
        label, key = credentials

        timeout = remaining_timeout(config.GROQ_TIMEOUT_S)
        reservation = rate_limit.reserve_attempt(payload)
        try:
            response = HTTP.post(
                config.GROQ_API_URL,
                headers=_headers(key),
                json=payload,
                timeout=timeout,
                stream=stream,
            )
        except requests.RequestException as exc:
            if reservation is not None:
                reservation.finish()
            check_deadline()
            if transient_retries < config.GROQ_MAX_RETRIES:
                record_retry("generation")
                time.sleep(remaining_timeout(2 ** transient_retries))
                transient_retries += 1
                continue
            raise _fail(f"Groq request failed: {exc}") from exc
        except BaseException:
            if reservation is not None:
                reservation.finish()
            raise
        if response.status_code == 200:
            keys.report_success(label)
            return response, reservation

        rejected = response.status_code in PRE_INFERENCE_REJECTIONS
        usage = {}
        try:
            check_deadline()
            raw = response.text
            if reservation is not None and not rejected and raw.lstrip().startswith("{"):
                try:
                    error_payload = json.loads(raw)
                except ValueError:
                    error_payload = {}
                usage = _provider_usage(error_payload)
                error = error_payload.get("error")
                code = error.get("code") if isinstance(error, dict) else None
                rejected = isinstance(code, str) and code in PRE_INFERENCE_ERROR_CODES
            body = keys.redact(raw[:2000])
            kind = groq_keys.classify_status(response.status_code, body)
            cooldown = (groq_keys.cooldown_seconds(getattr(response, "headers", {}), body)
                        if kind == groq_keys.RATE_LIMIT else None)
        finally:
            if reservation is not None:
                reservation.finish(usage.get("total_tokens"), rejected=rejected and not usage)
            response.close()

        if kind in (groq_keys.RATE_LIMIT, groq_keys.INVALID_KEY):
            keys.report_failure(label, kind, retry_after_s=cooldown)
            exhausted.add(label)
            credentials = None
            quota_hint = (" Daily token quota can be shared by keys in the same Groq organization. "
                          "Wait for the provider's reset; rotation cannot increase a shared quota."
                          if "tokens per day" in body.lower() or "(tpd)" in body.lower() else "")
            last_failure = f"Groq API error {response.status_code}: {body[:300]}{quota_hint}"
            if len(exhausted) < keys.size:
                record_retry("generation")
                continue
            raise _fail(
                f"Groq API error {response.status_code} on every key: {body[:300]}{quota_hint}")
        if kind == groq_keys.TRANSIENT:
            if transient_retries < config.GROQ_MAX_RETRIES:
                record_retry("generation")
                time.sleep(remaining_timeout(2 ** transient_retries))
                transient_retries += 1
                continue
            raise _fail(f"Groq API error {response.status_code}: {body[:300]}")
        raise _fail(f"Groq API error {response.status_code}: {body[:300]}")

    raise LLMError("Groq request exceeded the attempt budget.")


def generate(messages: list[dict], max_tokens: int | None = None,
             temperature: float | None = None,
             response_format: dict | None = None) -> tuple[str, dict]:
    with provider_deadline(config.GROQ_TIMEOUT_S):
        return _generate(messages, max_tokens, temperature, response_format)


def _generate(messages: list[dict], max_tokens: int | None = None,
              temperature: float | None = None,
              response_format: dict | None = None) -> tuple[str, dict]:
    """Return (answer_text, usage). Raises LLMError on failure."""
    payload = _payload(messages, max_tokens, temperature, response_format)
    last_error: Exception | None = None

    for attempt in range(config.GROQ_MAX_RETRIES + 1):
        response, reservation = _post(payload, stream=False)
        usage = {}
        try:
            body = response.json()
            if not isinstance(body, dict):
                raise LLMError("Groq returned a malformed response")
            usage = _provider_usage(body)
            check_deadline()
            choices = body.get("choices") or []
            if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
                raise LLMError("Groq response must contain exactly one valid choice")
            choice = choices[0]
            message = choice.get("message")
            if not isinstance(message, dict):
                raise LLMError("Groq response is missing its message")
            text = message.get("content")
            provider_refusal = message.get("refusal")
            if (not isinstance(text, str) or not text.strip()) and isinstance(provider_refusal, str):
                text = provider_refusal
            if not isinstance(text, str) or not text.strip():
                raise LLMError("Groq returned an empty answer")
            finish_reason = choice.get("finish_reason")
            if finish_reason not in ("stop", "length"):
                raise LLMError("Groq response has no valid terminal finish reason")
            check_deadline()
            return text.strip(), {
                "model": body.get("model", config.GROQ_MODEL),
                **usage,
                "finish_reason": finish_reason,
                "outcome": "partial" if finish_reason == "length" else "complete",
                "provider_refusal": bool(provider_refusal),
            }
        except (LLMError, ValueError, TypeError, AttributeError) as exc:
            last_error = exc
            # A malformed provider payload is not a transient failure. Do not
            # burn quota by repeating a permanent response error.
            break
        finally:
            if reservation is not None:
                reservation.finish(usage.get("total_tokens"))
            response.close()

    logger.error("Groq generation failed after retries: %s",
                 groq_keys.pool().redact(last_error))
    raise _fail(last_error)


def stream(messages: list[dict]):
    with provider_deadline(config.GROQ_TIMEOUT_S):
        return (yield from _stream(messages))


def _stream(messages: list[dict]):
    """Yield answer text deltas as Groq produces them.

    Retries only while nothing has been emitted yet; once the caller has seen
    part of an answer, restarting would duplicate text, so the error surfaces.
    """
    payload = _payload(messages)
    payload["stream"] = True
    last_error: Exception | None = None

    for attempt in range(config.GROQ_MAX_RETRIES + 1):
        emitted = False
        reservation = None
        usage = {}
        try:
            response, reservation = _post(payload, stream=True)
            finish_reason = None
            saw_done = False
            provider_refusal = False
            with response:
                check_deadline()
                # requests falls back to ISO-8859-1 for text/* without an
                # explicit charset, which mangles non-ASCII answer text.
                response.encoding = "utf-8"
                for raw in response.iter_lines(decode_unicode=True):
                    check_deadline()
                    if not raw or not raw.startswith("data:"):
                        continue
                    data = raw[5:].strip()
                    if data == "[DONE]":
                        saw_done = True
                        break
                    try:
                        event = json.loads(data)
                    except ValueError:
                        raise LLMError("Groq stream contained malformed event data")
                    if not isinstance(event, dict):
                        raise LLMError("Groq stream event must be an object")
                    frame_usage = _provider_usage(event)
                    usage = frame_usage or usage
                    choices = event.get("choices") or []
                    if not choices:
                        # Provider usage-only frames are valid and carry no text.
                        if "usage" not in event and not frame_usage:
                            raise LLMError("Groq stream event is missing choices")
                        continue
                    if (not isinstance(choices, list) or len(choices) != 1
                            or not isinstance(choices[0], dict)):
                        raise LLMError("Groq stream choice is malformed")
                    choice = choices[0]
                    already_finished = finish_reason is not None
                    current_finish = choice.get("finish_reason")
                    if current_finish is not None:
                        if current_finish not in ("stop", "length") or finish_reason is not None:
                            raise LLMError("Groq stream has an invalid finish reason")
                        finish_reason = current_finish
                    delta_obj = choice.get("delta") or {}
                    if not isinstance(delta_obj, dict):
                        raise LLMError("Groq stream delta is malformed")
                    delta = delta_obj.get("content")
                    refusal = delta_obj.get("refusal")
                    if refusal is not None and not isinstance(refusal, str):
                        raise LLMError("Groq stream refusal must be text")
                    provider_refusal = provider_refusal or bool(refusal)
                    if not delta and refusal:
                        delta = refusal
                    if delta is not None and not isinstance(delta, str):
                        raise LLMError("Groq stream content must be text")
                    if already_finished and delta:
                        raise LLMError("Groq stream emitted content after completion")
                    if delta:
                        emitted = True
                        yield delta
                check_deadline()
                if not saw_done or finish_reason is None:
                    raise LLMError("Groq stream ended before a valid terminal state")
            return {"model": config.GROQ_MODEL,
                    **usage,
                    "finish_reason": finish_reason,
                    "outcome": "partial" if finish_reason == "length" else "complete",
                    "provider_refusal": provider_refusal}
        except (LLMError, requests.RequestException, ValueError) as exc:
            check_deadline()
            last_error = exc
            if (emitted or not isinstance(exc, requests.RequestException)
                    or attempt >= config.GROQ_MAX_RETRIES):
                break
        finally:
            if reservation is not None:
                reservation.finish(usage.get("total_tokens"))
        record_retry("generation")
        time.sleep(remaining_timeout(2 ** attempt))

    logger.error("Groq streaming failed: %s",
                 groq_keys.pool().redact(last_error))
    raise _fail(last_error)
