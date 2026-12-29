#!/usr/bin/env python3
"""Aeroplan Pointsmaxxer — Find award flights, match the same flights to Fli fares, and rank CPP.

Run with Python 3.10+ after installing requirements.txt. No browser or API
keys are required. Public Seats.aero results are cached and nonstop only.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import csv
import json
import math
from pathlib import Path
import re
import signal
import sqlite3
import sys
import time
from typing import Any, Callable, Iterable

from cash_search import CashScan, Failure, BudgetedClient, classify
from aeroplan_pointsmaxxer_seats_aero import SeatsAeroClient, SeatsAeroError

CABINS = {
    "economy": "ECONOMY", "premium": "PREMIUM_ECONOMY",
    "business": "BUSINESS", "first": "FIRST",
}
CURRENCY = "CAD"
FLIGHT_RE = re.compile(r"([A-Z0-9]{2})\s*([0-9]{1,6})([A-Z]?)")
AIRPORT_RE = re.compile(r"[A-Z]{3}")
CASH_FIELDS = [
    "rank", "cpp", "origin", "destination", "flight_date", "cabin", "stops",
    "flight_numbers", "program", "award_points", "award_taxes_original",
    "award_tax_currency", "award_taxes_cad", "cash_fare_cad", "cash_savings_cad",
    "award_departs_at", "cash_departs_at", "award_arrives_at", "cash_arrives_at",
    "award_minutes_old", "award_retrieved_at", "cash_retrieved_at",
    "flight_ref", "cash_fare_source", "cash_currency",
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def money(value: Any) -> Decimal:
    """Convert numeric API values without silently accepting NaN or infinity."""
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid number: {value!r}") from exc
    if not result.is_finite():
        raise ValueError(f"Non-finite number: {value!r}")
    return result


def parse_tax(text: Any) -> tuple[Decimal, str]:
    """Require a currency and a single amount; never infer CAD from '$'."""
    if not isinstance(text, str):
        raise ValueError("Award taxes are missing or not formatted as money")
    text = text.strip()
    currencies = re.findall(r"(?<![A-Za-z])([A-Z]{3})(?![A-Za-z])", text.upper())
    if len(set(currencies)) != 1:
        raise ValueError(f"Tax currency is missing or ambiguous: {text!r}")
    currency = currencies[0]
    stripped = re.sub(r"(?<![A-Za-z])" + currency + r"(?![A-Za-z])", "", text.upper())
    stripped = stripped.replace("$", "").replace("€", "").replace("£", "").replace("¥", "")
    stripped = stripped.strip()
    if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?", stripped):
        raise ValueError(f"Cannot safely parse award taxes: {text!r}")
    return money(stripped.replace(",", "")), currency


def normalize_cabin(value: Any) -> str:
    s = str(getattr(value, "name", value) or "").lower().replace("-", "_").replace(" ", "_")
    if s in ("premium_economy", "premiumeco"):
        return "premium"
    if s in CABINS:
        return s
    raise ValueError(f"Unknown cabin: {value!r}")


def normalize_flight_number(number: str) -> str:
    match = FLIGHT_RE.fullmatch(number.upper().strip())
    if not match:
        raise ValueError(f"Invalid flight number: {number!r}")
    airline, digits, suffix = match.groups()
    return f"{airline}{int(digits)}{suffix}"


def flight_numbers(value: Any) -> tuple[str, ...]:
    """Accept explicit flight identifiers, never airline names or fuzzy matches."""
    if isinstance(value, (list, tuple)):
        return tuple(normalize_flight_number(str(v)) for v in value)
    if not isinstance(value, str):
        raise ValueError("Missing flight number")
    s = value.upper().strip()
    matches = list(FLIGHT_RE.finditer(s))
    leftover = FLIGHT_RE.sub("", s)
    if not matches or not re.fullmatch(r"[\s,;/|+\-]*", leftover):
        raise ValueError(f"Cannot parse flight numbers: {value!r}")
    return tuple(normalize_flight_number(m.group(0)) for m in matches)


def local_datetime(value: Any) -> datetime:
    # Both providers report departure time in the departure airport's local time.
    # Do not convert the date to UTC when comparing flights.
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        raise ValueError("Missing departure datetime")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def airport(value: Any) -> str:
    s = str(getattr(value, "name", value)).strip().upper()
    if not AIRPORT_RE.fullmatch(s):
        raise ValueError(f"Invalid IATA airport code: {value!r}")
    return s


@dataclass(frozen=True, order=True)
class GroupKey:
    origin: str
    destination: str
    flight_date: str
    cabin: str
    stops: int


@dataclass(frozen=True)
class MatchKey:
    group: GroupKey
    flight_numbers: tuple[str, ...]


def make_key(origin: Any, destination: Any, departure: Any, cabin: Any,
             stops: Any, numbers: Any) -> MatchKey:
    if isinstance(stops, bool):
        raise ValueError("Invalid stop count")
    stop_count = int(stops)
    if Decimal(str(stops)) != stop_count or stop_count < 0:
        raise ValueError("Missing or invalid stop count")
    identifiers = flight_numbers(numbers)
    if not identifiers or len(identifiers) != stop_count + 1:
        raise ValueError("Flight number count does not agree with stop count")
    return MatchKey(
        GroupKey(airport(origin), airport(destination), local_datetime(departure).date().isoformat(),
                 normalize_cabin(cabin), stop_count), identifiers,
    )


def award_key(row: dict[str, Any]) -> MatchKey:
    return make_key(row["origin"], row["destination"], row["departs_at"],
                    row["cabin"], row["stops"], row["flights"])


def cash_key(row: dict[str, Any]) -> MatchKey:
    return make_key(row["origin"], row["destination"], row["departs_at"],
                    row["cabin"], row["stops"], row["flight_numbers"])


class BudgetExceeded(RuntimeError):
    pass


class Cache:
    """Persistent, expiring response cache, shared by subsequent runs.

    Only successful API responses are cached. Re-run after a partial scan to
    process previously unqueried groups without paying for duplicate searches.
    """
    def __init__(self, path: Path, ttl_hours: float):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS responses ("
            "key TEXT PRIMARY KEY, fetched REAL NOT NULL, payload TEXT NOT NULL)"
        )
        self.ttl = ttl_hours * 3600
        self.db.commit()

    @staticmethod
    def key(namespace: str, arguments: dict[str, Any]) -> str:
        return json.dumps([namespace, arguments], sort_keys=True, separators=(",", ":"))

    def get(self, key: str) -> tuple[Any, str] | None:
        if self.ttl == 0:
            return None
        result = self.db.execute("SELECT fetched,payload FROM responses WHERE key=?", (key,)).fetchone()
        if not result or time.time() - result[0] > self.ttl:
            return None
        return json.loads(result[1]), datetime.fromtimestamp(result[0], timezone.utc).isoformat()

    def put(self, key: str, payload: Any) -> str:
        now = time.time()
        self.db.execute(
            "INSERT OR REPLACE INTO responses(key,fetched,payload) VALUES(?,?,?)",
            (key, now, json.dumps(payload, ensure_ascii=False, allow_nan=False)),
        )
        self.db.commit()
        return datetime.fromtimestamp(now, timezone.utc).isoformat()

    def close(self) -> None:
        self.db.close()


class CachedCall:
    def __init__(self, cache: Cache, namespace: str, max_new: int, delay: float = 0):
        self.cache, self.namespace, self.max_new, self.delay = cache, namespace, max_new, delay
        self.new_calls = self.hits = 0
        self.last_call = 0.0
        self.cancelled = False

    def run(self, arguments: dict[str, Any], function: Callable[[], Any]) -> tuple[Any, str]:
        if self.cancelled:
            raise BudgetExceeded("Scan interrupted")
        key = self.cache.key(self.namespace, arguments)
        hit = self.cache.get(key)
        if hit is not None:
            self.hits += 1
            return hit
        return self.fetch(key, function)

    def fetch(self, key: str, function: Callable[[], Any]) -> tuple[Any, str]:
        self.reserve()
        result = function()
        return result, self.cache.put(key, result)

    def reserve(self):
        if self.new_calls >= self.max_new:
            raise BudgetExceeded(f"{self.namespace} reached its limit of {self.max_new} new calls")
        wait = self.delay - (time.monotonic() - self.last_call)
        if wait > 0:
            time.sleep(wait)
        if self.cancelled:
            raise BudgetExceeded("Scan interrupted")
        self.new_calls += 1
        self.last_call = time.monotonic()


def pages(fetch: Callable[[dict[str, Any]], tuple[dict[str, Any], str]],
          arguments: dict[str, Any], item_key: str,
          page_size_key: str, page_size: int) -> Iterable[tuple[list[dict[str, Any]], str]]:
    offset = 0
    while True:
        page, stamp = fetch({**arguments, "offset": offset, page_size_key: page_size})
        if not isinstance(page, dict) or not isinstance(page.get(item_key), list):
            raise ValueError(f"Unexpected {item_key} response: {str(page)[:400]}")
        yield page[item_key], stamp
        if not isinstance(page.get("has_more"), bool):
            raise ValueError(f"Missing pagination status for {item_key}")
        if not page["has_more"]:
            return
        nxt = page.get("next_offset")
        if not isinstance(nxt, int) or nxt <= offset:
            raise ValueError(f"Invalid next offset for {item_key}: {nxt!r}")
        offset = nxt


def find_destinations(client: SeatsAeroClient, calls: CachedCall,
                      origin: str, programs: list[str]) -> list[str]:
    found: set[str] = set()
    for program in programs:
        def fetch(args: dict[str, Any]) -> tuple[dict[str, Any], str]:
            return calls.run({"tool": "list_routes", **args},
                             lambda: client.call("list_routes", args))
        for rows, _ in pages(fetch, {"origin": origin, "mileage_program": program},
                             "routes", "limit", 100):
            for row in rows:
                if row.get("origin_airport") == origin and row.get("destination_airport") != origin:
                    found.add(airport(row["destination_airport"]))
    return sorted(found)


def chunks(items: list[str], size: int) -> Iterable[list[str]]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


def fetch_awards(client: SeatsAeroClient, calls: CachedCall, origin: str,
                 destinations: list[str], start: str, end: str,
                 programs: list[str], cabin: str, max_points: int | None,
                 batch_size: int) -> tuple[list[dict[str, Any]], list[str], bool]:
    """Use the public MCP endpoint and all result pages; retain partial data."""
    results: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    errors: list[str] = []
    batches = list(chunks(destinations, batch_size))
    completed = True
    for i, batch in enumerate(batches, 1):
        filters: dict[str, Any] = {
            "origins": [origin], "destinations": batch,
            "start_date": start, "end_date": end,
            "programs": programs, "max_stops": 0, "min_seats": 1,
            "sort": "mileage_cost", "sort_direction": "asc",
        }
        if cabin != "all":
            filters["cabin"] = cabin
        if max_points is not None:
            filters["max_points"] = max_points

        def fetch(args: dict[str, Any]) -> tuple[dict[str, Any], str]:
            return calls.run({"tool": "get_flights", **args},
                             lambda: client.call("get_flights", args))
        try:
            for n, (rows, stamp) in enumerate(pages(fetch, filters, "flights", "max_results", 50), 1):
                for row in rows:
                    # A moving upstream result set can duplicate flights across pages.
                    identity = (row.get("flight_ref"), row.get("mileage_program"),
                                row.get("cabin"), row.get("miles_price"), row.get("taxes"))
                    if row.get("flight_ref") and identity in seen:
                        continue
                    if row.get("flight_ref"):
                        seen.add(identity)
                    results.append({**row, "award_retrieved_at": stamp})
                if n % 10 == 0:
                    log(f"Award batch {i}/{len(batches)}: page {n}, {len(results)} records so far")
            log(f"Award batch {i}/{len(batches)} complete, {len(results)} awards collected")
        except (SeatsAeroError, BudgetExceeded, ValueError, OSError) as exc:
            errors.append(f"Award batch {i}/{len(batches)}: {exc}")
            log(errors[-1])
            completed = False
            # Stop rather than continuing blindly through a rate limit or failure.
            break
    return results, errors, completed


def scan_awards_by_origin(
    client: SeatsAeroClient, calls: CachedCall, origins: list[str],
    requested_destinations: list[str] | None, start: str, end: str,
    programs: list[str], cabin: str, max_points: int | None, batch_size: int,
) -> tuple[list[dict[str, Any]], dict[str, list[str] | None], dict[str, dict[str, Any]], list[str], bool]:
    """Discover and search each origin independently under one call budget.

    An empty route list is a valid result for an airport/program combination.
    A missing list (None) means discovery was interrupted or not attempted.
    """
    awards: list[dict[str, Any]] = []
    routes: dict[str, list[str] | None] = {}
    coverage: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    stopped = False

    for origin in origins:
        if stopped:
            routes[origin] = None
            coverage[origin] = {
                "status": "not_scanned_after_award_error",
                "destination_count": None, "award_records": 0,
                "award_scan_complete": False,
            }
            continue

        try:
            log(f"Discovering all tracked {origin} routes for {', '.join(programs)}")
            tracked = find_destinations(client, calls, origin, programs)
            # Seats.aero's free flight tool rejects searches across an origin
            # with no tracked nonstop route. Even manual destination filters
            # must therefore be intersected with that origin's route list.
            if requested_destinations is None:
                destinations = tracked
                skipped_requested = []
            else:
                requested = {d for d in requested_destinations if d != origin}
                destinations = sorted(requested.intersection(tracked))
                skipped_requested = sorted(requested.difference(tracked))
            routes[origin] = destinations
        except (SeatsAeroError, BudgetExceeded, ValueError, OSError) as exc:
            message = f"{origin} route discovery: {exc}"
            log(message)
            errors.append(message)
            routes[origin] = None
            coverage[origin] = {
                "status": "route_discovery_failed", "destination_count": None,
                "award_records": 0, "award_scan_complete": False,
            }
            stopped = True
            continue

        if not destinations:
            log(f"{origin}: no applicable tracked or selected destinations; moving on")
            coverage[origin] = {
                "status": "no_tracked_routes" if not tracked else "no_applicable_destinations",
                "destination_count": 0, "award_records": 0,
                "skipped_untracked_destinations": skipped_requested,
                "award_scan_complete": True,
            }
            continue

        log(f"{origin}: searching {len(destinations)} destinations for {start} through {end} ({cabin})")
        rows, origin_errors, complete = fetch_awards(
            client, calls, origin, destinations, start, end, programs, cabin, max_points, batch_size,
        )
        # The selected origin is part of the requested search and identity join,
        # never inferred from a metro-area airport.
        valid_rows = [r for r in rows if r.get("origin") == origin and r.get("destination") in destinations]
        if len(valid_rows) != len(rows):
            origin_errors.append(f"Discarded {len(rows) - len(valid_rows)} out-of-route award records")
            complete = False
        errors.extend(f"{origin}: {e}" for e in origin_errors)
        awards.extend(valid_rows)
        coverage[origin] = {
            "status": "complete" if complete else "partial",
            "destination_count": len(destinations),
            "skipped_untracked_destinations": skipped_requested,
            "award_records": len(valid_rows), "award_scan_complete": complete,
        }
        if not complete:
            stopped = True

    return awards, routes, coverage, errors, all(o["award_scan_complete"] for o in coverage.values())


class FliProvider:
    """Browser-free Google Flights cash prices via the pinned Fli library."""
    def __init__(self):
        from fli.search import SearchFlights
        self.searcher = SearchFlights()
        self.searcher.client = BudgetedClient(self.searcher.client)

    def set_retry_handler(self, handler):
        self.searcher.client.before_retry = handler

    @staticmethod
    def validate(key: GroupKey):
        from fli.models import Airport
        for code in (key.origin, key.destination):
            if code not in Airport.__members__:
                raise Failure("unsupported_airport")
        if date.fromisoformat(key.flight_date) < date.today():
            raise Failure("past_departure")

    def search(self, key: GroupKey) -> list[dict[str, Any]]:
        from fli.models import (
            Airport, FlightSearchFilters, FlightSegment, MaxStops, PassengerInfo,
            SeatType, SortBy, TripType,
        )
        if key.stops != 0:
            raise ValueError("The public award source is nonstop-only.")
        filters = FlightSearchFilters(
            trip_type=TripType.ONE_WAY,
            passenger_info=PassengerInfo(adults=1),
            flight_segments=[FlightSegment(
                departure_airport=[[Airport[key.origin], 0]],
                arrival_airport=[[Airport[key.destination], 0]],
                travel_date=key.flight_date,
            )],
            seat_type=SeatType[CABINS[key.cabin]], stops=MaxStops.NON_STOP,
            sort_by=SortBy.CHEAPEST, show_all_results=True,
        )
        transport = self.searcher.client
        try:
            results = self.searcher._fetch_flights(
                filters, currency=CURRENCY, language="en-CA", country="CA", capture_session=False,
            )
        except Failure:
            raise
        except Exception as exc:
            if transport.pending is not None:
                raise transport.pending from exc
            raise classify(exc, transport.response, transport.shape) from exc
        finally:
            transport.clear()
        normalized: list[dict[str, Any]] = []
        for item in results or []:
            if not item.legs:
                continue
            legs = item.legs
            # Airport/Airline enum .name is IATA code; .value is human-readable name.
            # Cabin must be observed on the returned leg, not silently assumed.
            try:
                cabins = {normalize_cabin(leg.cabin) for leg in legs}
            except ValueError:
                cabins = set()
            cabin = next(iter(cabins)) if len(cabins) == 1 and not item.mixed_cabin else None
            try:
                identifiers = [
                    normalize_flight_number(f"{leg.airline.name}{leg.flight_number}")
                    for leg in legs
                ]
            except (AttributeError, ValueError):
                identifiers = []
            normalized.append({
                "origin": legs[0].departure_airport.name,
                "destination": legs[-1].arrival_airport.name,
                "departs_at": legs[0].departure_datetime.isoformat(),
                "arrives_at": legs[-1].arrival_datetime.isoformat(),
                "stops": item.stops,
                "flight_numbers": identifiers,
                "cabin": cabin,
                "price": item.price,
                "currency": item.currency,
                "source": "google_flights_via_fli",
                "legs": [{
                    "origin": leg.departure_airport.name,
                    "destination": leg.arrival_airport.name,
                    "airline": leg.airline.name,
                    "flight_number": leg.flight_number,
                    "departure": leg.departure_datetime.isoformat(),
                    "arrival": leg.arrival_datetime.isoformat(),
                } for leg in legs],
            })
        return normalized


def to_group_dict(group: GroupKey) -> dict[str, Any]:
    return {"origin": group.origin, "destination": group.destination,
            "date": group.flight_date, "cabin": group.cabin, "stops": group.stops,
            "passengers": 1, "currency": CURRENCY}


def valid_cash(row: dict[str, Any]) -> bool:
    if row.get("currency") != CURRENCY:
        return False
    try:
        return money(row.get("price")) > 0
    except ValueError:
        return False


def choose_cash(award: dict[str, Any], candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick the cheapest valid same-flight price; resolve repeated same-number
    departures by exact local time only, never by approximate flight number.
    """
    candidates = [r for r in candidates if valid_cash(r)]
    if not candidates:
        return None
    times = {local_datetime(r["departs_at"]).replace(tzinfo=None) for r in candidates}
    if len(times) > 1:
        award_time = local_datetime(award["departs_at"]).replace(tzinfo=None)
        candidates = [r for r in candidates if
                      local_datetime(r["departs_at"]).replace(tzinfo=None) == award_time]
        if not candidates:
            return None
    return min(candidates, key=lambda r: money(r["price"]))


