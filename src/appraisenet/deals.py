"""Find new and used vehicles and compare asking prices against nearby listings."""
from __future__ import annotations

import csv
import json
import re
import sqlite3
import sys
from argparse import ArgumentParser, Namespace
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from statistics import median
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from . import deal_rating, deal_tracking, dealer_evidence, dealer_inventory
from .env import env

MARKETCHECK_URL = "https://api.marketcheck.com/v2/search/car/active"
CSV_COLUMNS = {"vin", "year", "make", "model", "trim", "drivetrain", "price", "mileage", "distance_miles"}
MILEAGE_WINDOW = 25_000
MILEAGE_DEPRECIATION_PER_MILE = 0.13
MIN_COMPS = 3
MARKETCHECK_RADIUS = 100
DEFAULT_RADIUS = 150
INNER_RADIUS = 100
DEALER_DIRECTORY = "https://texasdmv.my.salesforce-sites.com/dealers/motorvehicledealerliststaging"
TOYOTA_DEALER_LOCATOR = "https://www.toyota.com/dealers/"
AUTOSXCHANGE_MCP = "https://autos-xchange.com/api/mcp"
DEFAULT_ROSTER = Path("configs/austin-toyota-dealers.json")
DEFAULT_HISTORY = Path("data/austin-deals.sqlite3")
DEFAULT_LICENSED_ROSTER = Path("data/austin-licensed-dealers.json")
PRICE_BUCKETS = ((0.0, 24_999.99), (25_000.0, 32_999.99), (33_000.0, float("inf")))
MIN_BUCKET_SPAN = 2_000.0
AUTOSXCHANGE_DELAY = 0.21
AUTOSXCHANGE_RETRIES = 3

DRIVETRAIN_PATTERNS = (
    (re.compile(r"\b(?:4WD|4x4|Four[- ]Wheel Drive)\b", re.I), "4WD"),
    (re.compile(r"\b(?:AWD|All[- ]Wheel Drive)\b", re.I), "AWD"),
    (re.compile(r"\b(?:2WD|RWD|4x2|Rear[- ]Wheel Drive)\b", re.I), "2WD"),
)
CAB_BED_PATTERNS = (
    (re.compile(r"\bCrewMax\b", re.I), "CrewMax"),
    (re.compile(r"\bDouble Cab\b", re.I), "Double Cab"),
    (re.compile(r"\bAccess Cab\b", re.I), "Access Cab"),
    (re.compile(r"\bXtraCab\b", re.I), "XtraCab"),
    (re.compile(r"\b(?:6\s*(?:ft|'|foot)|Long Bed|LB)\b", re.I), "Long Bed"),
    (re.compile(r"\b(?:5\s*(?:ft|'|foot)|Short Bed|SB)\b", re.I), "Short Bed"),
)
POWERTRAIN_PATTERNS = (
    (re.compile(r"\b(?:i-FORCE\s*MAX|Hybrid)\b", re.I), "Hybrid"),
    (re.compile(r"\b(?:6[- ]Speed Manual|Manual)\b", re.I), "Manual"),
    (re.compile(r"\bV8\b", re.I), "V8"),
    (re.compile(r"\bV6\b", re.I), "V6"),
)


def extract_drivetrain(text: str, explicit: str = "") -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    for pattern, label in DRIVETRAIN_PATTERNS:
        if pattern.search(text or ""):
            return label
    return ""


def extract_specs(text: str) -> tuple[str, str]:
    cab_bed = " ".join(label for pattern, label in CAB_BED_PATTERNS if pattern.search(text or ""))
    powertrain = " ".join(label for pattern, label in POWERTRAIN_PATTERNS if pattern.search(text or ""))
    return cab_bed, powertrain


@dataclass(frozen=True)
class Listing:
    vin: str
    year: int
    make: str
    model: str
    trim: str
    drivetrain: str
    price: float
    mileage: int | None
    distance_miles: float
    dealer: str
    url: str
    condition: str = "used"
    price_evidence: str = ""
    availability: str = ""
    history_url: str = ""
    certified: bool = False
    dealer_zip: str = ""
    title_status: str = ""
    accident_history: str = ""
    history_report_available: bool = False
    upgrades: tuple[str, ...] = ()
    cab_bed: str = ""
    powertrain: str = ""

    @classmethod
    def from_row(cls, row: dict) -> Listing:
        condition = str(row.get("condition") or "used").strip().casefold()
        certified = condition in {"certified", "cpo"} or row.get("certified") is True
        if certified:
            condition = "used"
        if condition not in {"new", "used", "unknown"}:
            raise ValueError("condition must be new, used, certified, or unknown")
        year = int(row["year"])
        mileage = None if condition != "used" and row["mileage"] in ("", None) else int(row["mileage"])
        price, distance = float(row["price"]), float(row["distance_miles"])
        vin = str(row["vin"] or "").strip().upper()
        make, model = (str(row[key] or "").strip() for key in ("make", "model"))
        if not vin or not make or not model or year < 1900 or (mileage is not None and mileage < 0):
            raise ValueError("missing or invalid VIN, make, model, year, or mileage")
        if not isfinite(price) or not isfinite(distance) or price <= 0 or distance < 0:
            raise ValueError("invalid price or distance")
        title_text = str(row.get("title") or row.get("name") or "")
        trim_text = str(row["trim"] or "").strip()
        spec_text = f"{title_text} {trim_text}".strip()
        drivetrain = extract_drivetrain(spec_text, str(row.get("drivetrain") or ""))
        cab_bed, powertrain = extract_specs(spec_text)
        explicit_upgrades = deal_rating.read_upgrades(row.get("upgrades"))
        if not explicit_upgrades and spec_text:
            explicit_upgrades = deal_rating.title_upgrades(spec_text)
        return cls(vin, year, make, model, trim_text,
                   drivetrain, price, mileage, distance,
                   str(row.get("dealer") or ""), str(row.get("url") or ""), condition,
                   str(row.get("price_evidence") or "CSV advertised price"),
                   str(row.get("availability") or ""), str(row.get("history_url") or ""), certified,
                   str(row.get("dealer_zip") or "")[:5], str(row.get("title_status") or "").strip(),
                   str(row.get("accident_history") or "").strip(), row.get("history_report_available") is True,
                   explicit_upgrades,
                   str(row.get("cab_bed") or cab_bed).strip(),
                   str(row.get("powertrain") or powertrain).strip())

    @property
    def comparison_key(self) -> tuple:
        trim = deal_rating.base_trim(self.trim)
        drive = self.drivetrain.casefold().strip()
        drive = {"4x4": "4wd", "four-wheel drive": "4wd", "2wd": "rwd", "4x2": "rwd", "rear-wheel drive": "rwd"}.get(drive, drive)
        return (self.make.casefold(), self.model.casefold(), self.year, self.condition, trim, drive)


