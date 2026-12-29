"""Budgeted Fli transport and bounded cash search policy."""
from __future__ import annotations

from collections import Counter
from datetime import timezone
from email.utils import parsedate_to_datetime
from json import JSONDecodeError
import sqlite3
import math
import random
import re
import time
from urllib.parse import urlsplit


class Failure(Exception):
    def __init__(self, category, status=None, after=0, shape=None):
        super().__init__(category)
        self.category, self.status, self.after, self.shape = category, status, after, shape


def retry_seconds(value):
    if not value:
        return 0
    try:
        seconds = float(value)
        return seconds if math.isfinite(seconds) and seconds > 0 else 0
    except (TypeError, ValueError):
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            return max(0, when.timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            return 0


def classify(exc, response=None, shape=None):
    if isinstance(exc, Failure):
        return exc
    # Fli wraps curl_cffi exceptions. The response (including Retry-After)
    # may only be available on the original error. Never log the URL/body.
    status = None
    cause = exc
    for _ in range(6):
        if cause is None:
            break
        if getattr(cause, "response", None) is not None:
            response = cause.response
        status = status or getattr(cause, "status_code", None)
        cause = cause.__cause__ or cause.__context__
    status = status or getattr(response, "status_code", None)
    headers = getattr(response, "headers", {}) or {}
    after = retry_seconds(headers.get("Retry-After") or headers.get("retry-after"))
    message = str(exc).lower()
    if not status:
        match = re.search(r"\bhttp(?: error)?[: ]+(\d{3})\b", message)
        if match:
            status = int(match[1])
    name = type(exc).__name__
    if status == 429 or "rate limit" in message or "too many requests" in message:
        category = "rate_limit"
    elif status in (401, 403, 407, 451) or any(s in message for s in (
            "access denied", "forbidden", "captcha", "bot check", "unauthorized")):
        category = "access_denied"
    elif status in (408, 425) or (status and status >= 500):
        category = "upstream"
    elif status and 400 <= status < 500:
        category = "invalid_request"
    elif name == "SearchCertificateError":
        category = "certificate"
    elif name == "SearchParseError" or "response shape changed" in message or isinstance(
            exc, (IndexError, JSONDecodeError)):
        category = "malformed_response"
    elif isinstance(exc, OSError) or name in ("SearchTimeoutError", "SearchConnectionError"):
        category = "network"
    elif isinstance(exc, ValueError):
        category = "invalid_request"
    else:
        category = "unexpected_" + name
    return Failure(category, status, after, shape)


def validate_payload(inner, status=200, after=0):
    """Require at least one explicit row array before accepting empty results."""
    def describe(value):
        return f"list[{len(value)}]" if isinstance(value, list) else type(value).__name__

    shape = [describe(inner)]
    if isinstance(inner, list):
        shape.extend(describe(x) for x in inner[:4])
        if len(inner) >= 4:
            buckets = [x for x in inner[2:4] if x is not None]
            if buckets and all(isinstance(x, list) and x and isinstance(x[0], list)
                               and all(isinstance(row, list) and row for row in x[0])
                               for x in buckets):
                return shape
    raise Failure("malformed_response", status, after, shape)


class BudgetedClient:
    """Adapter specific to flights 0.11.1. Never change global Fli settings."""
    def __init__(self, client):
        self.client = client
        self.get_once = getattr(type(client).get, "__wrapped__", None)
        if self.get_once is None:
            raise RuntimeError("Unexpected Fli transport. Install flights==0.11.1.")
        self.before_retry = None
        self.clear()

    def clear(self):
        self.shape = self.response = self.pending = None

    def __getattr__(self, name):
        # Expose the original client's session hooks to Fli's fetch_payload.
        return getattr(self.client, name)

    def get(self, url, **kwargs):
        from fli.search._tfs import extract_payload, _blocked_page_reason
        if self.pending is not None:
            if self.before_retry is None:
                raise self.pending
            self.before_retry(self.pending)
            self.clear()
        # Skip only Tenacity's decorator. Keep Fli's limiter, TLS and timeout.
        response = self.get_once(self.client, url, **kwargs)
        self.response = response
        status = response.status_code
        after = retry_seconds(response.headers.get("Retry-After"))
        reason = _blocked_page_reason(response)
        target = urlsplit(str(response.url))
        if reason == "unsupported":
            raise Failure("unsupported_client", status, after)
        if (target.path.startswith("/sorry")
                or (target.hostname or "").startswith(("consent.", "accounts."))):
            raise Failure("access_denied", status, after)

        payload = extract_payload(response.text)
        if payload is None:
            # Fli owns missing-page recovery. Its next GET must still fit
            # the same group retry limit and scan budget as an outer retry.
            category = {"verification": "verification",
                        "error_response": "upstream_envelope"}.get(reason, "malformed_response")
            self.pending = Failure(category, status, after)
            if after:
                raise self.pending
        else:
            self.shape = validate_payload(payload, status, after)
        return response


TRANSIENT = {"network", "upstream", "malformed_response", "upstream_envelope"}
STOP = {"verification", "unsupported_client", "rate_limit", "access_denied", "certificate"}


class CashScan:
    def __init__(self, provider, calls, log, retries=2, base=5, cap=60, only=None):
        self.provider, self.calls, self.log = provider, calls, log
        self.retries, self.base, self.cap, self.only = retries, base, cap, only
        self.stop = None
        self.streak = 0
        self.counts = Counter()
        self.errors = []
        self.attempt = 0
        if hasattr(provider, "set_retry_handler"):
            provider.set_retry_handler(self.native_retry)
        db = calls.cache.db
        db.execute("CREATE TABLE IF NOT EXISTS cash_pause (id INTEGER PRIMARY KEY, until REAL)")
        row = db.execute("SELECT until FROM cash_pause WHERE id=1").fetchone()
        if row and row[0] > time.time():
            self.stop = "retry_after"
            log(f"Cash requests paused for another {math.ceil(row[0]-time.time())}s")

    def record(self, query, failure, decision, delay=0):
        self.counts[failure.category] += 1
        event = dict(group=query, attempt=self.attempt, category=failure.category,
                     http_status=failure.status, shape=failure.shape, decision=decision,
                     retry_after=failure.after, delay=round(delay, 2))
        self.errors.append(event)
        self.log(f"Cash {query['origin']}-{query['destination']} {query['date']} "
                 f"{query['cabin']} stops={query['stops']} attempt={self.attempt} "
                 f"{failure.category} HTTP={failure.status or '-'} shape={failure.shape} "
                 f"{decision} delay={delay:.2f}s Retry-After={failure.after}s")

    def native_retry(self, failure):
        if (self.attempt > self.retries or self.calls.new_calls >= self.calls.max_new
                or self.calls.cancelled):
            raise failure
        self.record(self.query, failure, "fli_retry")
        self.calls.reserve()
        self.attempt += 1
        self.counts["retried"] += 1

    def lookup(self, group, query):
        self.query = query
        self.attempt = 0
        try:
            return self._lookup(group, query)
        except KeyboardInterrupt:
            self.stop = "interrupted"
            self.record(query, Failure("interrupted"), "stop")
            return self.skip()

    def skip(self):
        self.counts["deferred"] += 1
        return None, self.stop or "not_selected"

    def _lookup(self, group, query):
        calls = self.calls
        key = calls.cache.key(calls.namespace, query)
        hit = calls.cache.get(key)
        if hit is not None and isinstance(hit[0], list):
            calls.hits += 1
            return hit
        if calls.cancelled:
            self.stop = "interrupted"
        if self.stop or (self.only is not None and group not in self.only):
            return self.skip()
        if hasattr(self.provider, "validate"):
            try:
                self.provider.validate(group)
            except Failure as error:
                self.record(query, error, "skip")
                self.counts["permanent"] += 1
                return None, error.category
        if calls.new_calls >= calls.max_new:
            self.stop = "cash_budget_exhausted"
            return self.skip()

        def search():
            self.attempt += 1
            self.counts["retried" if self.attempt > 1 else "attempted"] += 1
            rows = self.provider.search(group)
            if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
                raise Failure("malformed_response")
            return rows

        while True:
            try:
                result = calls.fetch(key, search)
                self.streak = 0
                return result
            except Exception as exc:
                if calls.cancelled and self.attempt == 0:
                    self.stop = "interrupted"
                    return self.skip()
                if isinstance(exc, sqlite3.Error):
                    raise
                error = classify(exc)
            if error.after:
                db = calls.cache.db
                db.execute("INSERT OR REPLACE INTO cash_pause VALUES(1,?)",
                           (time.time() + error.after,))
                db.commit()
            category = error.category
            transient = category in TRANSIENT
            if category in STOP:
                self.stop = category
            elif transient:
                if self.attempt > self.retries:
                    self.streak += 1
                if self.streak >= 5:
                    self.stop = "sustained_failures"
            elif category == "invalid_request":
                if error.after:
                    self.stop = "retry_after"
                self.counts["permanent"] += 1
                self.record(query, error, "skip")
                return None, category
            else:
                self.stop = "unexpected_error"
            if error.after and (error.after > self.cap or self.attempt > self.retries):
                self.stop = self.stop or "retry_after"
            if calls.cancelled:
                self.stop = "interrupted"
            if not self.stop and calls.new_calls >= calls.max_new:
                self.stop = "cash_budget_exhausted"
            if self.stop or self.attempt > self.retries:
                self.record(query, error, "stop" if self.stop else "defer")
                self.counts["deferred"] += 1
                return None, "cash_search_failed"
            ceiling = min(self.cap, self.base * 2 ** (self.attempt - 1))
            delay = max(error.after, random.uniform(ceiling / 2, ceiling))
            self.record(query, error, "retry", delay)
            time.sleep(delay)