def rank_one(award: dict[str, Any], key: MatchKey, cash: dict[str, Any],
             fx: dict[str, Decimal]) -> dict[str, Any]:
    """Calculate cents per airline point, using one-adult all-in CAD fares."""
    if award_key(award) != key or cash_key(cash) != key or not valid_cash(cash):
        raise ValueError("Flight identity or cash currency/price failed verification")
    taxes, tax_currency = parse_tax(award.get("taxes"))
    if tax_currency not in fx:
        raise ValueError(f"Missing CAD FX rate for {tax_currency}; use --fx {tax_currency}=RATE")
    tax_cad = taxes * fx[tax_currency]
    points = money(award.get("miles_price"))
    if points <= 0 or points != points.to_integral_value():
        raise ValueError("Award points must be a positive whole number")
    price = money(cash["price"])
    savings = price - tax_cad
    cpp = 100 * savings / points
    return {
        "cpp": float(cpp), "origin": key.group.origin,
        "destination": key.group.destination, "flight_date": key.group.flight_date,
        "cabin": key.group.cabin, "stops": key.group.stops,
        "flight_numbers": " ".join(key.flight_numbers),
        "program": award.get("mileage_program"), "award_points": int(points),
        "award_taxes_original": award.get("taxes"), "award_tax_currency": tax_currency,
        "award_taxes_cad": float(tax_cad), "cash_fare_cad": float(price),
        "cash_savings_cad": float(savings),
        "award_departs_at": award.get("departs_at"), "cash_departs_at": cash.get("departs_at"),
        "award_arrives_at": award.get("arrives_at"), "cash_arrives_at": cash.get("arrives_at"),
        "award_minutes_old": award.get("minutes_old"),
        "award_retrieved_at": award.get("award_retrieved_at"),
        "cash_retrieved_at": cash.get("cash_retrieved_at"),
        "flight_ref": award.get("flight_ref"), "cash_fare_source": cash.get("source"),
        "cash_currency": cash.get("currency"),
    }


