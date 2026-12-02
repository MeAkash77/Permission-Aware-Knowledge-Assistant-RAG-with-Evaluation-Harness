"""Rolling API chat and Groq attempt quotas, local to one process."""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from . import config

logger = logging.getLogger(__name__)
WINDOW_SECONDS = 60
PROMPT_OVERHEAD = 512


class RateLimitExceeded(RuntimeError):
    def __init__(self, reason: str, retry_after_seconds: int | None = None):
        self.reason = reason
        self.retry_after_seconds = retry_after_seconds
        logger.warning("chat_rate_limited reason=%s retry_after_seconds=%s", reason, retry_after_seconds)
        super().__init__(reason)

    def payload(self) -> dict:
        message = {
            "session_requests": "You’ve sent too many requests.",
            "request_too_large": "This question exceeds the demo’s token budget. Narrow your question and try again.",
        }.get(self.reason, "The demo is busy.")
        result = {"error": "rate_limited", "reason": self.reason, "message": message,
                  "outcome": "error", "completed": False, "answered": False}
        if self.retry_after_seconds is not None:
            result["retry_after_seconds"] = self.retry_after_seconds
        return result


@dataclass(eq=False)
class Attempt:
    started: float
    estimated: int
    budget: ChatBudget
    tokens: int

    def finish(self, reported: int | None = None, *, rejected: bool = False) -> None:
        with self.budget.lock:
            if rejected:
                self.tokens = 0
            elif reported is not None:
                self.tokens = reported
        accounting = "rejected" if rejected else "estimated" if reported is None else "reported"
        logger.info("groq_attempt_usage accounting=%s estimated_tokens=%d reported_tokens=%s charged_tokens=%d",
                    accounting, self.estimated, reported, self.tokens)


class ChatBudget:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests: deque[tuple[float, str | None]] = deque()
        self.attempts: deque[Attempt] = deque()

    def admit(self, session_key: str | None) -> None:
        with self.lock:
            now = time.monotonic()
            cutoff = now - WINDOW_SECONDS
            while self.requests and self.requests[0][0] <= cutoff:
                self.requests.popleft()

            shared_limit = config.API_REQUESTS_PER_MINUTE
            shared = self.requests[-shared_limit][0] if len(self.requests) >= shared_limit else None
            session = None
            if session_key is not None:
                session_limit = config.API_DEMO_SESSION_REQUESTS_PER_MINUTE
                matching = [started for started, key in self.requests if key == session_key]
                if len(matching) >= session_limit:
                    session = matching[-session_limit]
            if session is not None and (shared is None or session > shared):
                raise RateLimitExceeded("session_requests", math.ceil(session - cutoff))
            if shared is not None:
                raise RateLimitExceeded("shared_requests", math.ceil(shared - cutoff))
            self.requests.append((now, session_key))

    def reserve(self, estimated: int) -> Attempt:
        limit = config.API_TOKENS_PER_MINUTE
        if estimated > limit:
            raise RateLimitExceeded("request_too_large")
        with self.lock:
            now = time.monotonic()
            cutoff = now - WINDOW_SECONDS
            while self.attempts and self.attempts[0].started <= cutoff:
                self.attempts.popleft()

            needed = sum(attempt.tokens for attempt in self.attempts) + estimated - limit
            if needed > 0:
                for attempt in self.attempts:
                    needed -= attempt.tokens
                    if needed <= 0:
                        raise RateLimitExceeded("shared_tokens", math.ceil(attempt.started - cutoff))

            attempt = Attempt(now, estimated, self, estimated)
            self.attempts.append(attempt)
            return attempt


_current_budget: ContextVar[ChatBudget | None] = ContextVar("chat_budget", default=None)


@contextmanager
def use_budget(budget: ChatBudget):
    token = _current_budget.set(budget)
    try:
        yield
    finally:
        _current_budget.reset(token)


def estimate_tokens(payload: dict) -> int:
    prompt = [payload["messages"]]
    if "response_format" in payload:
        prompt.append(payload["response_format"])
    input_bytes = sum(len(json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                          .encode("utf-8", errors="backslashreplace")) for value in prompt)
    return input_bytes + PROMPT_OVERHEAD + payload["max_tokens"]


def reserve_attempt(payload: dict) -> Attempt | None:
    budget = _current_budget.get()
    return budget.reserve(estimate_tokens(payload)) if budget is not None else None
