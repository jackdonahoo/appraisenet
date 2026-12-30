"""Read public CarChat inventory and audit it against a local dealer roster."""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import urlopen

CARCHAT = "https://carchat.io/api/v1"
VIN_PATTERN = re.compile(r"[A-HJ-NPR-Z0-9]{17}")
DESCRIPTION_PRICE = re.compile(r"\bavailable for \$([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{2})?)\s*[.!]?\s*$", re.I)


def dealer_key(name: str) -> str:
    return "".join(character for character in name.casefold() if character.isalnum())


def read_roster(path: Path, zip_code: str, radius: int) -> list[dict]:
    roster = json.loads(path.read_text())
    if roster["zip"] != zip_code:
        return []
    return [dealer for dealer in roster["dealers"] if 0 <= float(dealer["distance_miles"]) <= radius]


def carchat_get(route: str, **params) -> dict:
    url = f"{CARCHAT}/{route}"
    if params:
        url += f"?{urlencode(params)}"
    with urlopen(url, timeout=8) as response:
        data = json.load(response)
    if not isinstance(data, dict):
        raise ValueError("unexpected CarChat response")
    return data


def check_detail(item: dict) -> dict | None:
    vin = item["vin"]
    detail = carchat_get(f"vehicles/{quote(vin, safe='')}")
    if detail.get("vin") != vin or (detail.get("dealer") or {}).get("id") != item["dealer"]["id"]:
        return None
    if detail.get("condition") != "new" or detail.get("currency") != "USD":
        return None
    if detail.get("price") is not None:
        return {**item, "price": detail["price"], "price_evidence": "CarChat VIN detail price field"}
    description = str(detail.get("description") or "")
    match = DESCRIPTION_PRICE.search(description)
    if match is None:
        return None
    return {**item, "price": match.group(1).replace(",", ""),
            "price_evidence": "advertised price in CarChat VIN description"}


def _trim_priority(item: dict, preferred_trims: frozenset[str] = frozenset()) -> tuple[int, int]:
    name = str(item.get("name") or "")
    norm = " ".join(re.findall(r"[a-z0-9]+", name.casefold()))
    if preferred_trims and any(trim in norm for trim in preferred_trims):
        return (0, 0)
    # Balance popular truck trims rather than starving TRD Off-Road, TRD Sport, or Limited behind SR/SR5.
    if re.search(r"\bTRD\s+(?:Off[- ]Road|Sport|Pro)\b", name, re.I):
        return (1, 0)
    if re.search(r"\b(?:SR5|Limited|Platinum|1794)\b", name, re.I):
        return (1, 1)
    if re.search(r"\bSR\b", name, re.I):
        return (1, 2)
    return (2, 0)


def query_dealer_inventory(
    dealer: dict,
    dealer_ids: list[str],
    models: list[str],
    checks: int,
    preferred_trims: frozenset[str] = frozenset(),
) -> tuple[list[dict], dict]:
    inventory = {}
    errors = set()
    for model in models:
        for dealer_id in dealer_ids:
            offset = 0
            for _ in range(5):
                try:
                    page = carchat_get("inventory", dealer=dealer_id, make="Toyota", model=model, condition="new",
                                       sort="newest", offset=offset, limit=100)
                    batch = page["results"]
                    if not isinstance(batch, list) or not isinstance(page.get("hasMore"), bool):
                        raise ValueError("unexpected inventory page")
                except (OSError, KeyError, TypeError, ValueError):
                    errors.add(f"{model} inventory unavailable")
                    break
                for item in batch:
                    vin = str(item.get("vin") or "")
                    if (VIN_PATTERN.fullmatch(vin) and (item.get("dealer") or {}).get("id") == dealer_id
                            and item.get("condition") == "new" and item.get("currency") == "USD"):
                        inventory.setdefault(vin, item)
                if not page["hasMore"]:
                    break
                if not batch:
                    errors.add(f"{model} inventory page incomplete")
                    break
                offset += len(batch)
            else:
                errors.add(f"{model} inventory page limit reached")

    priced = [{**item, "price_evidence": "CarChat inventory price field"}
              for item in inventory.values() if item.get("price") is not None]
    missing = [item for item in inventory.values() if item.get("price") is None]
    checked = 0
    for model in models:
        targets = [item for item in missing if str(item.get("model")).casefold() == model.casefold()]
        targets.sort(key=lambda item: _trim_priority(item, preferred_trims))
        for item in targets[:checks]:
            checked += 1
            try:
                detail = check_detail(item)
            except (OSError, KeyError, TypeError, ValueError):
                errors.add("some VIN details unavailable")
                continue
            if detail:
                priced.append(detail)

    prices_missing = len(inventory) - len(priced)
    if errors:
        status = "partial or failed"
    elif dealer_ids:
        status = "inventory queried"
    else:
        status = "no CarChat dealer match"
    audit = dict(dealer, status=status, inventory_count=len(inventory), priced_count=len(priced),
                 vin_checks=checked, unchecked_unpriced=len(missing) - checked, prices_missing=prices_missing,
                 issues=sorted(errors))
    return priced, audit


def fetch_new_inventory(
    roster: list[dict],
    models: list[str],
    checks: int,
    preferred_trims: frozenset[str] = frozenset(),
) -> tuple[list[dict], list[dict]]:
    if not roster:
        return [], []
    directory = carchat_get("dealers")["dealers"]
    by_name = {}
    for entry in directory:
        if entry.get("state") == "TX" and entry.get("id") and entry.get("name"):
            by_name.setdefault(dealer_key(entry["name"]), []).append(entry)

    def scan(dealer: dict) -> tuple[list[dict], dict]:
        names = [dealer["name"], *dealer.get("aliases", [])]
        matches = [entry for name in names for entry in by_name.get(dealer_key(name), [])
                   if not entry.get("zip") or entry["zip"] == dealer["zip"]]
        # Prefer the current dealership name over older aliases for the same physical lot.
        preferred = [entry for entry in matches if dealer_key(entry["name"]) == dealer_key(dealer["name"])]
        ids = sorted({entry["id"] for entry in (preferred or matches)})
        rows, audit = query_dealer_inventory(dealer, ids, models, checks, preferred_trims=preferred_trims)
        return [{**row, "dealer_name": dealer["name"], "dealer_zip": dealer["zip"], "distance_miles": dealer["distance_miles"]}
                for row in rows], audit

    with ThreadPoolExecutor(max_workers=4) as executor:
        scans = list(executor.map(scan, roster))
    return [row for rows, _ in scans for row in rows], [audit for _, audit in scans]


def audit_licenses(path: Path, zip_code: str, radius: int, observed: list[tuple[str, str]]) -> dict | None:
    roster = json.loads(path.read_text())
    if roster["zip"] != zip_code or roster["radius_miles"] < radius:
        return None
    by_location = {(dealer_key(name), postal_code) for name, postal_code in observed if name and postal_code}
    dealers = []
    for row in roster["dealers"]:
        if row["distance_miles"] > radius:
            continue
        keys = {(dealer_key(name), row["zip"]) for name in [row["name"], *row["aliases"]]}
        dealers.append(dict(row, matching_listing_seen=bool(keys & by_location)))
    return {**roster, "dealers": dealers}
