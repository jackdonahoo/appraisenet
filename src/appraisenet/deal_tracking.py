"""Local quote and listing observations for repeat shopping searches."""
from __future__ import annotations

import csv
import json
import sqlite3
from contextlib import closing
from datetime import date
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile

from .dealer_inventory import dealer_key


def read_quotes(path: Path, today: date) -> dict[tuple[str, str], float]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = {"vin", "dealer", "out_the_door", "quoted_on", "valid_through"}
        if not fields.issubset(reader.fieldnames or []):
            raise ValueError(f"quotes CSV must include {', '.join(sorted(fields))}")
        quotes = {}
        for row in reader:
            try:
                vin, dealer = row["vin"].strip().upper(), dealer_key(row["dealer"])
                quoted_on = date.fromisoformat(row["quoted_on"])
                valid_through = date.fromisoformat(row["valid_through"])
                total = float(row["out_the_door"])
                if not vin or not dealer or not isfinite(total) or total <= 0 or quoted_on > valid_through:
                    raise ValueError
            except (AttributeError, TypeError, ValueError):
                raise ValueError(f"invalid quote on CSV line {reader.line_num}") from None
            if quoted_on <= today <= valid_through:
                key = (vin, dealer)
                if key not in quotes or quoted_on >= quotes[key][0]:
                    quotes[key] = (quoted_on, total)
    return {key: total for key, (_, total) in quotes.items()}


def observe(path: Path, offers: list[tuple[str, str, float]], timestamp: str) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    observations = {}
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS deal_observations (
                vin TEXT, dealer TEXT, first_seen TEXT, last_seen TEXT,
                last_price REAL, previous_price REAL, PRIMARY KEY(vin, dealer)
            )
        """)
        db.execute("BEGIN IMMEDIATE")
        for vin, dealer, price in offers:
            key = (vin, dealer_key(dealer))
            db.execute("""
                INSERT INTO deal_observations VALUES (?, ?, ?, ?, ?, NULL)
                ON CONFLICT(vin, dealer) DO UPDATE SET
                    first_seen = min(deal_observations.first_seen, excluded.first_seen),
                    last_seen = max(deal_observations.last_seen, excluded.last_seen),
                    previous_price = CASE WHEN excluded.last_seen >= deal_observations.last_seen
                                               AND excluded.last_price != deal_observations.last_price
                                          THEN deal_observations.last_price ELSE deal_observations.previous_price END,
                    last_price = CASE WHEN excluded.last_seen >= deal_observations.last_seen
                                      THEN excluded.last_price ELSE deal_observations.last_price END
            """, (*key, timestamp, timestamp, price))
            first, last, last_price, previous = db.execute("""
                SELECT first_seen, last_seen, last_price, previous_price FROM deal_observations
                WHERE vin = ? AND dealer = ?
            """, key).fetchone()
            observations[key] = {"first_seen": first, "last_seen": last,
                                 "previous_price": previous if last_price == price else None}
    return observations


def observe_listings(path: Path, listings: list[dict], timestamp: str) -> None:
    """Persist full listing snapshots in SQLite for historical comping and ML ingestion."""
    if not listings:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS listing_snapshots (
                vin TEXT, dealer TEXT, year INTEGER, make TEXT, model TEXT,
                trim TEXT, drivetrain TEXT, condition TEXT, mileage INTEGER,
                price REAL, dealer_zip TEXT, first_seen TEXT, last_seen TEXT,
                PRIMARY KEY(vin, dealer)
            )
        """)
        db.execute("BEGIN IMMEDIATE")
        for row in listings:
            vin = str(row.get("vin") or "").strip().upper()
            dealer = dealer_key(str(row.get("dealer") or ""))
            if not vin or not dealer:
                continue
            db.execute("""
                INSERT INTO listing_snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(vin, dealer) DO UPDATE SET
                    price = excluded.price,
                    mileage = COALESCE(excluded.mileage, listing_snapshots.mileage),
                    drivetrain = CASE WHEN excluded.drivetrain != '' THEN excluded.drivetrain ELSE listing_snapshots.drivetrain END,
                    trim = CASE WHEN excluded.trim != '' THEN excluded.trim ELSE listing_snapshots.trim END,
                    first_seen = min(listing_snapshots.first_seen, excluded.first_seen),
                    last_seen = max(listing_snapshots.last_seen, excluded.last_seen)
            """, (
                vin, dealer, row.get("year"), row.get("make"), row.get("model"),
                row.get("trim") or "", row.get("drivetrain") or "", row.get("condition") or "used",
                row.get("mileage"), row.get("price"), row.get("dealer_zip") or "",
                timestamp, timestamp,
            ))


def write_report(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump(payload, handle, indent=2, allow_nan=False)
            handle.write("\n")
            handle.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