def read_csv(path: Path) -> list[Listing]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = csv.DictReader(handle)
        missing = CSV_COLUMNS - set(rows.fieldnames or ())
        if missing:
            raise ValueError(f"CSV is missing columns {', '.join(sorted(missing))}")
        listings = []
        for row in rows:
            try:
                listings.append(Listing.from_row(row))
            except (ValueError, TypeError) as exc:
                raise ValueError(f"CSV line {rows.line_num}: {exc}") from exc
    return listings


def marketcheck_page(params: dict) -> dict:
    try:
        with urlopen(f"{MARKETCHECK_URL}?{urlencode(params)}", timeout=20) as response:
            return json.load(response)
    except HTTPError as exc:
        if exc.code == 429:
            raise ValueError("MarketCheck rejected the request at its rate or monthly quota limit.") from None
        raise ValueError(f"MarketCheck returned HTTP {exc.code}. Check the API key, plan access, or rate limit.") from None
    except (URLError, TimeoutError, ValueError):
        raise ValueError("Could not read MarketCheck inventory. Check your connection and retry.") from None


def fetch_marketcheck(key: str, args: Namespace) -> list[Listing]:
    page_size = 50
    params = dict(api_key=key, make=args.make, model=",".join(args.model),
                  zip=args.zip, radius=args.radius, has_price="true", rows=page_size)
    if args.condition != "all":
        params["car_type"] = args.condition
    listings = []
    skipped = 0
    for start in range(0, 10_000, page_size):
        if start:
            sleep(0.21)
        payload = marketcheck_page({**params, "start": start})
        if (not isinstance(payload, dict) or not isinstance(payload.get("listings"), list)
                or not isinstance(payload.get("num_found"), int)):
            raise ValueError("MarketCheck returned an unexpected inventory response.")
        for item in payload["listings"]:
            try:
                build = item.get("build") or {}
                condition = item["inventory_type"]
                if condition not in {"new", "used"}:
                    raise ValueError("unknown inventory type")
                listings.append(Listing.from_row({
                    **build, "trim": build.get("trim"), "drivetrain": build.get("drivetrain"),
                    "vin": item.get("vin"), "price": item.get("price"), "mileage": item.get("miles"),
                    "distance_miles": item.get("dist"), "dealer": (item.get("dealer") or {}).get("name"),
                    "url": item.get("vdp_url"), "condition": condition,
                    "dealer_zip": (item.get("dealer") or {}).get("zip"),
                    "upgrades": item.get("high_value_features"),
                    "price_evidence": "MarketCheck advertised price", "certified": item.get("is_certified") == 1,
                    "availability": "in transit" if item.get("in_transit") else "",
                    "title_status": "clean reported by feed" if item.get("carfax_clean_title") is True
                    else "clean title unconfirmed",
                }))
            except (AttributeError, KeyError, ValueError, TypeError):
                skipped += 1
        if start + page_size >= payload["num_found"]:
            break
        if len(payload["listings"]) < page_size:
            raise ValueError("MarketCheck returned an incomplete inventory page. Retry the search.")
    else:
        raise ValueError("MarketCheck has more than 10,000 matches. Reduce the radius or select one model.")
    if skipped:
        print(f"Skipped {skipped} MarketCheck listings with incomplete or invalid data.", file=sys.stderr)
    return listings


@dataclass(frozen=True)
class Deal:
    listing: Listing
    comp_count: int
    reference_price: float | None
    discount_pct: float | None
    benchmark: str = "median"


def within_budget(row: Listing, args: Namespace) -> bool:
    return row.price < args.budget and (
        args.max_mileage is None or (row.mileage is not None and row.mileage <= args.max_mileage)
    )


def sort_deals(results: list[Deal]) -> list[Deal]:
    return sorted(results, key=lambda result: (
        result.listing.title_status.casefold() in deal_rating.BRANDED_TITLES,
        result.discount_pct is None, -(result.discount_pct or 0),
        result.listing.price, result.listing.distance_miles,
    ))


def autosxchange_call(name: str, params: dict) -> dict:
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": name, "arguments": params}}
    body = json.dumps(message).encode()
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    for attempt in range(AUTOSXCHANGE_RETRIES):
        request = Request(AUTOSXCHANGE_MCP, body, headers)
        try:
            with urlopen(request, timeout=20) as response:
                result = json.load(response)["result"]
            if result.get("isError"):
                raise ValueError("listing search failed")
            payload = result["structuredContent"]
            if not isinstance(payload, dict):
                raise ValueError("invalid response")
            return payload
        except HTTPError as exc:
            if exc.code in (429, 502, 503, 504) and attempt + 1 < AUTOSXCHANGE_RETRIES:
                backoff = AUTOSXCHANGE_DELAY * (2 ** (attempt + 1))
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                if retry_after:
                    try:
                        backoff = max(backoff, min(30.0, float(retry_after) + 0.25))
                    except ValueError:
                        pass
                sleep(backoff)
                continue
            raise ValueError("Could not read AutosXchange inventory. Retry or use --links for public searches.") from None
        except (TimeoutError, URLError):
            if attempt + 1 < AUTOSXCHANGE_RETRIES:
                sleep(AUTOSXCHANGE_DELAY * (2 ** (attempt + 1)))
                continue
            raise ValueError("Could not read AutosXchange inventory. Retry or use --links for public searches.") from None
        except (OSError, AttributeError, KeyError, TypeError, ValueError):
            raise ValueError("Could not read AutosXchange inventory. Retry or use --links for public searches.") from None
    raise ValueError("Could not read AutosXchange inventory. Retry or use --links for public searches.")


