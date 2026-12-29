"""Offline tests; no network access required."""
import tempfile
from pathlib import Path
from decimal import Decimal
import unittest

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


if __name__ == "__main__":
    unittest.main()
