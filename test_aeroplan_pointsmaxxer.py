"""Offline tests; no network access required."""
import tempfile
from pathlib import Path
from decimal import Decimal
import unittest
import json
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from cash_search import Failure, BudgetedClient, validate_payload
from aeroplan_pointsmaxxer import FliProvider, main

from aeroplan_pointsmaxxer import (
    Cache, CachedCall, GroupKey, award_key, cash_key, choose_cash, join_and_rank,
    rank_one, parse_tax, normalize_flight_number, pages, BudgetExceeded,
    scan_awards_by_origin,
)


def award(**kwargs):
    return {
        "origin": "YYZ", "destination": "EWR", "departs_at": "2027-01-15 16:20",
        "arrives_at": "2027-01-15 18:01", "stops": 0, "flights": "AC1508",
        "cabin": "economy", "mileage_program": "aeroplan", "miles_price": 8938,
        "taxes": "$126.65 CAD", "flight_ref": "test-ref", **kwargs,
    }


def cash(**kwargs):
    return {
        "origin": "YYZ", "destination": "EWR", "departs_at": "2027-01-15T16:20:00",
        "arrives_at": "2027-01-15T18:01:00", "stops": 0, "flight_numbers": ["AC1508"],
        "cabin": "economy", "price": 270, "currency": "CAD", **kwargs,
    }


class TestExactJoin(unittest.TestCase):
    def test_exact(self):
        self.assertEqual(award_key(award()), cash_key(cash()))

    def test_strict_date_origin_destination_flight_stops_cabin(self):
        for bad in [
            cash(departs_at="2027-01-16T16:20:00"),
            cash(origin="YTZ"),
            cash(destination="LGA"),
            cash(flight_numbers=["AC1509"]),
            cash(flight_numbers=["UA1508"]),
            cash(stops=1, flight_numbers=["AC1508", "AC123"]),
            cash(cabin="business"),
        ]:
            with self.subTest(bad=bad):
                self.assertNotEqual(award_key(award()), cash_key(bad))

    def test_flight_number_canonicalization(self):
        self.assertEqual(normalize_flight_number("AC 01508"), "AC1508")
        self.assertEqual(normalize_flight_number("4y0123"), "4Y123")
        self.assertNotEqual(normalize_flight_number("AC1508"), normalize_flight_number("UA1508"))

    def test_missing_cabin_and_stops_are_not_guessed(self):
        with self.assertRaises(ValueError):
            cash_key(cash(cabin=None))
        with self.assertRaises(ValueError):
            cash_key(cash(stops=1))

    def test_cheapest_valid_cad_fare(self):
        candidates = [cash(price=999), cash(price=270), cash(price=5, currency="USD"),
                      cash(price=None), cash(price=0)]
        self.assertEqual(choose_cash(award(), candidates)["price"], 270)

    def test_ambiguous_same_number_on_same_date(self):
        candidates = [cash(price=500, departs_at="2027-01-15T10:00:00"),
                      cash(price=270, departs_at="2027-01-15T16:20:00")]
        self.assertEqual(choose_cash(award(), candidates)["price"], 270)
        self.assertIsNone(choose_cash(award(departs_at="2027-01-15 12:00"), candidates))


class TestCPP(unittest.TestCase):
    def test_cpp(self):
        a = award()
        result = rank_one(a, award_key(a), cash(), {"CAD": Decimal(1)})
        self.assertAlmostEqual(result["cpp"], 100 * (270 - 126.65) / 8938, places=8)
        self.assertAlmostEqual(result["cash_savings_cad"], 143.35)
        with self.assertRaises(ValueError):
            rank_one(a, award_key(a), cash(flight_numbers=["AC1509"]), {"CAD": Decimal(1)})
        with self.assertRaises(ValueError):
            rank_one(a, award_key(a), cash(currency="USD"), {"CAD": Decimal(1)})

    def test_taxes_not_guessed(self):
        self.assertEqual(parse_tax("$1,234.56 CAD"), (Decimal("1234.56"), "CAD"))
        self.assertEqual(parse_tax("USD 23.45"), (Decimal("23.45"), "USD"))
        with self.assertRaises(ValueError):
            parse_tax("$100")
        with self.assertRaises(ValueError):
            parse_tax("€1,50 EUR")
        a = award(taxes="$100 USD")
        with self.assertRaises(ValueError):
            rank_one(a, award_key(a), cash(), {"CAD": Decimal(1)})
        converted = rank_one(a, award_key(a), cash(), {"CAD": Decimal(1), "USD": Decimal("1.40")})
        self.assertEqual(converted["award_taxes_cad"], 140.0)

    def test_negative_cpp_is_valid(self):
        a = award(taxes="$300 CAD")
        self.assertLess(rank_one(a, award_key(a), cash(), {"CAD": Decimal(1)})["cpp"], 0)