def autosxchange_page(params: dict) -> dict:
    payload = autosxchange_call("search_listings", params)
    if not isinstance(payload.get("results"), list) or not isinstance(payload.get("total"), int):
        raise ValueError("AutosXchange returned an unexpected inventory response.")
    return payload


def fetch_autosxchange(args: Namespace, audit: list[dict]) -> list[Deal]:
    results = fetch_autosxchange_radius(args, args.radius, audit)
    if args.radius > INNER_RADIUS and any(query["status"] == "partial" for query in audit):
        for deal in fetch_autosxchange_radius(args, INNER_RADIUS, audit).values():
            results.setdefault(deal.listing.vin, deal)
    return list(results.values())


def _autosxchange_query(
    args: Namespace,
    radius: int,
    model: str,
    condition: str,
    results: dict[str, Deal],
    *,
    price_min: float | None = None,
    price_max: float | None = None,
) -> tuple[int, int | None, str | None]:
    params = dict(make=args.make, model=model, condition=condition, zip=args.zip,
                  radius_mi=radius, price_max=price_max if price_max is not None else args.budget - 0.01,
                  limit=25, sort="newest")
    if price_min is not None and price_min > 0:
        params["price_min"] = price_min
    if args.max_mileage is not None:
        params["miles_max"] = args.max_mileage
    fetched, total = 0, None
    failure = None
    for page in range(1, 5):
        if page > 1 or price_min is not None:
            sleep(AUTOSXCHANGE_DELAY)
        try:
            payload = autosxchange_page({**params, "page": page})
        except ValueError as exc:
            failure = str(exc)
            break
        total = payload["total"]
        batch = payload["results"]
        fetched += len(batch)
        for item in batch:
            try:
                seller = item["seller"]
                if seller["type"] != "dealer":
                    continue
                row = Listing.from_row({
                    **item, "condition": item.get("condition") or "unknown",
                    "mileage": item.get("miles"), "distance_miles": item.get("distanceMi"),
                    "drivetrain": item.get("drivetrain") or "", "dealer": seller.get("name"),
                    "url": item["listingUrl"], "price_evidence": "AutosXchange advertised price",
                    "history_url": item.get("historyUrl"),
                    "dealer_zip": (item.get("location") or {}).get("zip"),
                    "history_report_available": item.get("carfaxAvailable"),
                    "upgrades": deal_rating.title_upgrades(f"{item.get('title') or ''} {item.get('trim') or ''}"),
                })
                if (row.condition not in {condition, "unknown"} or row.distance_miles > radius
                        or not within_budget(row, args)):
                    continue
                comparable_n = int(item.get("comparable_n") or 0)
                value = float(item.get("market_value") or 0)
                scored = item.get("deal_tier") and comparable_n >= MIN_COMPS and isfinite(value) and value > 0
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
            deal = Deal(row, comparable_n, value if scored else None,
                        100 * (value - row.price) / value if scored else None,
                        "AutosXchange market value")
            previous = results.get(row.vin)
            if previous is None or row.price < previous.listing.price:
                results[row.vin] = deal
        if fetched >= payload["total"] or not batch:
            break
    return fetched, total, failure


def _autosxchange_partition(
    args: Namespace,
    radius: int,
    model: str,
    condition: str,
    results: dict[str, Deal],
    lo: float,
    hi: float,
    parent_total: int,
    depth: int = 0,
) -> tuple[int, int, str | None, bool]:
    fetched, total, failure = _autosxchange_query(args, radius, model, condition, results,
                                                  price_min=lo, price_max=hi)
    if failure or total is None:
        return fetched, total or 0, failure, False
    if fetched < total and total < parent_total and hi - lo >= MIN_BUCKET_SPAN and depth < 3:
        mid = round((lo + hi) / 2, 2)
        f1, t1, e1, p1 = _autosxchange_partition(args, radius, model, condition, results, lo, mid, total, depth + 1)
        f2, t2, e2, p2 = _autosxchange_partition(args, radius, model, condition, results, round(mid + 0.01, 2), hi, total, depth + 1)
        return f1 + f2, t1 + t2, e1 or e2, p1 or p2
    return fetched, total, None, fetched < total


def fetch_autosxchange_radius(args: Namespace, radius: int, audit: list[dict]) -> dict[str, Deal]:
    results: dict[str, Deal] = {}
    conditions = ("new", "used") if args.condition == "all" else (args.condition,)
    top_price = args.budget - 0.01
    for model in args.model:
        for condition in conditions:
            slice_results: dict[str, Deal] = {}
            fetched, total, failure = _autosxchange_query(args, radius, model, condition, slice_results)
            still_partial = total is not None and fetched < total
            if not failure and still_partial:
                # Partition by price bucket when the 100-listing ceiling truncates a model/condition query.
                buckets = [(lo, min(hi, top_price)) for lo, hi in PRICE_BUCKETS if lo < top_price]
                still_partial = False
                bucket_fetched = 0
                for lo, hi in buckets:
                    bf, _, bfail, bpartial = _autosxchange_partition(
                        args, radius, model, condition, slice_results, lo, hi, total,
                    )
                    bucket_fetched += bf
                    if bfail:
                        failure = bfail
                    if bpartial:
                        still_partial = True
                fetched = max(fetched, len(slice_results)) if bucket_fetched else fetched
            for vin, deal in slice_results.items():
                previous = results.get(vin)
                if previous is None or deal.listing.price < previous.listing.price:
                    results[vin] = deal
            status = ("failed" if failure and not fetched
                      else "partial" if failure or still_partial
                      else "complete")
            audit.append(dict(source="AutosXchange", condition=condition, model=model, radius_miles=radius,
                              retrieved=fetched, total=total, status=status, error=failure))
            print(f"AutosXchange {condition} {model} within {radius} mi: {fetched} of {total if total is not None else '?'} "
                  "provider matches retrieved.")
            if failure:
                print(f"  {failure}")
            elif still_partial:
                print("  The public feed limits pagination. Use the search links for additional inventory.")
    return results