def join_and_rank(
    awards: list[dict[str, Any]], provider: Any, calls: CachedCall,
    fx: dict[str, Decimal], *, retries=2, base=5, cap=60, only=None, quote_sink=None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    groups: dict[GroupKey, list[tuple[dict[str, Any], MatchKey]]] = defaultdict(list)
    unmatched: list[dict[str, Any]] = []
    for award in awards:
        try:
            key = award_key(award)
            if key.group.stops != 0:
                raise ValueError("Nonstop public award search returned a connecting flight")
            groups[key.group].append((award, key))
        except (KeyError, TypeError, ValueError) as exc:
            unmatched.append({"reason": "invalid_award_identity", "detail": str(exc), "award": award})

    ranked: list[dict[str, Any]] = []
    quotes: list[dict[str, Any]] = []
    scan = CashScan(provider, calls, log, retries, base, cap, only)
    processed = empty = 0

    # Deterministic grouping; cheapest award point costs first when a run has a
    # cash search budget. A budget-limited run is explicitly marked partial.
    def group_priority(item: tuple[GroupKey, list[tuple[dict[str, Any], MatchKey]]]) -> tuple:
        group, rows = item
        cost = []
        for a, _ in rows:
            try:
                cost.append(money(a.get("miles_price")))
            except ValueError:
                pass
        return (min(cost, default=Decimal("Infinity")), group)

    for i, (group, entries) in enumerate(sorted(groups.items(), key=group_priority), 1):
        cash_rows, stamp = scan.lookup(group, to_group_dict(group))
        if cash_rows is None:
            unmatched.extend({"reason": stamp, "award": a} for a, _ in entries)
            continue
        if not cash_rows:
            empty += 1
        processed += 1
        indexed: dict[MatchKey, list[dict[str, Any]]] = defaultdict(list)
        for row in cash_rows:
            quote = {**row, "cash_retrieved_at": stamp, "query": to_group_dict(group)}
            if quote_sink is None:
                quotes.append(quote)
            else:
                quote_sink(quote)
            try:
                key = cash_key(quote)
                if key.group == group:
                    indexed[key].append(quote)
            except (KeyError, TypeError, ValueError):
                continue

        for award, key in entries:
            candidates = indexed.get(key, [])
            if not candidates:
                unmatched.append({"reason": "no_exact_flight_match", "award": award})
                continue
            chosen = choose_cash(award, candidates)
            if chosen is None:
                unmatched.append({"reason": "no_valid_cad_price_or_ambiguous_departure", "award": award})
                continue
            try:
                ranked.append(rank_one(award, key, chosen, fx))
            except (ValueError, InvalidOperation) as exc:
                unmatched.append({"reason": "invalid_points_or_tax", "detail": str(exc), "award": award})
        if processed % 10 == 0 or i == len(groups):
            log(f"Cash groups processed {processed}/{len(groups)}, {len(ranked)} exact matches ranked")

    ranked.sort(key=lambda r: (-r["cpp"], r["award_points"], r["flight_date"], r["flight_numbers"]))
    for i, row in enumerate(ranked, 1):
        row["rank"] = i
    meta = {
        "cash_groups_total": len(groups),
        "cash_groups_processed": processed,
        "cash_groups_complete": processed == len(groups),
        "cash_errors": scan.errors,
        "cash_scan_stop_reason": scan.stop,
        "cash_groups_failed_after_attempt": scan.counts["attempted"] - (processed - calls.hits),
        "cash_groups_attempted": scan.counts["attempted"],
        "cash_groups_unattempted": len(groups) - calls.hits - scan.counts["attempted"],
        "cash_retried_requests": scan.counts["retried"],
        "cash_groups_permanently_failed": scan.counts["permanent"],
        "cash_groups_deferred": scan.counts["deferred"],
        "cash_unsupported_airports": scan.counts["unsupported_airport"],
        "cash_rate_limit_errors": scan.counts["rate_limit"],
        "cash_malformed_responses": scan.counts["malformed_response"],
        "cash_empty_groups": empty,
        "exact_matches": len(ranked),
    }
    return ranked, unmatched, quotes, meta


def write_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False, allow_nan=False)
        handle.write("\n")
    tmp.replace(path)


