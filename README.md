## AI-free TL;DR - Maximize the CPP of your Aeroplan points
This scraper gets the points redemption value of flights leaving from your origin airport going anywhere, and then pulls Google Flights data for that exact flight and calculates the CPP (cents per point). It then prints out a ranked report of the best possible redemption value for you to maximize your points.

Here's an example of the output:

| Rank | CPP | Route | Date | Flight | Cabin | Points | Taxes CAD | Cash CAD |
|---:|---:|---|---|---|---|---:|---:|---:|
| 1 | 9.38¢ | YYZ-FRA | 2026-12-30 | AC842 | business | 99,991 | 79.62 | 9463.00 |
| 2 | 7.60¢ | YYZ-PTY | 2026-12-30 | CM471 | economy | 12,500 | 120.42 | 1071.00 |
| 3 | 6.96¢ | YYZ-PVG | 2026-12-30 | AC27 | premium | 147,842 | 79.62 | 10369.00 |

(for context, anything above 3.50¢ per point is great value. 6.00+¢ is insane)

Limitations:
1. No connecting flights - seats.aero only exposes direct flights.
2. No round trips - seats.aero forces you to search for each direction individually.
3. seats.aero only supports a 60-day lookup window in its free tier. If you want more than 60 days you need to pay for API access.
4. seats.aero only allows 1000 API calls per day per ip. That's about enough for 1 origin airport for the whole 60 days.


# Aeroplan Pointsmaxxer

A browser-free Python pipeline for finding award seats departing one or more
origin airports, matching the same actual flight to a cash fare, and ranking the returns in
Canadian cents per airline point (CPP).

- **Award source:** Seats.aero's public MCP HTTP endpoint (the included
  `aeroplan_pointsmaxxer_seats_aero.py`).
- **Cash source:** Fli (`flights==0.11.1`), which calls Google Flights directly.
- **Defaults:** YYZ, Aeroplan, every tracked destination, all cabins, one adult,
  one-way nonstop itineraries, and the next seven days.
- **No API keys, web browser, Playwright, or Selenium.**

## Install

Requires Python 3.10 or later (tested with Python 3.12).

```bash
cd aeroplan-pointsmaxxer
python3 -m venv venv
source venv/bin/activate
python -m pip install -r requirements.txt
```

## Run

Start with one day so you can see whether pricing and matching work on your machine:

```bash
python aeroplan_pointsmaxxer.py --origin YYZ --days 1 --max-cash-searches 250
```

All tracked destinations are discovered automatically, rather than maintained in a
hard-coded airport list.

### Scan multiple origin airports

Use a comma-separated list (or repeat the `--origin` / `--origins` option).
The default is still YYZ when no origin is specified. For Toronto-area airports:

```bash
python aeroplan_pointsmaxxer.py \
  --origins YYZ,YHM,YTZ \
  --days 7 \
  --programs aeroplan \
  --max-points 128000 \
  --max-cash-searches 2000 \
  --output-dir output/toronto-area
```

Each origin gets its own route discovery and award queries, then all award
itineraries are combined into one CPP ranking. The exact origin remains part of
every cash search and match key. If an origin has no tracked routes for the
selected program, it is recorded as `no_tracked_routes` and the other airports
are still searched. A rate limit or failed query stops further award calls and
marks unsearched origins explicitly. The award and cash call budgets are shared
across the entire run, not reset for each airport.

`--destinations` applies the same selected destinations to every origin,
intersected with that origin's tracked routes and excluding self-routes.
Untracked requested routes are reported in per-origin coverage and are not
submitted to the flight search endpoint. Omitting the filter uses all the
individually discovered routes for each airport.

Scan next week, using your 128,000-point budget, all cabins, and a larger cash
search budget:

```bash
python aeroplan_pointsmaxxer.py \
  --origin YYZ \
  --days 7 \
  --programs aeroplan \
  --max-points 128000 \
  --max-cash-searches 2000 \
  --output-dir output/weekly
```