def rank_deals(listings: list[Listing], args: Namespace, *, new_feed: bool = False) -> list[Deal]:
    models = {model.casefold() for model in args.model}
    unique = {}
    for row in sorted(listings, key=lambda row: (row.price, row.distance_miles)):
        if (row.make.casefold() == args.make.casefold() and row.model.casefold() in models
                and row.distance_miles <= args.radius
                and args.condition in {"all", row.condition}):
            unique.setdefault(row.vin, row)

    def comparison_key(row: Listing) -> tuple:
        # Toyota VIN characters 1–8 identify the manufacturer and vehicle descriptor.
        return (*row.comparison_key[:-1], row.vin[:8]) if new_feed else row.comparison_key

    groups = defaultdict(list)
    for row in unique.values():
        groups[comparison_key(row)].append(row)

    results = []
    for row in unique.values():
        if not within_budget(row, args):
            continue
        key = comparison_key(row)
        peers = []
        if row.condition != "unknown" and all(key[-2:]):
            peers = [peer.price for peer in groups[key]
                     if peer.vin != row.vin and (
                         row.mileage is None or peer.mileage is None
                         or abs(peer.mileage - row.mileage) <= MILEAGE_WINDOW
                     )]
        typical = median(peers) if len(peers) >= MIN_COMPS else None
        discount = 100 * (typical - row.price) / typical if typical is not None else None
        label = "sampled same-build new asking prices" if new_feed else "median"
        results.append(Deal(row, len(peers), typical, discount, label))
    return sort_deals(results)


def _propagate_vin_specs(results: list[Deal]) -> list[Deal]:
    """Fill missing drivetrain/cab_bed/powertrain from sibling listings sharing the same 8-char VIN prefix."""
    from dataclasses import replace

    prefix_specs: dict[tuple[str, str, str], dict[str, str]] = {}
    for deal in results:
        row = deal.listing
        if len(row.vin) < 8:
            continue
        key = (row.make.casefold(), row.model.casefold(), row.vin[:8])
        slot = prefix_specs.setdefault(key, {})
        for field in ("drivetrain", "cab_bed", "powertrain"):
            val = getattr(row, field)
            if val and field not in slot:
                slot[field] = val

    updated = []
    for deal in results:
        row = deal.listing
        if len(row.vin) >= 8:
            slot = prefix_specs.get((row.make.casefold(), row.model.casefold(), row.vin[:8]), {})
            changes = {
                field: slot[field]
                for field in ("drivetrain", "cab_bed", "powertrain")
                if not getattr(row, field) and field in slot
            }
            if changes:
                row = replace(row, **changes)
                deal = replace(deal, listing=row)
        updated.append(deal)
    return updated


def _mileage_adjusted_comps(row: Listing, candidates: list[Listing]) -> tuple[list[float], str]:
    peers_in_pool = [peer for peer in candidates if peer.vin != row.vin]
    if not peers_in_pool:
        return [], ""
    if row.mileage is None:
        return [peer.price for peer in peers_in_pool if peer.mileage is None], ""
    window = max(MILEAGE_WINDOW, int(0.30 * row.mileage))
    strict = [
        peer.price for peer in peers_in_pool
        if peer.mileage is None or abs(peer.mileage - row.mileage) <= window
    ]
    if len(strict) >= MIN_COMPS:
        return strict, ""
    adjusted = []
    for peer in peers_in_pool:
        if peer.mileage is None:
            continue
        delta = peer.mileage - row.mileage
        adj_price = max(2_000.0, 0.35 * peer.price, peer.price + delta * MILEAGE_DEPRECIATION_PER_MILE)
        adjusted.append(adj_price)
    return adjusted, "mileage-adjusted "


def enrich_local_comps(results: list[Deal]) -> list[Deal]:
    """Use VIN-prefix (vin[:8]) and mileage-adjusted local comps to backfill or correct spec-blind benchmarks."""
    results = _propagate_vin_specs(results)
    vin_groups = defaultdict(list)
    spec_groups = defaultdict(list)
    for deal in results:
        row = deal.listing
        if row.condition == "unknown":
            continue
        if len(row.vin) >= 8:
            vin_groups[(row.make.casefold(), row.model.casefold(), row.year, row.condition, row.vin[:8])].append(row)
        if all(row.comparison_key[-2:]):
            spec_groups[row.comparison_key].append(row)

    enriched = []
    for deal in results:
        row = deal.listing
        if row.condition == "unknown":
            enriched.append(deal)
            continue

        # 1. Prefer exact 8-character VIN-prefix comps with matching trim family when >= MIN_COMPS exist.
        vin_peers: list[float] = []
        vin_adj = ""
        row_trim = deal_rating.base_trim(row.trim)
        if len(row.vin) >= 8:
            vkey = (row.make.casefold(), row.model.casefold(), row.year, row.condition, row.vin[:8])
            v_candidates = vin_groups[vkey]
            if row_trim:
                trim_matched = [p for p in v_candidates if deal_rating.base_trim(p.trim) == row_trim]
                if len(trim_matched) >= MIN_COMPS + 1 or (len(trim_matched) >= MIN_COMPS and all(p.vin != row.vin for p in trim_matched)):
                    vin_peers, vin_adj = _mileage_adjusted_comps(row, trim_matched)
            if len(vin_peers) < MIN_COMPS:
                # Fall back to full spec_groups (same trim + drivetrain) before pooling across trims on vin[:8].
                spec_only = [
                    p for p in spec_groups.get(row.comparison_key, ())
                    if not row.cab_bed or not p.cab_bed or row.cab_bed == p.cab_bed
                ] if all(row.comparison_key[-2:]) else []
                if spec_only:
                    vin_peers, vin_adj = _mileage_adjusted_comps(row, spec_only)
            if len(vin_peers) < MIN_COMPS and not row_trim:
                vin_peers, vin_adj = _mileage_adjusted_comps(row, v_candidates)
        if len(vin_peers) >= MIN_COMPS:
            typical = median(vin_peers)
            discount = 100 * (typical - row.price) / typical
            label = f"{vin_adj}same-VIN-build & trim median" if row_trim else f"{vin_adj}same-VIN-build median"
            enriched.append(Deal(row, len(vin_peers), typical, discount, label))
            continue

        # 2. If provider benchmark is missing OR this is a high-mileage outlier (>90k mi), fall back to spec comps.
        high_mileage_outlier = row.mileage is not None and row.mileage > 90_000
        if (deal.discount_pct is None or high_mileage_outlier) and all(row.comparison_key[-2:]):
            spec_candidates = [
                peer for peer in spec_groups[row.comparison_key]
                if not row.cab_bed or not peer.cab_bed or row.cab_bed == peer.cab_bed
            ]
            spec_peers, spec_adj = _mileage_adjusted_comps(row, spec_candidates)
            if len(spec_peers) >= MIN_COMPS:
                typical = median(spec_peers)
                discount = 100 * (typical - row.price) / typical
                enriched.append(Deal(row, len(spec_peers), typical, discount, f"{spec_adj}local comparable median"))
                continue

        enriched.append(deal)
    return enriched


