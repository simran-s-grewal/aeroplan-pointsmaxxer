"""Cache one public Fli search per group and record individual failures."""
from __future__ import annotations

from collections import Counter
from datetime import timezone
from email.utils import parsedate_to_datetime
from json import JSONDecodeError
import sqlite3
import math
import re
import time


class Failure(Exception):
    def __init__(self, category, status=None, after=0):
        super().__init__(category)
        self.category, self.status, self.after = category, status, after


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


def classify(exc):
    response = None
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
    return Failure(category, status, after)


class CashScan:
    def __init__(self, provider, calls, log, only=None):
        self.provider, self.calls, self.log = provider, calls, log
        self.only = only
        self.stop = None
        self.counts = Counter()
        self.errors = []

    def record(self, query, failure, decision):
        self.counts[failure.category] += 1
        self.errors.append(dict(group=query, category=failure.category,
                                http_status=failure.status, decision=decision,
                                retry_after=failure.after))
        self.log(f"Cash {query['origin']}-{query['destination']} {query['date']} "
                 f"{query['cabin']} stops={query['stops']} {failure.category} "
                 f"HTTP={failure.status or '-'} {decision}")

    def lookup(self, group, query):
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
            self.counts["attempted"] += 1
            rows = self.provider.search(group)
            if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
                raise Failure("malformed_response")
            return rows

        try:
            return calls.fetch(key, search)
        except sqlite3.Error:
            raise
        except Exception as exc:
            if calls.cancelled:
                self.stop = "interrupted"
                return self.skip()
            self.record(query, classify(exc), "defer")
            self.counts["deferred"] += 1
            return None, "cash_search_failed"