class TestPaginationAndPipeline(unittest.TestCase):
    def test_paging(self):
        def fetch(args):
            offset = args["offset"]
            return {"flights": [{"x": offset}], "has_more": offset < 100,
                    "next_offset": offset + 50}, "stamp"
        rows = list(pages(fetch, {}, "flights", "max_results", 50))
        self.assertEqual([r[0][0]["x"] for r in rows], [0, 50, 100])

    def test_group_dedup_cache_and_exact_join(self):
        class FakeFli:
            def __init__(self):
                self.searched = []
            def search(self, g):
                self.searched.append(g)
                return [
                    cash(price=270), cash(price=200, flight_numbers=["AC8884"]),
                    cash(price=5000, cabin="business"),
                    cash(price=3000, departs_at="2027-01-16T16:20:00"),
                ]
        rows = [
            award(),
            award(flights="AC8884", miles_price=5000, flight_ref="other"),
            award(flights="ZZ999", flight_ref="unmatched"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            c = Cache(Path(tmp) / "cache.sqlite", 6)
            provider = FakeFli()
            ca = CachedCall(c, "test", 1)
            ranked, unmatched, quotes, meta = join_and_rank(rows, provider, ca, {"CAD": Decimal(1)})
            self.assertEqual(len(provider.searched), 1)
            self.assertEqual(len(ranked), 2)
            self.assertEqual(len(unmatched), 1)
            self.assertEqual(unmatched[0]["reason"], "no_exact_flight_match")
            self.assertEqual(ranked[0]["flight_numbers"], "AC1508")
            self.assertGreater(ranked[0]["cpp"], ranked[1]["cpp"])
            self.assertTrue(meta["cash_groups_complete"])
            self.assertEqual(len(quotes), 4)
            again = CachedCall(c, "test", 1)
            join_and_rank(rows, provider, again, {"CAD": Decimal(1)})
            self.assertEqual(len(provider.searched), 1)
            self.assertEqual(again.hits, 1)
            c.close()

    def test_budget_marks_partial_and_resumes(self):
        class FakeFli:
            def search(self, group):
                return [cash(destination=group.destination)]
        rows = [award(), award(destination="LGA", flight_ref="lga")]
        with tempfile.TemporaryDirectory() as tmp:
            c = Cache(Path(tmp) / "cache.sqlite", 6)
            first = CachedCall(c, "budget", 1)
            ranked, unmatched, _, meta = join_and_rank(rows, FakeFli(), first, {"CAD": Decimal(1)})
            self.assertEqual(len(ranked), 1)
            self.assertEqual(unmatched[0]["reason"], "cash_budget_exhausted")
            self.assertFalse(meta["cash_groups_complete"])
            second = CachedCall(c, "budget", 1)
            ranked, unmatched, _, meta = join_and_rank(rows, FakeFli(), second, {"CAD": Decimal(1)})
            self.assertEqual(len(ranked), 2)
            self.assertFalse(unmatched)
            self.assertTrue(meta["cash_groups_complete"])
            self.assertEqual(second.hits, 1)
            c.close()


class TestMultipleOrigins(unittest.TestCase):
    class FakeSeats:
        def __init__(self):
            self.calls = []
        def call(self, tool, args):
            self.calls.append((tool, dict(args)))
            if tool == "list_routes":
                origin = args["origin"]
                routes = {"YYZ": ["EWR"], "YHM": [], "YTZ": ["EWR", "YUL"]}[origin]
                return {
                    "routes": [{"origin_airport": origin, "destination_airport": dest} for dest in routes],
                    "has_more": False, "next_offset": None,
                }
            origin = args["origins"][0]
            return {
                "flights": [award(origin=origin, destination=dest, flight_ref=f"{origin}-{dest}")
                            for dest in args["destinations"]],
                "has_more": False, "next_offset": None,
            }

    def test_per_origin_discovery_empty_airport_and_combined_rank(self):
        class FakeFli:
            def __init__(self):
                self.groups = []
            def search(self, group):
                self.groups.append(group)
                # Same flight number can appear under another origin; do not
                # accidentally match a cheaper quote from a different airport.
                return [
                    cash(origin=group.origin, destination=group.destination, price=300),
                    cash(origin="ZZZ", destination=group.destination, price=1),
                ]
        with tempfile.TemporaryDirectory() as tmp:
            cache = Cache(Path(tmp) / "cache.sqlite", 6)
            seats = self.FakeSeats()
            calls = CachedCall(cache, "multi_award", 20)
            rows, routes, coverage, errors, complete = scan_awards_by_origin(
                seats, calls, ["YYZ", "YHM", "YTZ"], None,
                "2027-01-15", "2027-01-15", ["aeroplan"], "all", None, 50,
            )
            self.assertTrue(complete)
            self.assertEqual(errors, [])
            self.assertEqual(routes, {"YYZ": ["EWR"], "YHM": [], "YTZ": ["EWR", "YUL"]})
            self.assertEqual(coverage["YHM"]["status"], "no_tracked_routes")
            self.assertEqual(len(rows), 3)
            self.assertEqual(
                [args["origins"] for tool, args in seats.calls if tool == "get_flights"],
                [["YYZ"], ["YTZ"]],
            )
            fli = FakeFli()
            ranked, unmatched, _, meta = join_and_rank(
                rows, fli, CachedCall(cache, "multi_cash", 10), {"CAD": Decimal(1)},
            )
            self.assertEqual(len(ranked), 3)
            self.assertEqual(unmatched, [])
            self.assertTrue(meta["cash_groups_complete"])
            self.assertEqual({r["origin"] for r in ranked}, {"YYZ", "YTZ"})
            self.assertTrue(all(r["cash_fare_cad"] == 300 for r in ranked))
            self.assertEqual(len(fli.groups), 3)
            cache.close()

    def test_manual_destinations_exclude_same_airport(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Cache(Path(tmp) / "cache.sqlite", 6)
            seats = self.FakeSeats()
            _, routes, coverage, _, complete = scan_awards_by_origin(
                seats, CachedCall(cache, "manual_award", 20), ["YYZ", "YTZ"],
                ["YYZ", "YTZ", "LGA", "EWR", "YUL"], "2027-01-15", "2027-01-15",
                ["aeroplan"], "economy", None, 50,
            )
            self.assertTrue(complete)
            self.assertEqual(routes["YYZ"], ["EWR"])
            self.assertEqual(routes["YTZ"], ["EWR", "YUL"])
            self.assertEqual(coverage["YYZ"]["skipped_untracked_destinations"], ["LGA", "YTZ", "YUL"])
            self.assertEqual(coverage["YTZ"]["skipped_untracked_destinations"], ["LGA", "YYZ"])
            self.assertEqual(
                [args["destinations"] for tool, args in seats.calls if tool == "get_flights"],
                [["EWR"], ["EWR", "YUL"]],
            )
            self.assertEqual(coverage["YYZ"]["award_records"], 1)
            cache.close()

    def test_shared_budget_marks_unsearched_origins(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Cache(Path(tmp) / "cache.sqlite", 6)
            seats = self.FakeSeats()
            rows, routes, coverage, errors, complete = scan_awards_by_origin(
                seats, CachedCall(cache, "limit_award", 2), ["YYZ", "YHM", "YTZ"],
                None, "2027-01-15", "2027-01-15", ["aeroplan"], "all", None, 50,
            )
            self.assertFalse(complete)
            self.assertEqual(len(rows), 1)
            self.assertEqual(routes["YYZ"], ["EWR"])
            self.assertIsNone(routes["YHM"])
            self.assertIsNone(routes["YTZ"])
            self.assertEqual(coverage["YHM"]["status"], "route_discovery_failed")
            self.assertEqual(coverage["YTZ"]["status"], "not_scanned_after_award_error")
            self.assertTrue(errors)
            cache.close()


class CashRecovery(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cache = Cache(self.root / "test.db", 24)
        self.addCleanup(self.cache.close)
        self.sleep = self.enter_patch(patch("cash_search.time.sleep"))
        self.enter_patch(patch("cash_search.random.uniform", side_effect=lambda lo, hi: hi))

    def enter_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def scan(self, answers, rows=None, budget=50, **options):
        self.calls = CachedCall(self.cache, "cash", budget)
        provider = SimpleNamespace(search=Mock(side_effect=answers))
        self.ranked, self.unmatched, _, meta = join_and_rank(
            rows or [award()], provider, self.calls, {"CAD": Decimal(1)}, **options)
        return meta

    def test_short_response_recovers(self):
        with self.assertRaises(Failure) as ctx:
            validate_payload([[]])
        meta = self.scan([ctx.exception, [cash()]])
        self.assertEqual((meta["cash_malformed_responses"], meta["exact_matches"]), (1, 1))
        self.assertEqual((meta["cash_retried_requests"], self.calls.new_calls), (1, 2))
        self.sleep.assert_called_once_with(5)
        self.assertTrue(meta["cash_groups_complete"])

    def test_repeated_bad_payload_never_cached(self):
        meta = self.scan([None, {}, IndexError()], base=4, cap=6)
        self.assertEqual(self.sleep.call_args_list, [call(4), call(6)])
        self.assertEqual(meta["cash_malformed_responses"], 3)
        self.assertEqual(meta["cash_groups_deferred"], 1)
        self.assertFalse(meta["cash_groups_complete"])
        self.assertEqual(self.scan([[cash()]])["exact_matches"], 1)
        self.assertEqual(self.calls.hits, 0)

    def test_explicit_empty_only(self):
        for bad in (None, [], [None]*4, [[], None, [], None], [[], None, [None], None]):
            with self.assertRaises(Failure):
                validate_payload(bad)
        validate_payload([[], None, [[]], None])
        meta = self.scan([[]])
        self.assertEqual(meta["cash_empty_groups"], 1)
        self.assertTrue(meta["cash_groups_complete"])
        self.assertEqual(self.unmatched[0]["reason"], "no_exact_flight_match")
        self.scan([])
        self.assertEqual(self.calls.hits, 1)

    def test_unsupported_airports_do_not_trip_breaker(self):
        enum = SimpleNamespace(__members__={"YYZ": 1, "EWR": 2})
        provider = SimpleNamespace(validate=FliProvider.validate, search=Mock(return_value=[cash()]))
        calls = CachedCall(self.cache, "airport", 1)
        rows = [award(destination="DJT", departs_at=f"2099-01-0{i} 16:20") for i in range(1,7)]
        rows.append(award(departs_at="2099-01-07 16:20"))
        with patch.dict("sys.modules", {"fli.models": SimpleNamespace(Airport=enum)}):
            meta = join_and_rank(rows, provider, calls, {})[-1]
        self.assertEqual(meta["cash_unsupported_airports"], 6)
        self.assertEqual(meta["cash_groups_permanently_failed"], 6)
        self.assertIsNone(meta["cash_scan_stop_reason"])
        self.assertEqual(calls.new_calls, 1)
        self.assertEqual(provider.search.call_args.args[0].destination, "EWR")

    def test_rate_limit_preserves_pause_across_runs(self):
        cause = RuntimeError()
        cause.response = SimpleNamespace(status_code=429, headers={"Retry-After": "90"})
        wrapped = RuntimeError("wrapped")
        wrapped.__cause__ = cause
        meta = self.scan([wrapped], [award(), award(destination="ORD")])
        self.assertEqual(meta["cash_rate_limit_errors"], 1)
        self.assertEqual(meta["cash_errors"][0]["http_status"], 429)
        self.assertEqual(meta["cash_groups_unattempted"], 1)
        self.assertEqual(self.scan([])["cash_scan_stop_reason"], "retry_after")
        self.assertEqual(self.calls.new_calls, 0)

    def test_service_unavailable_retry_after(self):
        error = RuntimeError()
        error.response = SimpleNamespace(status_code=503, headers={"retry-after": "12"})
        self.scan([error, [cash()]])
        self.sleep.assert_called_once_with(12)
        self.assertEqual(len(self.ranked), 1)

    def test_access_stop_still_reads_later_cache(self):
        self.scan([[cash(destination="ORD")]], [award(destination="ORD")])
        meta = self.scan([RuntimeError("HTTP 403")], [award(), award(destination="ORD")])
        self.assertEqual(meta["cash_scan_stop_reason"], "access_denied")
        self.assertEqual((self.calls.new_calls, self.calls.hits), (1, 1))
        self.assertEqual(len(self.ranked), 1)
        self.sleep.assert_not_called()

    def test_outage_and_isolated_failures(self):
        rows = [award(destination=d) for d in ("EWR","LGA","ORD","SEA","SFO","YUL","YYC")]
        meta = self.scan([TimeoutError(), []] + [TimeoutError()] * 5, rows, retries=0)
        self.assertEqual(meta["cash_scan_stop_reason"], "sustained_failures")
        self.assertEqual(meta["cash_groups_processed"], 1)
        self.assertEqual(self.calls.new_calls, 7)
        self.assertEqual(self.scan([TimeoutError()]*5, rows, retries=0)["cash_groups_unattempted"], 1)

    def test_budget_during_retry(self):
        meta = self.scan([TimeoutError(), TimeoutError()], budget=2)
        self.assertEqual(meta["cash_retried_requests"], 1)
        self.assertEqual(meta["cash_scan_stop_reason"], "cash_budget_exhausted")
        self.assertEqual(self.sleep.call_count, 1)

    def test_interrupted_then_resume(self):
        rows = [award(), award(destination="LGA")]
        meta = self.scan([[cash()], KeyboardInterrupt()], rows)
        self.assertEqual(meta["cash_scan_stop_reason"], "interrupted")
        self.assertEqual(len(self.ranked), 1)
        meta = self.scan([[cash(destination="LGA")]], rows)
        self.assertEqual((len(self.ranked), self.calls.hits), (2, 1))
        self.assertTrue(meta["cash_groups_complete"])

    def run_pages(self, reasons, **options):
        responses = [SimpleNamespace(headers={}, status_code=200, url="https://example.org",
                                     text=reason) for reason in reasons]
        self.once = Mock(side_effect=responses)

        class Client:
            def get(self):
                raise AssertionError("nested HTTP retry")

        Client.get.__wrapped__ = self.once
        client = Client()
        client._reset_cookies = Mock()
        transport = BudgetedClient(client)

        def search(group):
            # Simulate Fli's missing-page loop with the pinned client hook.
            for _ in range(3):
                page = transport.get("url")
                if page.text == "results":
                    return [cash()]
                if page.text == "verification":
                    transport._reset_cookies()
            raise transport.pending

        module = SimpleNamespace(
            extract_payload=lambda text: [[], None, [[]], None] if text == "results" else None,
            _blocked_page_reason=lambda page: page.text)
        provider = SimpleNamespace(search=search, set_retry_handler=lambda f: setattr(
            transport, "before_retry", f))
        calls = CachedCall(self.cache, "pages", options.pop("budget", 10))
        with patch.dict("sys.modules", {"fli.search._tfs": module}):
            meta = join_and_rank([award()], provider, calls, {"CAD": Decimal(1)}, **options)[-1]
        self.assertEqual(calls.new_calls, self.once.call_count)
        return meta

    def test_native_verification_recovery(self):
        meta = self.run_pages(["verification", "results"])
        self.assertEqual(meta["exact_matches"], 1)
        self.assertEqual(meta["cash_retried_requests"], 1)
        self.assertEqual(meta["cash_errors"][0]["decision"], "fli_retry")

    def test_native_recovery_respects_budget(self):
        meta = self.run_pages(["error_response"], budget=1)
        self.assertEqual(meta["cash_scan_stop_reason"], "cash_budget_exhausted")
        self.assertEqual(self.once.call_count, 1)

    def test_persistent_verification_stops(self):
        meta = self.run_pages(["verification"] * 3)
        self.assertEqual(meta["cash_scan_stop_reason"], "verification")
        self.assertEqual(self.once.call_count, 3)

    def test_unsupported_client_stops_immediately(self):
        meta = self.run_pages(["unsupported"])
        self.assertEqual(meta["cash_scan_stop_reason"], "unsupported_client")
        self.assertEqual(self.once.call_count, 1)

    def test_reported_groups_recover_without_cross_matching(self):
        # Replay the 18 reported query identities with synthetic fares and failures.
        cases = {
            ("YYZ", "EWR"): "02-01 02-10",
            ("YYZ", "LGA"): "01-11 01-25 01-28 02-04 02-06 02-09 02-10 02-16 02-18",
            ("YTZ", "ORD"): "02-25 02-27",
            ("YYZ", "ORD"): "01-13 01-14 01-15 01-16 01-18",
        }
        rows = [award(origin=o, destination=d, departs_at=f"2027-{day} 16:20")
                for (o, d), days in cases.items() for day in days.split()]
        attempted = set()

        def answer(group):
            if group not in attempted:
                attempted.add(group)
                raise Failure("malformed_response", 200)
            quote = cash(origin=group.origin, destination=group.destination,
                         departs_at=group.flight_date + "T16:20:00")
            return [quote, dict(quote, cabin="business", price=1),
                    dict(quote, currency="USD", price=2)]

        meta = self.scan(answer, rows)
        self.assertEqual(len(attempted), 18)
        self.assertEqual(meta["cash_retried_requests"], 18)
        self.assertEqual(meta["exact_matches"], 18)
        self.assertTrue(all(r["cash_fare_cad"] == 270 for r in self.ranked))

    def test_interrupted_award_scan_stops_new_requests(self):
        calls = CachedCall(self.cache, "awards", 20)
        calls.cancelled = True
        seats = Mock()
        rows, _, _, errors, complete = scan_awards_by_origin(
            seats, calls, ["YYZ"], None, "2027-01-15", "2027-01-15",
            ["aeroplan"], "all", None, 50)
        self.assertFalse(complete)
        self.assertIn("interrupted", errors[0])
        self.assertEqual(rows, [])
        seats.call.assert_not_called()

    def test_cli_resume_failed_only_and_keep_original(self):
        source = self.root / "prior"
        source.mkdir()
        rows = [award(), award(destination="LGA")]
        summary = dict(award_scan_complete=True, origins=["YYZ"], start="2027-01-15",
                       end="2027-01-15", cabin_filter="all", max_points=None,
                       programs=["aeroplan"], award_records=2, origin_coverage={"YYZ": {}},
                       destinations_discovered=True)
        for file, data in [("summary", summary), ("awards", rows), ("ranked", [1]),
                           ("routes_by_origin", {"YYZ": ["LGA", "EWR"]}),
                           ("unmatched", [{"reason":"cash_search_failed", "award":rows[0]}])]:
            (source / (file + ".json")).write_text(json.dumps(data))
        args = ["scan", "--resume-from", str(source), "--retry-failed-only",
                "--output-dir", str(source), "--cache", str(self.root / "cli.db")]
        with patch("sys.argv", args), patch("aeroplan_pointsmaxxer.SeatsAeroClient") as seats, \
                patch("aeroplan_pointsmaxxer.FliProvider") as fli:
            fli.return_value.search.return_value = [cash()]
            self.assertEqual(main(), 2)
            seats.assert_not_called()
            fli.return_value.search.assert_called_once_with(award_key(rows[0]).group)
        output = next(source.glob("run-*"))
        report = json.loads((output / "summary.json").read_text())
        self.assertEqual(report["award_new_calls"], 0)
        self.assertEqual(report["start"], summary["start"])
        self.assertEqual(report["matched"], 1)
        self.assertEqual(len(json.loads((output / "cash_quotes.json").read_text())), 1)
        self.assertEqual((source / "ranked.json").read_text(), "[1]")


if __name__ == "__main__":
    unittest.main()