def car_chat_listing(item: dict) -> Listing:
    title = str(item.get("name") or "")
    trim = item.get("trim")
    if not trim:
        match = re.search(rf"\b{re.escape(item['model'])}\s+(.+)$", title, re.I)
        trim = match[1].strip() if match else ""
    return Listing.from_row({
        **item, "condition": "new", "trim": trim, "mileage": item.get("mileage"),
        "drivetrain": item.get("drivetrain") or "",
        "dealer": item["dealer_name"], "distance_miles": item["distance_miles"],
        "dealer_zip": item["dealer_zip"], "upgrades": deal_rating.title_upgrades(f"{title} {trim or ''}"),
        "availability": "in transit" if "in transit" in title.casefold() else "",
    })


def live_search(args: Namespace, audit: list[dict]) -> tuple[list[Deal], list[dict]]:
    roster_path = args.dealer_roster or DEFAULT_ROSTER
    roster = dealer_inventory.read_roster(roster_path, args.zip, args.radius) if args.dealer_roster or roster_path.is_file() else []
    results = fetch_autosxchange(args, audit)
    dealers = []
    preferred_trims = frozenset(filter(None, map(deal_rating.option_key, getattr(args, "prefer_trim", []))))
    if roster and args.make.casefold() == "toyota" and args.condition != "used":
        try:
            rows, dealers = dealer_inventory.fetch_new_inventory(
                roster, args.model, args.price_checks, preferred_trims,
            )
        except (OSError, KeyError, TypeError, ValueError) as exc:
            audit.append(dict(source="CarChat", status="failed", error=str(exc)))
            print(f"CarChat dealer lookup unavailable ({exc}).")
        else:
            candidates = []
            models = {model.casefold() for model in args.model}
            for item in rows:
                try:
                    row = car_chat_listing(item)
                except (KeyError, TypeError, ValueError):
                    continue
                if row.model.casefold() in models:
                    candidates.append(row)
            supplement = rank_deals(candidates, args, new_feed=True)
            audit.append(dict(source="CarChat", status="roster scan", retrieved=len(rows),
                              matched=len(supplement)))
            queried = sum(dealer["status"] != "no CarChat dealer match" for dealer in dealers)
            print(f"CarChat new inventory: {len(supplement)} under budget across {queried}/{len(roster)} roster "
                  f"dealers queried. {sum(dealer['prices_missing'] for dealer in dealers)} VINs still lack prices.")
            # Dealer-scoped new condition is stronger evidence than an unlabeled aggregator result.
            by_vin = {deal.listing.vin: deal for deal in results}
            for deal in supplement:
                current = by_vin.get(deal.listing.vin)
                if current is None or current.listing.condition != "new" or deal.listing.price < current.listing.price:
                    by_vin[deal.listing.vin] = deal
            results = list(by_vin.values())
    results = enrich_local_comps(results)
    coverage = {dealer_inventory.dealer_key(dealer["name"]): dealer for dealer in dealers}
    observed = {dealer_inventory.dealer_key(deal.listing.dealer) for deal in results if deal.listing.dealer}
    for dealer in roster:
        names = {dealer_inventory.dealer_key(name) for name in [dealer["name"], *dealer.get("aliases", [])]}
        entry = coverage.setdefault(dealer_inventory.dealer_key(dealer["name"]),
                                    dict(dealer, status="no dealer-specific query"))
        entry["matching_listing_seen"] = bool(names & observed)
    return results, list(coverage.values())


def recheck_offer(deal: Deal, approved_hosts: set[str]) -> dict:
    row = deal.listing
    try:
        direct_url = dealer_evidence.dealer_link(row.url, row.vin)
        if not direct_url and dealer_evidence.https_host(row.url) in approved_hosts:
            direct_url = row.url
        direct = dealer_evidence.check_dealer_page(direct_url, row.vin, row.price, approved_hosts)
    except ValueError:
        direct = {"dealer_page_status": "dealer listing URL is invalid"}
    return {**provider_recheck(deal), **direct}


def provider_recheck(deal: Deal) -> dict:
    row = deal.listing
    if row.price_evidence.startswith("AutosXchange"):
        try:
            payload = autosxchange_call("vin_history", {"vin": row.vin})
            stint = next((stint for stint in payload.get("stints") or []
                          if stint.get("listingUrl") == row.url and stint.get("listed")), None)
            if stint is None:
                return {"status": "exact listing no longer found in provider history"}
            return {"status": ("provider VIN and price rechecked" if stint.get("lastPrice") == row.price
                               else "provider price changed or unavailable"),
                    "provider_first_seen": stint.get("firstSeen"), "provider_last_seen": stint.get("lastSeen"),
                    "provider_price": stint.get("lastPrice")}
        except (KeyError, TypeError, ValueError):
            return {"status": "provider VIN recheck failed"}
    if row.price_evidence.startswith("CarChat") or "in CarChat" in row.price_evidence:
        return {"status": ("provider VIN and description rechecked" if "VIN" in row.price_evidence
                           else "provider inventory record"), "provider_price": row.price}
    return {"status": "check the linked listing and confirm with the dealer"}