A large scan can take minutes or longer. A search is made once per unique
origin/destination/date/cabin/stop-count group, not once per award itinerary.
The default budget is 250 **new** Fli searches per run. If you hit a budget,
re-run with the same filters within the cache TTL (six hours by default) to
process further groups without re-fetching the completed ones. A partial scan
returns exit code 2 and is explicitly identified in the summary. It is not a
global best-deals list. A complete scan returns 0 and a fatal error returns 1.

Limit the search to specific destinations, a cabin, or departure dates:

```bash
python aeroplan_pointsmaxxer.py \
  --destinations EWR,JFK,LGA \
  --start 2027-01-15 --end 2027-01-15 \
  --cabin economy
```

Use dates inside the current 60-day free search horizon; the date above is an
example used during testing on December 29, 2026. Alternatives include
`--cabin premium`, `--cabin business`, and `--cabin first`. To include multiple
mileage programs use e.g. `--programs aeroplan,flyingblue`.

## How matching works

1. Discover tracked destination airports per selected origin and mileage program.
2. Batch destinations and exhaust Seats.aero pages until the call budget,
   rate limit, or endpoint failure is reached. Keep the partial data if
   a budget or API error interrupts the search.
3. Group returned awards by current origin, destination, departure's **local**
   calendar date, cabin, and stops. Cash search requests one adult in CAD.
4. Index each returned Fli itinerary using the exact group above **plus its
   ordered airline-prefixed flight number(s)**. Airport codes are taken from
   the returned itinerary, not assumed from the query.
5. Compare that exact key. A codeshare with a different flight identifier,
   a different airport, day, cabin or stop count cannot qualify. We normalize
   case, whitespace, and leading zeroes (e.g. AC 01508 = AC1508). If multiple
   different departures have the same key, require the exact award departure
   time to resolve ambiguity; then choose the lowest verified CAD fare.
6. Exclude missing prices, unknown cabin, ambiguous flight numbers and
   unconvertible award taxes from rankings. Write their award records and
   rejection reasons to `unmatched.json`.
7. Calculate CPP using **cash fare including taxes** and award taxes in the
   same currency:

```text
cpp = (cash_fare_cad - award_taxes_cad) / award_points * 100
```

Sort descending by the unrounded CPP, with smaller point costs as a tiebreaker.
Negative CPP is valid: it means the award taxes alone exceed the cash fare.

Awards are cached availability from Seats.aero, and Fli prices are search
quotes. Neither establishes final booking availability. Fare bundles, bags,
refundability, and other benefits can also differ even for the same flight and
cabin. Observed taxes in a non-CAD currency are **not** silently treated as CAD.
Supply a current, verified exchange rate as CAD per one unit of that currency:

```bash
python aeroplan_pointsmaxxer.py --programs aeroplan,flyingblue --fx USD=1.38 --fx EUR=1.50
```

These FX values are examples, not current quotes. CPP always refers to
the airline program's points. Comparing credit-card points across programs
with different transfer ratios would be an additional normalization.

## Outputs

Each execution writes a new timestamped folder under `output/` by default.

| File | Description |
| --- | --- |
| `destinations.json` | Unique discovered or manually selected destination airports |
| `routes_by_origin.json` | Exact discovered/selected destinations per origin, or null if discovery was interrupted |
| `awards.json` | Award records, even if cash retrieval is incomplete |
| `cash_quotes.json` | Normalized Fli results for queried groups |
| `ranked.csv` | Exact matches, sorted by CPP (six decimal places) |
| `ranked.json` | Same rankings with full precision for further processing |
| `unmatched.json` | Unranked award records and explicit rejection reasons |
| `summary.json` | Combined and per-origin coverage, budgets, cache hits, errors, and completion state |

Successful responses are stored in the local SQLite cache
`.cache/aeroplan_pointsmaxxer.sqlite3` (default age limit: 6 hours). To bypass cached data,
use `--cache-hours 0`. To create a separate cache, use `--cache path/to/cache.sqlite3`.

