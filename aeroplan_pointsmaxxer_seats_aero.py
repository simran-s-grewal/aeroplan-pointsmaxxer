#!/usr/bin/env python3
"""Aeroplan Pointsmaxxer — Direct, browser-free access to Seats.aero's public MCP search service.

Python 3.10+. No dependencies, login, cookies, or paid API key are needed.
Public access is cached, direct award availability for the next 60 days.
Use only within the service's published access limits.

Examples:
    python aeroplan_pointsmaxxer_seats_aero.py search --origin YYZ --destination JFK,LGA,EWR --programs aeroplan --start 2027-01-02 --end 2027-01-20 --output flights.json
    python aeroplan_pointsmaxxer_seats_aero.py routes --origin YYZ --program aeroplan --output routes.json
    python aeroplan_pointsmaxxer_seats_aero.py capabilities
    python aeroplan_pointsmaxxer_seats_aero.py tools
"""
from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

ENDPOINT = "https://seats.aero/mcp"
INITIAL_PROTOCOL_VERSION = "2025-03-26"


class SeatsAeroError(RuntimeError):
    pass


class SeatsAeroClient:
    """Small MCP Streamable HTTP client using only Python's standard library."""

    def __init__(self, *, timeout: float = 30, delay: float = 0.5):
        if timeout <= 0 or delay < 0:
            raise ValueError("timeout must be positive and delay non-negative")
        self.timeout = timeout
        self.delay = delay
        self.opener = build_opener()
        self.protocol = INITIAL_PROTOCOL_VERSION
        self.session_id: str | None = None
        self.request_id = 0
        self.initialized = False
        self.last_request_at = 0.0

    def _post(self, message: dict[str, Any]) -> dict[str, Any] | None:
        payload = json.dumps(message, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self.protocol,
            "User-Agent": "aeroplan-pointsmaxxer/1.0",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id

        for attempt in range(3):
            wait = self.delay - (time.monotonic() - self.last_request_at)
            if wait > 0:
                time.sleep(wait)
            self.last_request_at = time.monotonic()
            req = Request(ENDPOINT, data=payload, headers=headers, method="POST")
            try:
                with self.opener.open(req, timeout=self.timeout) as response:
                    session_id = response.headers.get("Mcp-Session-Id")
                    if session_id:
                        self.session_id = session_id
                    body = response.read().decode("utf-8")
                    content_type = response.headers.get("Content-Type", "")
                break
            except HTTPError as exc:
                error_body = exc.read().decode("utf-8", errors="replace")[:500]
                if exc.code == 429:
                    retry_after = exc.headers.get("Retry-After", "not provided")
                    raise SeatsAeroError(
                        f"Rate limit reached (HTTP 429); stop and retry later. "
                        f"Retry-After: {retry_after}"
                    ) from exc
                if exc.code in (401, 403):
                    raise SeatsAeroError(
                        f"Access denied (HTTP {exc.code}). This request may "
                        "need authentication or a different access tier."
                    ) from exc
                if exc.code in (500, 502, 503, 504) and attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                raise SeatsAeroError(f"HTTP {exc.code}: {error_body}") from exc
            except (URLError, TimeoutError) as exc:
                if attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                raise SeatsAeroError(f"Network error: {exc}") from exc

        if not body.strip():
            return None  # MCP notifications can return HTTP 202 without a body.
        try:
            if "text/event-stream" in content_type:
                # A server may send multiple events; return the matching RPC response.
                event_data: list[str] = []
                for line in (body + "\n\n").splitlines():
                    if line.startswith("data:"):
                        event_data.append(line[5:].lstrip())
                    elif not line and event_data:
                        data = json.loads("\n".join(event_data))
                        event_data = []
                        if data.get("id") == message.get("id"):
                            return data
                raise SeatsAeroError("No matching RPC response in event stream")
            data = json.loads(body)
            if not isinstance(data, dict):
                raise SeatsAeroError("Expected a JSON-RPC response object")
            return data
        except json.JSONDecodeError as exc:
            raise SeatsAeroError("Seats.aero returned a non-JSON response") from exc

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self.request_id += 1
        rid = self.request_id
        message = {"jsonrpc": "2.0", "id": rid, "method": method,
                   "params": params or {}}
        response = self._post(message)
        if not response:
            raise SeatsAeroError(f"Empty reply to {method}")
        if response.get("id") != rid:
            raise SeatsAeroError("Mismatched JSON-RPC response ID")
        if response.get("error"):
            raise SeatsAeroError(f"{method}: {response['error']}")
        if "result" not in response:
            raise SeatsAeroError(f"Missing result for {method}")
        return response["result"]

    def initialize(self) -> None:
        if self.initialized:
            return
        result = self._rpc("initialize", {
            "protocolVersion": self.protocol,
            "capabilities": {},
            "clientInfo": {"name": "aeroplan-pointsmaxxer", "version": "1.0"},
        })
        self.protocol = result.get("protocolVersion", self.protocol)
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.initialized = True

    def list_tools(self) -> list[dict[str, Any]]:
        self.initialize()
        return self._rpc("tools/list")["tools"]

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        self.initialize()
        result = self._rpc("tools/call", {
            "name": name, "arguments": arguments or {},
        })
        if result.get("isError"):
            raise SeatsAeroError(f"{name}: {result.get('content', result)}")
        if "structuredContent" in result:
            return result["structuredContent"]
        # Some MCP tools return only text; preserve it rather than discarding data.
        content = result.get("content", [])
        if len(content) == 1 and content[0].get("type") == "text":
            try:
                return json.loads(content[0]["text"])
            except (json.JSONDecodeError, KeyError):
                pass
        return result

    def capabilities(self) -> dict[str, Any]:
        return self.call("get_capabilities")

    def _paginate(
        self, tool: str, filters: dict[str, Any], *, item_key: str,
        page_size_key: str, page_size: int, limit: int, offset: int = 0,
    ) -> dict[str, Any]:
        if limit < 1 or offset < 0:
            raise ValueError("limit must be >= 1 and offset must be >= 0")
        results: list[Any] = []
        pages = 0
        start_offset = offset
        next_offset: int | None = offset
        seen_offsets = set()
        metadata: dict[str, Any] = {}
        carriers: dict[str, Any] = {}
        warnings: list[str] = []
        while next_offset is not None and len(results) < limit:
            if next_offset in seen_offsets:
                raise SeatsAeroError("Server returned a repeated pagination offset")
            seen_offsets.add(next_offset)
            # Keep page size consistent for stable pagination.
            page = self.call(tool, {**filters, "offset": next_offset,
                                    page_size_key: min(page_size, limit)})
            if not isinstance(page, dict) or not isinstance(page.get(item_key), list):
                raise SeatsAeroError(f"Unexpected {tool} schema: {str(page)[:500]}")
            pages += 1
            rows = page[item_key]
            consumed = min(len(rows), limit - len(results))
            results.extend(rows[:consumed])
            metadata.update({k: v for k, v in page.items()
                             if k not in (item_key, "offset", "has_more", "next_offset",
                                          "truncated_by", page_size_key,
                                          "operating_carriers", "warnings")})
            if isinstance(page.get("operating_carriers"), dict):
                carriers.update(page["operating_carriers"])
            warning = page.get("warnings")
            if isinstance(warning, str) and warning.strip() and warning.strip() not in warnings:
                warnings.append(warning.strip())
            if consumed < len(rows):
                next_offset += consumed
            elif page.get("has_more"):
                step = page.get("next_offset")
                if not isinstance(step, int) or step <= next_offset:
                    raise SeatsAeroError("Server indicated more results without a valid next offset")
                next_offset = step
            else:
                next_offset = None
        return {
            **metadata,
            **({"operating_carriers": carriers} if carriers else {}),
            **({"warnings": " ".join(warnings)} if warnings else {}),
            "query": filters,
            "retrieved_at": datetime.now(timezone.utc).isoformat(),
            item_key: results,
            "count": len(results),
            "pages": pages,
            "offset": start_offset,
            "has_more": next_offset is not None,
            "next_offset": next_offset,
        }

    def search(
        self, origins: list[str], destinations: list[str],
        start_date: str, end_date: str, *, programs: list[str] | None = None,
        cabin: str | None = None, min_seats: int = 1,
        max_points: int | None = None, max_fees_usd_cents: int | None = None,
        sort: str = "mileage_cost", limit: int = 200, offset: int = 0,
    ) -> dict[str, Any]:
        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        today = date.today()
        if start < today or end < start or end > today + timedelta(days=60):
            raise ValueError("Public search dates must be between today and 60 days ahead")
        if not 1 <= len(origins) <= 100 or not 1 <= len(destinations) <= 100:
            raise ValueError("Specify 1–100 origins and destinations")
        if not 1 <= min_seats <= 9:
            raise ValueError("min_seats must be 1–9")
        if max_points is not None and max_points < 0:
            raise ValueError("max_points cannot be negative")
        if max_fees_usd_cents is not None and max_fees_usd_cents < 0:
            raise ValueError("max_fees_usd_cents cannot be negative")
        filters: dict[str, Any] = {
            "origins": origins, "destinations": destinations,
            "start_date": start_date, "end_date": end_date,
            "min_seats": min_seats, "max_stops": 0,
            "sort": sort, "sort_direction": "asc",
        }
        for key, value in (("programs", programs), ("cabin", cabin),
                           ("max_points", max_points), ("max_fees", max_fees_usd_cents)):
            if value is not None:
                filters[key] = value
        return self._paginate("get_flights", filters, item_key="flights",
                              page_size_key="max_results", page_size=50,
                              limit=limit, offset=offset)

    def routes(self, *, origin: str | None, destination: str | None,
               program: str | None, limit: int = 200, offset: int = 0) -> dict[str, Any]:
        filters = {k: v for k, v in {
            "origin": origin, "destination": destination, "mileage_program": program
        }.items() if v is not None}
        if len(filters) != 2:
            raise ValueError("routes requires exactly two of --origin, --destination, --program")
        return self._paginate("list_routes", filters, item_key="routes",
                              page_size_key="limit", page_size=100,
                              limit=limit, offset=offset)


def comma_list(value: str) -> list[str]:
    return [x.strip() for x in value.split(",") if x.strip()]


def airport_list(value: str) -> list[str]:
    values = comma_list(value.upper())
    if not values or any(not code.isalpha() or not 3 <= len(code) <= 5 for code in values):
        raise argparse.ArgumentTypeError("Use comma-separated airport or Seats.aero meta codes")
    return values


def program_list(value: str) -> list[str] | None:
    return None if value.lower() == "all" else comma_list(value.lower())


def add_output(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-o", "--output", type=Path, help="Save output to a file; otherwise stdout")
    parser.add_argument("--format", choices=("json", "csv"), default="json")


def write_output(data: Any, output: Path | None, format_: str, item_key: str | None) -> None:
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
    if format_ == "json":
        serialized = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        if output:
            output.write_text(serialized, encoding="utf-8")
        else:
            print(serialized, end="")
        return
    if not item_key or not isinstance(data, dict):
        raise ValueError("CSV output is only supported for searches and routes")
    rows = data[item_key]
    fields = list(dict.fromkeys(key for row in rows for key in row))
    handle = output.open("w", encoding="utf-8", newline="") if output else sys.stdout
    try:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: json.dumps(value, ensure_ascii=False)
                             if isinstance(value, (dict, list)) else value
                             for key, value in row.items()})
    finally:
        if output:
            handle.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--delay", type=float, default=0.5,
                        help="Minimum seconds between HTTP requests (default: 0.5)")
    sub = parser.add_subparsers(dest="command", required=True)

    search = sub.add_parser("search", help="Search public cached award flights")
    search.add_argument("--origin", required=True, type=airport_list)
    search.add_argument("--destination", required=True, type=airport_list)
    search.add_argument("--start", default=date.today().isoformat(), help="YYYY-MM-DD")
    search.add_argument("--end", help="YYYY-MM-DD; defaults to 30 days after start, capped at 60 days ahead")
    search.add_argument("--programs", "--program", type=program_list, default=["aeroplan"],
                        help="Comma-separated loyalty programs or 'all' (default: aeroplan)")
    search.add_argument("--cabin", choices=("economy", "premium", "business", "first"))
    search.add_argument("--min-seats", type=int, default=1)
    search.add_argument("--max-points", type=int)
    search.add_argument("--max-fees-usd-cents", type=int, help="E.g. 10000 = USD $100")
    search.add_argument("--sort", default="mileage_cost",
                        choices=("mileage_cost", "departure_time", "duration_minutes", "taxes", "stops"))
    search.add_argument("--limit", type=int, default=200, help="Total results, paginated automatically")
    search.add_argument("--offset", type=int, default=0, help="Resume from a previous next_offset")
    add_output(search)

    routes = sub.add_parser("routes", help="Discover tracked routes")
    routes.add_argument("--origin", type=str.upper)
    routes.add_argument("--destination", type=str.upper)
    routes.add_argument("--program", type=str.lower)
    routes.add_argument("--limit", type=int, default=200)
    routes.add_argument("--offset", type=int, default=0)
    add_output(routes)

    details = sub.add_parser("details", help="Retrieve cached itinerary and booking instructions")
    details.add_argument("flight_ref")
    details.add_argument("--seats", type=int, default=1)
    add_output(details)

    for command in ("capabilities", "tools"):
        add_output(sub.add_parser(command))

    args = parser.parse_args()
    try:
        client = SeatsAeroClient(timeout=args.timeout, delay=args.delay)
        item_key = None
        if args.command == "search":
            end = args.end or min(date.fromisoformat(args.start) + timedelta(days=30),
                                  date.today() + timedelta(days=60)).isoformat()
            data = client.search(args.origin, args.destination, args.start, end,
                programs=args.programs, cabin=args.cabin, min_seats=args.min_seats,
                max_points=args.max_points, max_fees_usd_cents=args.max_fees_usd_cents,
                sort=args.sort, limit=args.limit, offset=args.offset)
            item_key = "flights"
        elif args.command == "routes":
            data = client.routes(origin=args.origin, destination=args.destination,
                                 program=args.program, limit=args.limit, offset=args.offset)
            item_key = "routes"
        elif args.command == "details":
            data = client.call("get_flight_details", {"flight_ref": args.flight_ref, "seats": args.seats})
        elif args.command == "capabilities":
            data = client.capabilities()
        else:
            data = client.list_tools()
        write_output(data, args.output, args.format, item_key)
        if item_key:
            print(f"Retrieved {data['count']} {item_key} across {data['pages']} page(s)."
                  + (f" More available; next offset: {data['next_offset']}." if data["has_more"] else ""),
                  file=sys.stderr)
        return 0
    except (SeatsAeroError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