def add_arguments(parser: ArgumentParser) -> None:
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument("--links", action="store_true", help="show public inventory links without fetching listings")
    sources.add_argument("--input", type=Path, help="rank listings from a local CSV")
    sources.add_argument("--marketcheck", action="store_true", help="fetch live inventory with a MarketCheck Free key")
    parser.add_argument("--zip", default="78701", help="live search center (default: Austin 78701)")
    parser.add_argument("--radius", type=int, help="maximum distance in miles (default: 150, MarketCheck: 100)")
    parser.add_argument("--budget", type=int, default=41_000, help="exclusive asking price limit (default: 41000)")
    parser.add_argument("--condition", choices=["all", "new", "used"], default="all")
    parser.add_argument("--make", default="Toyota")
    parser.add_argument("--model", action="append", help="repeat to select multiple models (default: Tacoma and Tundra)")
    parser.add_argument("--max-mileage", type=int, help="maximum odometer reading for shortlist results")
    parser.add_argument("--limit", type=int, default=20, help="maximum listings displayed (default: 20)")
    parser.add_argument("--sort", choices=["value", "newest", "price"], default="value")
    parser.add_argument("--prefer-trim", action="append", default=[], help="preferred trim for the rating, repeatable")
    parser.add_argument("--prefer-upgrade", action="append", default=[], help="preferred documented upgrade, repeatable")
    parser.add_argument("--min-score", type=int, default=65, help="minimum deal score, inclusive (default: 65)")
    parser.add_argument("--score-details", action="store_true", help="show the 1–100 rating breakdown")
    parser.add_argument("--licensed-roster", type=Path, help="TxDMV roster JSON for dealer coverage")
    parser.add_argument("--dealer-roster", type=Path, help="use a custom local dealership roster JSON")
    parser.add_argument("--price-checks", type=int, default=25, help="unpriced VIN detail reads per dealer and model")
    parser.add_argument("--report", type=Path, help="write the full results and coverage audit as JSON")
    parser.add_argument("--history", type=Path, help="override the live listing observation database")
    parser.add_argument("--no-history", action="store_true", help="disable local listing observation history")
    parser.add_argument("--verify", type=int, default=4, help="VIN history rechecks among displayed results")
    parser.add_argument("--quotes", type=Path, help="CSV of dated written out-the-door quotes")
    parser.add_argument("--otd-budget", type=int, help="filter by out-the-door ceiling (uses written quote or estimated TX OTD)")
    parser.add_argument("--trade-in", type=float, default=0.0, help="trade-in value for Texas motor vehicle sales tax credit")


def print_public_searches(args: Namespace) -> None:
    print(f"Public searches within {args.radius} miles of {args.zip}, asking prices under ${args.budget:,}")
    conditions = ("new", "used") if args.condition == "all" else (args.condition,)
    make = quote(args.make.lower().replace(" ", "-"), safe="")
    for model in args.model:
        model_path = quote(model.lower().replace(" ", "-"), safe="")
        for condition in conditions:
            params = dict(zip=args.zip, searchRadius=args.radius, maxPrice=args.budget - 1,
                          listingType=condition.upper())
            if args.max_mileage is not None:
                params["maxMileage"] = args.max_mileage
            url = f"https://www.autotrader.com/cars-for-sale/{condition}-cars/{make}/{model_path}/?{urlencode(params)}"
            print(f"  {condition.title()} {args.make} {model}: {url}")
    print(f"  Texas independent dealer directory: {DEALER_DIRECTORY}")
    if args.make.casefold() == "toyota":
        print(f"  Toyota dealership locator: {TOYOTA_DEALER_LOCATOR}")


def _format_vehicle(row: Listing, condition_label: str) -> str:
    parts = [condition_label, str(row.year), row.make, row.model, row.trim]
    base = " ".join(filter(None, parts)).casefold()
    for extra in (row.drivetrain, row.cab_bed, row.powertrain):
        for token in extra.split():
            if token and token.casefold() not in base:
                parts.append(token)
                base += f" {token.casefold()}"
    return " ".join(filter(None, parts))