## Resume a long scan on Raspberry Pi

Run from the repository directory inside tmux with the original SQLite file
and the original output directory. For the December 29 scan, use this command.

```bash
source venv/bin/activate
set -o pipefail
python -u aeroplan_pointsmaxxer.py \
  --resume-from output/comprehensive \
  --cache-hours 24 --max-cash-searches 15000 \
  --cash-request-delay 2 --cash-retries 2 \
  --cash-backoff-base 5 --cash-backoff-max 60 \
  2>&1 | tee -a scanner.log
```

This reads the completed award snapshot from `summary.json`, `routes_by_origin.json`
and `awards.json`. It makes **zero Seats.aero calls**. The snapshot determines
origins, destinations, dates, programs, points limit and cabin, even after
midnight. It freezes award availability, so confirm availability before booking.
Past departures can still match valid cached quotes. Missing past fares are
marked `past_departure`. Start a fresh scan for updated awards.

For a small smoke test, add `--retry-failed-only` and replace the budget with
`--max-cash-searches 3`. This uses `cash_search_failed` rows in the source
`unmatched.json`. It also includes all still-valid cash hits in the rankings.
Omit the small budget to retry all failures within the usual budget. Omit
`--retry-failed-only` to also work through groups never attempted. You can
reuse the same original snapshot each time. To select failures from a newer
run, point `--resume-from` at that run.

Press Ctrl-C once or send SIGTERM and allow time for the current request or
backoff and file writes. Each successful response commits immediately to
SQLite. Cash quotes stream to disk. Reports use temporary files and rename
on completion. The default output directory is timestamped. A nonempty
`--output-dir` gets a new timestamped child so previous results survive.
Power loss or SIGKILL can leave temporary files. Reuse the last completed
award snapshot or repeat the original command with **explicit dates** and
the same batch size if awards were interrupted. A fresh award search must
still fit the public window. The original award and cash cache keys are
unchanged. `--award-cache-hours` and `--cash-cache-hours` independently
override `--cache-hours` for live searches. Expired entries are refreshed
on demand. A snapshot intentionally bypasses award expiration.

## How cash failures are handled