def write_ranked_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CASH_FIELDS)
        writer.writeheader()
        for row in rows:
            formatted = dict(row)
            formatted["cpp"] = f"{row['cpp']:.6f}"
            for k in ("award_taxes_cad", "cash_fare_cad", "cash_savings_cad"):
                formatted[k] = f"{row[k]:.2f}"
            writer.writerow(formatted)
    tmp.replace(path)


def comma_list(value: str) -> list[str]:
    return list(dict.fromkeys(x.strip() for x in value.split(",") if x.strip()))


def fx_rates(values: list[str]) -> dict[str, Decimal]:
    rates = {"CAD": Decimal(1)}
    for value in values:
        code, sep, rate = value.partition("=")
        code = code.strip().upper()
        if not sep or not re.fullmatch(r"[A-Z]{3}", code):
            raise ValueError(f"Invalid exchange rate {value!r}; use USD=1.38")
        parsed = money(rate)
        if parsed <= 0 or (code == "CAD" and parsed != 1):
            raise ValueError("FX rates must be positive, with CAD=1")
        rates[code] = parsed
    return rates


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--origins", "--origin", dest="origins", action="append",
                   help="Comma-separated or repeated origin IATA codes (default: YYZ)")
    p.add_argument("--destinations", help="Optional comma-separated IATA airports; omit for all tracked routes")
    p.add_argument("--programs", default="aeroplan", help="Comma-separated mileage programs")
    p.add_argument("--start", help="First departure date YYYY-MM-DD (default: today)")
    p.add_argument("--end", help="Last departure date YYYY-MM-DD, inclusive")
    p.add_argument("--days", type=int, default=7, help="Days from start if --end omitted")
    p.add_argument("--cabin", choices=["all", *CABINS], default="all")
    p.add_argument("--max-points", type=int, help="Maximum airline points per passenger")
    p.add_argument("--max-award-calls", type=int, default=600, help="New Seats.aero tool calls, including route discovery")
    p.add_argument("--max-cash-searches", type=int, default=250, help="New Fli route/date/cabin searches per run")
    p.add_argument("--award-batch-size", type=int, default=50, help="Destinations per Seats.aero search (1–100)")
    p.add_argument("--resume-from", type=Path, help="Reuse completed award snapshot in this directory")
    p.add_argument("--retry-failed-only", action="store_true", help="Only query failed groups from --resume-from")
    p.add_argument("--cash-retries", type=int, default=2)
    p.add_argument("--cash-backoff-base", type=float, default=5)
    p.add_argument("--cash-backoff-max", type=float, default=60)
    p.add_argument("--cash-cache-hours", type=float)
    p.add_argument("--award-cache-hours", type=float)
    p.add_argument("--cash-delay", "--cash-request-delay", type=float, default=2.0, help="Minimum seconds between new Fli searches")
    p.add_argument("--cache-hours", type=float, default=6, help="Cache TTL; 0 ignores old cached responses")
    p.add_argument("--cache", type=Path, default=Path(".cache/aeroplan_pointsmaxxer.sqlite3"))
    p.add_argument("--output-dir", type=Path, default=Path("output/") / datetime.now().strftime("%Y%m%d-%H%M%S"))
    p.add_argument("--fx", action="append", default=[], help="Non-CAD award tax conversion, CAD per unit, e.g. USD=1.38")
    p.add_argument("--top", type=int, default=10, help="Number of ranked matches shown in terminal")
    args = p.parse_args()

    snapshot = None
    only = None
    try:
        if args.retry_failed_only and not args.resume_from:
            raise ValueError("--retry-failed-only requires --resume-from")
        if args.resume_from:
            source = args.resume_from
            if args.destinations:
                raise ValueError("A resume uses the original destination filter. Omit --destinations.")
            snapshot = json.loads((source / "summary.json").read_text())
            if not snapshot.get("award_scan_complete"):
                raise ValueError("Incomplete awards. Repeat the original search with explicit dates.")
            args.origins = snapshot["origins"]
            args.start, args.end = snapshot["start"], snapshot["end"]
            args.cabin, args.max_points = snapshot["cabin_filter"], snapshot["max_points"]
            args.programs = ",".join(snapshot["programs"])
            if not args.fx:
                args.fx = [f"{k}={v}" for k,v in snapshot.get("fx_cad_per_unit", {}).items()]
            awards = json.loads((source / "awards.json").read_text())
            if len(awards) != snapshot["award_records"]:
                raise ValueError("Award snapshot count differs from summary")
            routes = json.loads((source / "routes_by_origin.json").read_text())
            origin_coverage = snapshot["origin_coverage"]
            discovered = snapshot["destinations_discovered"]
            award_errors, award_complete = [], True
            if args.retry_failed_only:
                failed = json.loads((source / "unmatched.json").read_text())
                only = {award_key(row["award"]).group for row in failed
                        if row["reason"] == "cash_search_failed"}
                del failed
        origins = list(dict.fromkeys(
            airport(code) for value in (args.origins or ["YYZ"])
            for code in comma_list(value.upper())
        ))
        if not origins:
            raise ValueError("Specify at least one origin airport")
        requested_destinations = (
            [airport(code) for code in comma_list(args.destinations.upper())]
            if args.destinations is not None else None
        )
        if requested_destinations == []:
            raise ValueError("--destinations must contain at least one airport")
        start = date.fromisoformat(args.start) if args.start else date.today()
        end = date.fromisoformat(args.end) if args.end else start + timedelta(days=args.days - 1)
        if not snapshot and (args.days < 1 or start < date.today() or end < start or end > date.today() + timedelta(days=60)):
            raise ValueError("Dates must be in the public Seats.aero window: today through 60 days ahead")
        if not 1 <= args.max_award_calls <= 900:
            raise ValueError("--max-award-calls must be 1-900, leaving headroom under the public quota")
        if args.max_cash_searches < 1 or not 1 <= args.award_batch_size <= 100:
            raise ValueError("Cash search budget must be positive; award batch size must be 1-100")
        for value in (args.cash_delay, args.cache_hours, args.cash_cache_hours,
                      args.award_cache_hours, args.cash_backoff_base, args.cash_backoff_max):
            if value is not None and (not math.isfinite(value) or value < 0):
                raise ValueError("Delays and cache hours must be finite and nonnegative")
        if not 0 <= args.cash_retries <= 10 or not 0 < args.cash_backoff_base <= args.cash_backoff_max:
            raise ValueError("Require 0–10 retries and 0 < backoff base <= backoff max")
        if args.cash_delay < 0.5 or args.cache_hours < 0 or args.top < 0:
            raise ValueError("Require --cash-delay >= 0.5, --cache-hours >= 0, and --top >= 0")
        if args.max_points is not None and args.max_points < 1:
            raise ValueError("--max-points must be positive")
        programs = comma_list(args.programs.lower())
        if not programs or "all" in programs:
            raise ValueError("Specify explicit programs (e.g. aeroplan, flyingblue), not 'all'")
        fx = fx_rates(args.fx)
        if args.output_dir.exists() and any(args.output_dir.iterdir()):
            args.output_dir /= datetime.now().strftime("run-%Y%m%d-%H%M%S-%f")
        args.output_dir.mkdir(parents=True, exist_ok=True)
        log(f"Saving scan to {args.output_dir}")
        cache = Cache(args.cache, args.cache_hours)
    except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
        p.error(str(exc))

    previous_signals = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    started_at = now_iso()
    award_calls = CachedCall(cache, "seats_mcp_v1", args.max_award_calls)
    cash_calls = CachedCall(cache, "fli_0.11.1_search_cad_v1", args.max_cash_searches, args.cash_delay)

    try:
        def request_stop(signum, frame):
            cash_calls.cancelled = award_calls.cancelled = True

        # Finish the current group and flush output even if interrupted during ranking.
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, request_stop)

        if not snapshot:
            if args.award_cache_hours is not None:
                cache.ttl = args.award_cache_hours * 3600
            discovered = requested_destinations is None
            awards, routes, origin_coverage, award_errors, award_complete = scan_awards_by_origin(
                SeatsAeroClient(), award_calls, origins, requested_destinations,
                start.isoformat(), end.isoformat(), programs, args.cabin,
                args.max_points, args.award_batch_size,
            )
        cache.ttl = (args.cache_hours if args.cash_cache_hours is None else args.cash_cache_hours) * 3600
        destinations = sorted({d for route_list in routes.values() if route_list for d in route_list})
        write_json(args.output_dir / "destinations.json", destinations)
        write_json(args.output_dir / "routes_by_origin.json", routes)
        write_json(args.output_dir / "awards.json", awards)
        log(f"Collected {len(awards)} award records; matching cash itineraries")
        # Check installation even if the first response would otherwise be a cache hit.
        try:
            provider = FliProvider()
        except ImportError as exc:
            raise RuntimeError("Fli not installed. Run: python -m pip install -r requirements.txt") from exc
        # Stream raw quotes so a long scan need not hold all Google results in RAM.
        tmp = args.output_dir / "cash_quotes.json.tmp"
        with tmp.open("w", encoding="utf-8") as handle:
            separator = ""
            handle.write("[")
            def emit(quote):
                nonlocal separator
                handle.write(separator + json.dumps(quote, allow_nan=False))
                separator = ",\n"

            ranked, unmatched, _, cash_meta = join_and_rank(
                awards, provider, cash_calls, fx, retries=args.cash_retries,
                base=args.cash_backoff_base, cap=args.cash_backoff_max, only=only, quote_sink=emit,
            )
            handle.write("]\n")
        tmp.replace(args.output_dir / "cash_quotes.json")
        write_json(args.output_dir / "ranked.json", ranked)
        write_ranked_csv(args.output_dir / "ranked.csv", ranked)
        write_json(args.output_dir / "unmatched.json", unmatched)
        matched_counts = Counter(row["origin"] for row in ranked)
        unmatched_counts = Counter(row["award"].get("origin") for row in unmatched)
        for origin, coverage in origin_coverage.items():
            coverage["matched"] = matched_counts[origin]
            coverage["unmatched"] = unmatched_counts[origin]
        summary = {
            "started_at": started_at, "finished_at": now_iso(),
            "origin": origins[0] if len(origins) == 1 else None,
            "origins": origins, "start": start.isoformat(), "end": end.isoformat(),
            "origin_coverage": origin_coverage,
            "route_count": sum(len(r) for r in routes.values() if r is not None),
            "programs": programs, "cabin_filter": args.cabin, "currency": CURRENCY,
            "passengers": 1, "nonstop_only": True, "destinations_discovered": discovered,
            "destination_count": len(destinations), "award_records": len(awards),
            "max_points": args.max_points, "award_scan_complete": award_complete,
            "award_snapshot": str(args.resume_from) if snapshot else None,
            "award_errors": award_errors, "award_new_calls": award_calls.new_calls,
            "award_cache_hits": award_calls.hits,
            "cash_new_searches": cash_calls.new_calls, "cash_cache_hits": cash_calls.hits,
            **cash_meta, "matched": len(ranked), "unmatched": len(unmatched),
            "unmatched_by_reason": dict(Counter(r["reason"] for r in unmatched)),
            "fx_cad_per_unit": {k: str(v) for k, v in fx.items()},
            "complete": award_complete and cash_meta["cash_groups_complete"],
            "cpp_formula": "100 * (cash_fare_cad - award_taxes_cad) / award_points",
        }
        write_json(args.output_dir / "summary.json", summary)
        print(f"\n{len(ranked)} exact matches; {len(unmatched)} unmatched. "
              f"Scan {'COMPLETE' if summary['complete'] else 'PARTIAL'}")
        print(f"{'Rank':>4}  {'CPP':>8}  {'Route':<9}  {'Date':<10}  {'Flight':<12} "
              f"{'Cabin':<9}  {'Points':>8}  {'Taxes CAD':>10}  {'Cash CAD':>10}")
        for row in ranked[:args.top]:
            print(f"{row['rank']:>4}  {row['cpp']:>7.2f}¢  "
                  f"{row['origin']}-{row['destination']:<3}  {row['flight_date']}  "
                  f"{row['flight_numbers']:<12} {row['cabin']:<9} "
                  f"{row['award_points']:>8,}  {row['award_taxes_cad']:>10.2f}  {row['cash_fare_cad']:>10.2f}")
        print(f"\nSaved ranked flights, unmatched records, raw quotes and summary to {args.output_dir}")
        # A partial run is useful and saved, but nonzero makes automation aware.
        return 0 if summary["complete"] else 2
    except (SeatsAeroError, BudgetExceeded, ValueError, OSError, RuntimeError) as exc:
        log(f"Scan stopped: {exc}")
        write_json(args.output_dir / "summary.json", {
            "started_at": started_at, "finished_at": now_iso(), "complete": False,
            "fatal_error": str(exc), "award_new_calls": award_calls.new_calls,
            "cash_new_searches": cash_calls.new_calls,
        })
        return 1
    finally:
        for sig, handler in previous_signals.items():
            signal.signal(sig, handler)
        cache.close()


if __name__ == "__main__":
    sys.exit(main())