def run(args: Namespace, parser: ArgumentParser) -> int:
    args.model = args.model or ["Tacoma", "Tundra"]
    if args.radius is None:
        args.radius = MARKETCHECK_RADIUS if args.marketcheck else DEFAULT_RADIUS
    if min(args.radius, args.budget, args.limit) < 1 or (args.max_mileage is not None and args.max_mileage < 0):
        parser.error("radius, budget, and limit must be positive, and max mileage must be nonnegative")
    if len(args.zip) != 5 or not args.zip.isascii() or not args.zip.isdigit():
        parser.error("ZIP must be five digits")
    report_inputs = [args.input, args.quotes, args.dealer_roster or DEFAULT_ROSTER,
                     args.licensed_roster or DEFAULT_LICENSED_ROSTER, args.history or DEFAULT_HISTORY]
    if args.report is not None and any(path and args.report.resolve() == path.resolve() for path in report_inputs):
        parser.error("--report must be different from input and history files")
    if not 1 <= args.min_score <= 100:
        parser.error("--min-score must be between 1 and 100")
    if min(args.price_checks, args.verify) < 0:
        parser.error("price checks and verification counts must be nonnegative")
    if args.otd_budget is not None and args.otd_budget <= 0:
        parser.error("--otd-budget requires a positive amount")
    if args.trade_in < 0:
        parser.error("--trade-in must be nonnegative")
    if args.marketcheck and args.radius > MARKETCHECK_RADIUS:
        parser.error("MarketCheck Free supports a search radius of up to 100 miles")
    if args.links:
        print_public_searches(args)
        return 0
    public_feed = args.input is None and not args.marketcheck
    if public_feed and not 5 <= args.radius <= 250:
        parser.error("the AutosXchange radius must be between 5 and 250 miles")
    audit = []
    dealer_coverage = []
    licensed_coverage = None
    now = datetime.now(timezone.utc)
    timestamp = now.isoformat(timespec="microseconds")
    try:
        if public_feed:
            results, dealer_coverage = live_search(args, audit)
            source = f"Free public inventory within {args.radius} miles of {args.zip}"
        elif args.input is not None:
            results = rank_deals(read_csv(args.input), args)
            source = f"CSV {args.input}"
        else:
            key = env("MARKETCHECK_API_KEY")
            if not key:
                raise ValueError("set MARKETCHECK_API_KEY in .env using a MarketCheck Free account")
            results = rank_deals(fetch_marketcheck(key, args), args)
            source = f"MarketCheck within {args.radius} miles of {args.zip}"
        roster_path = args.licensed_roster or DEFAULT_LICENSED_ROSTER
        if args.licensed_roster is not None or (public_feed and roster_path.is_file()):
            licensed_coverage = dealer_inventory.audit_licenses(roster_path, args.zip, args.radius, [
                (deal.listing.dealer, deal.listing.dealer_zip) for deal in results
            ])
            if licensed_coverage is None and args.licensed_roster is not None:
                raise ValueError("the licensed roster must match the ZIP and span the requested radius")
        history_path = args.history or (DEFAULT_HISTORY if args.input is None else None)
        observations = {}
        if history_path is not None and not args.no_history:
            observations = deal_tracking.observe(history_path, [
                (deal.listing.vin, deal.listing.dealer, deal.listing.price) for deal in results
            ], timestamp)
            deal_tracking.observe_listings(history_path, [
                {
                    "vin": deal.listing.vin, "dealer": deal.listing.dealer,
                    "year": deal.listing.year, "make": deal.listing.make,
                    "model": deal.listing.model, "trim": deal.listing.trim,
                    "drivetrain": deal.listing.drivetrain, "condition": deal.listing.condition,
                    "mileage": deal.listing.mileage, "price": deal.listing.price,
                    "dealer_zip": deal.listing.dealer_zip,
                }
                for deal in results
            ], timestamp)
        quotes = deal_tracking.read_quotes(args.quotes, now.astimezone(ZoneInfo("America/Chicago")).date()) if args.quotes else {}
    except (OSError, ValueError, KeyError, csv.Error, sqlite3.Error) as exc:
        parser.exit(1, f"deals: {exc}\n")

    def offer_key(deal: Deal) -> tuple[str, str]:
        return deal.listing.vin, dealer_inventory.dealer_key(deal.listing.dealer)

    preferred_trims = frozenset(filter(None, map(deal_rating.option_key, args.prefer_trim)))
    preferred_upgrades = frozenset(filter(None, map(deal_rating.option_key, args.prefer_upgrade)))
    model_year = now.astimezone(ZoneInfo("America/Chicago")).year
    est_otds = {
        offer_key(deal): deal_rating.estimate_texas_otd(deal.listing.price, trade_in=args.trade_in)
        for deal in results
    }
    ratings = {offer_key(deal): deal_rating.rate_deal(
        deal, current_year=model_year, budget=args.budget, preferred_trims=preferred_trims,
        preferred_upgrades=preferred_upgrades,
        quoted_price=quotes.get(offer_key(deal), est_otds[offer_key(deal)] if args.otd_budget is not None else None),
        otd_budget=args.otd_budget,
    ) for deal in results}

    if args.otd_budget is not None:
        results = [
            deal for deal in results
            if quotes.get(offer_key(deal), est_otds[offer_key(deal)]) < args.otd_budget
        ]
    candidates_rated = len(results)
    highest_score = max((ratings[offer_key(deal)].score for deal in results), default=None)
    unbenchmarked_low_price = sorted(
        [
            deal for deal in results
            if ratings[offer_key(deal)].score < args.min_score
            and ratings[offer_key(deal)].cap_reason == "insufficient market comparables"
        ],
        key=lambda deal: (deal.listing.price, deal.listing.distance_miles),
    )[:5]
    results = [deal for deal in results if ratings[offer_key(deal)].score >= args.min_score]

    if args.sort == "price":
        results.sort(key=lambda deal: quotes.get(offer_key(deal), est_otds[offer_key(deal)]) if args.otd_budget is not None else deal.listing.price)
    elif args.sort == "newest":
        results.sort(key=lambda deal: observations.get(offer_key(deal), {}).get("first_seen", ""), reverse=True)
    else:
        results = sorted(sort_deals(results), key=lambda deal: (
            deal.listing.title_status.casefold() in deal_rating.BRANDED_TITLES, -ratings[offer_key(deal)].score,
        ))

    displayed = results[:args.limit]
    using_live_sources = public_feed or args.marketcheck
    evidence = {}
    if using_live_sources and args.verify and displayed:
        if not dealer_coverage and (roster_path := args.dealer_roster or DEFAULT_ROSTER).is_file():
            dealer_coverage = dealer_inventory.read_roster(roster_path, args.zip, args.radius)
        approved_hosts = {dealer_evidence.https_host(dealer["website"]) for dealer in dealer_coverage}
        with ThreadPoolExecutor(max_workers=4) as executor:
            rechecked = displayed[:args.verify]
            checks = executor.map(lambda deal: recheck_offer(deal, approved_hosts), rechecked)
            evidence = {offer_key(deal): check for deal, check in zip(rechecked, checks)}
    print(f"Run started {now.astimezone(ZoneInfo('America/Chicago')).strftime('%Y-%m-%d %H:%M %Z')}")
    print(f"{source} | {len(results)} matches with asking prices under ${args.budget:,}")
    print(f"Minimum deal score {args.min_score}/100 | {candidates_rated} candidates rated.")
    if not results:
        print(f"No listings scored {args.min_score}/100 or higher.")
        if highest_score is not None:
            print(f"Highest score this run: {highest_score}/100.")
    if public_feed:
        print(f"Explicitly labeled new: {sum(deal.listing.condition == 'new' for deal in results)}.")
    if args.otd_budget is not None:
        trade_note = f" (with ${args.trade_in:,.0f} trade-in tax credit)" if args.trade_in > 0 else ""
        print(f"All shown listings are under ${args.otd_budget:,} out the door{trade_note} (written quote or est. TX OTD).")
    dealer_names = sorted({deal.listing.dealer for deal in results if deal.listing.dealer})
    dealer_notes = {
        dealer_inventory.dealer_key(d["name"]): d.get("addon_note") or "known for mandatory dealer add-ons"
        for d in dealer_coverage if d.get("mandatory_addons") or d.get("addon_note")
    }
    if licensed_coverage:
        licenses = licensed_coverage["dealers"]
        represented = sum(row["matching_listing_seen"] for row in licenses)
        print(f"TxDMV audit: {represented}/{len(licenses)} licensed locations matched by dealer name and ZIP.")
    if using_live_sources:
        print(f"Dealer coverage: {len(dealer_names)} represented in results. Public sources have coverage gaps.")
    for rank, result in enumerate(displayed, 1):
        row = result.listing
        key = offer_key(result)
        observation = observations.get(key, {})
        rating = ratings[key]
        comparison = (f"insufficient comps ({result.comp_count}/{MIN_COMPS})"
                      if result.benchmark == "median" else "market value unavailable")
        if result.discount_pct is not None:
            comparison = (f"{-result.discount_pct:+.1f}% vs {result.benchmark} "
                          f"${result.reference_price:,.0f} ({result.comp_count} comps)")
        mileage = f"{row.mileage:,} mi" if row.mileage is not None else "mileage unlisted"
        condition = "Certified used" if row.certified else (
            row.condition.title() if row.condition != "unknown" else "Condition unlisted"
        )
        vehicle = _format_vehicle(row, condition)
        est_otd = est_otds[key]
        print(f"{rank}. {vehicle} | ${row.price:,.2f} (est. TX OTD ${est_otd:,.0f}) | {mileage} | {row.distance_miles:g} mi away | {comparison}"
              f" | {rating.score}/100 ({rating.confidence} confidence)")
        print(f"   {' | '.join(filter(None, (row.dealer, row.vin, row.url)))}")
        if args.score_details:
            parts = [f"{name.replace('_', ' ')} {value if value is not None else 'neutral'}"
                     for name, value in rating.components.items()]
            print(f"   Rating inputs: {', '.join(parts)}")
            if rating.reliability_notes:
                print(f"   Reliability notes: {'; '.join(rating.reliability_notes)}")
        if row.upgrades:
            print(f"   Documented upgrades: {', '.join(row.upgrades)}")
        if rating.cap_reason:
            print(f"   Rating capped because of {rating.cap_reason}")
        quote_status = f"${quotes[key]:,.2f} written quote" if key in quotes else f"est. TX OTD ${est_otd:,.0f} (written quote needed)"
        addon_flag = dealer_notes.get(dealer_inventory.dealer_key(row.dealer), "")
        notes = [row.price_evidence, row.availability, quote_status, addon_flag]
        if row.condition != "new":
            notes.append(f"title: {row.title_status or 'unverified'}")
            if row.accident_history:
                notes.append(f"accident history: {row.accident_history}")
            if row.history_report_available:
                notes.append("provider indicates a vehicle history report")
        if key in evidence:
            check = evidence[key]
            notes.extend((check["status"], check["dealer_page_status"]))
            if check.get("dealer_reported_availability"):
                notes.append(f"dealer page reports {check['dealer_reported_availability']}")
            if check.get("dealer_url") and check["dealer_url"] != row.url:
                print(f"   Dealer listing: {check['dealer_url']}")
            if check.get("provider_last_seen"):
                notes.append(f"provider last saw {check['provider_last_seen'][:10]}")
        if observation.get("first_seen"):
            notes.append(f"first seen by this repo {observation['first_seen'][:10]}")
        previous = observation.get("previous_price")
        if previous and previous > row.price:
            notes.append(f"${previous - row.price:,.0f} price cut since prior observed price")
        print(f"   {' | '.join(filter(None, notes))}")
    if unbenchmarked_low_price:
        print()
        print("Unbenchmarked low-price listings (capped at 69 due to insufficient comps):")
        for deal in unbenchmarked_low_price:
            row = deal.listing
            key = offer_key(deal)
            cond_label = row.condition.title() if row.condition != "unknown" else "Condition unlisted"
            vehicle = _format_vehicle(row, cond_label)
            mileage = f"{row.mileage:,} mi" if row.mileage is not None else "mileage unlisted"
            print(f"  - {vehicle} | ${row.price:,.2f} (est. TX OTD ${est_otds[key]:,.0f}) | {mileage}"
                  f" | {row.distance_miles:g} mi away | {row.dealer} | {row.vin}")
    if public_feed:
        print()
        print_public_searches(args)
    if args.report:
        report_rows = []
        for deal in results:
            key = offer_key(deal)
            report_rows.append({**asdict(deal), "rating": asdict(ratings[key]), "observation": observations.get(key),
                                "recheck": evidence.get(key), "out_the_door_quote": quotes.get(key),
                                "estimated_tx_otd": est_otds[key]})
        unbenchmarked_rows = [
            {**asdict(deal), "rating": asdict(ratings[offer_key(deal)]),
             "estimated_tx_otd": est_otds[offer_key(deal)]}
            for deal in unbenchmarked_low_price
        ]
        try:
            deal_tracking.write_report(args.report, {
                "started_at": timestamp, "zip": args.zip, "radius_miles": args.radius, "budget": args.budget,
                "condition": args.condition, "sort": args.sort, "out_the_door_budget": args.otd_budget,
                "trade_in": args.trade_in,
                "min_score": args.min_score, "candidates_rated": candidates_rated, "highest_score": highest_score,
                "rating_weights": deal_rating.WEIGHTS, "preferred_trims": sorted(preferred_trims),
                "preferred_upgrades": sorted(preferred_upgrades), "sources": audit, "dealer_roster": dealer_coverage, "licensed_roster_audit": licensed_coverage,
                "dealers_with_matches": dealer_names,
                "results": report_rows,
                "unbenchmarked_low_price": unbenchmarked_rows,
            })
        except (OSError, ValueError) as exc:
            parser.exit(1, f"deals: could not write report: {exc}\n")
        print(f"Saved inventory and coverage report to {args.report}")
    if public_feed and audit and all(source["status"] == "failed" for source in audit):
        return 1
    return 0