In [Fli 0.11.1](https://github.com/punitarani/fli/blob/v0.11.1/fli/search/flights.py),
the session warning concerns booking options. This scanner uses the one-way
fetch path with session capture off. The separate parse exception means the
decoded Google search page did not have the expected flight buckets at
positions 2 and 3, or a bucket lacked its row array. The original logs cannot
distinguish throttling from incomplete data or a layout change.
[Issue 276](https://github.com/punitarani/fli/issues/276) describes an error
envelope that can masquerade as empty inventory. An envelope alone does
not establish an HTTP 429.

The adapter in `cash_search.py` checks the page before Fli parses rows.
It requires an explicit row array, accepts empty lists, and defers ambiguous
shapes, including two absent buckets. It records only structural types and
lengths, status and retry metadata. It uses private functions from the pinned
release. Retest before upgrading. Fli may omit individual undecodable rows
or return only a subset of Google fares. Its segment model requires airport
enum members. Missing codes such as DJT are skipped locally without airport
substitution, retries or budget use.

- Each new one-way search attempt, including retries, counts against
  `--max-cash-searches`. Cache hits are free. Fli handles missing pages and
  verification through its native recovery loop. Each extra GET counts
  against both the group retry limit and the scan budget. The adapter
  disables duplicate HTTP retries while retaining Fli's limiter and timeouts. HTTP
  redirects within one GET are part of the same attempt.
- The default interval between starts is two seconds (`--cash-delay` or
  `--cash-request-delay`, minimum 0.5). At two seconds, 10,802 uncached
  groups take at least six hours. Allow extra time for retries and I/O.
- Timeouts, connection failures, transient HTTP errors, error envelopes and
  malformed pages share two retries by default. Native page retries use
  Fli's timing plus the scanner's minimum interval and appear as `fli_retry`.
  For scanner retries the wait is randomly selected
  between half and all of the current ceiling. The ceiling starts at five
  seconds and doubles up to 60. Set `--cash-retries 0` for one attempt.
- A failed group is deferred after exhausting retries. Five consecutive
  exhausted transient groups stop new requests. Cached hits and permanent
  group errors do not affect that streak. HTTP 429, persistent verification, unsupported clients, access denials, certificate
  problems or unexpected exceptions stop new searches immediately. A
  Retry-After deadline persists in SQLite across runs. A wait above the
  backoff cap stops the run instead of retrying early. Respect the deadline
  and investigate access errors before restarting. Cached groups still run.

### Reading summary.json

`cash_groups_processed` includes cache hits and valid empty results.
`cash_groups_attempted` counts distinct groups with a new attempt.
`cash_new_searches` includes `cash_retried_requests`. Unattempted groups
exclude cache hits and include local rejections. Processed, permanently
failed and deferred groups sum to the total. Deferred includes skipped
work. `cash_errors` lists individual failures, including recovered attempts,
with query, attempt (zero for preflight), category, HTTP status, shape and
decision. Rate-limit and malformed counters count events. Empty results and
unsupported airports count groups. `matched` and `exact_matches` count ranked
awards. A valid empty group can produce `no_exact_flight_match`. Missing cash
data is a separate failure. Check `cash_scan_stop_reason`, `unmatched_by_reason`
and `complete` before comparing rankings across runs.

## Access limits & practical constraints

Public Seats.aero MCP access is limited to cached departures within 60 days.
Its public flight search is nonstop-only; this scanner cannot retrieve
connecting award itineraries or results outside the public horizon. The adapter
stops on authentication and rate-limit errors. The default Seats.aero budget
is 600 new tool calls per run (including route discovery), configurable up to
900 to leave room below the published 1,000-per-IP daily limit. If you already
used some of the quota with other clients, a scan may stop earlier.

Fli is an unofficial Google Flights client; its underlying data access can
change. The scanner spaces new searches at least two seconds apart by default,
stops on rate limits/access errors or repeated failures, and retains partial
results. No attempt is made to bypass access restrictions.

## Tests

```bash
python -m unittest -v
```

The offline tests cover multi-origin route discovery, shared call budgets,
exact identity keys, cabin verification, departure
ambiguity, currency handling, CPP math, pagination, grouping, caching, and
budget/resumption behavior.

### Live tests (December 29, 2026)

- A three-origin YYZ/YHM/YTZ search to LGA matched all 13 available economy
  awards (8 from YYZ, 5 from YTZ) through two cash groups. YHM had no tracked
  Aeroplan routes and was skipped without an error. See
  `examples/live_multi_origin_rankings.csv` and `examples/live_multi_origin_summary.json`.
- A single-date YYZ-EWR economy search matched 13 out of 13 awards through one
  Fli search.
- A YYZ-LHR all-cabin search matched all six economy, premium economy and business
  awards through three Fli searches, confirming that cabin matching works.
  See `examples/live_cabin_rankings.csv`.
- A one-date, all-destinations award scan discovered 170 tracked Aeroplan
  destinations and retrieved 435 awards across 90 destinations with availability.
  Those awards formed 187 cash groups. A deliberately capped test queried
  eight groups and ranked all 43 awards in those groups; 392 awards in unqueried
  groups were preserved as unmatched `cash_budget_exhausted`. See
  `examples/live_partial_rankings.csv` and `examples/live_partial_summary.json`.
  Those are historical test results, not a complete scan or a live fare quote.

### Upstream documentation

- Seats.aero public MCP: https://developers.seats.aero/reference/mcp-overview
- Fli: https://github.com/punitarani/fli
- Fli Python API: https://punitarani.github.io/fli/python/quickstart/
