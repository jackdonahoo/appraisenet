"""Refresh the Austin dealer audit roster from the public TxDMV and Census files.

Run with: uv run --no-project --with xlrd python scripts/refresh_austin_dealer_roster.py
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import re
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from urllib.parse import urljoin
from urllib.request import urlopen
from zipfile import ZipFile

import xlrd

DIRECTORY = "https://texasdmv.my.salesforce-sites.com/dealers/motorvehicledealerliststaging"
CENSUS = "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2025_Gazetteer/2025_Gaz_zcta_national.zip"


def download(url: str) -> bytes:
    with urlopen(url, timeout=30) as reply:
        return reply.read()


def zip_points(archive: bytes) -> dict[str, tuple[float, float]]:
    with ZipFile(io.BytesIO(archive)) as zipped:
        with io.TextIOWrapper(zipped.open("2025_Gaz_zcta_national.txt"), encoding="utf-8") as table:
            return {
                row["GEOID"]: (math.radians(float(row["INTPTLAT"])), math.radians(float(row["INTPTLONG"])))
                for row in csv.DictReader(table, delimiter="|")
            }


def distance(origin: tuple[float, float], location: tuple[float, float]) -> float:
    lat, lon = origin
    other_lat, other_lon = location
    haversine = (math.sin((other_lat - lat) / 2) ** 2
                 + math.cos(lat) * math.cos(other_lat) * math.sin((other_lon - lon) / 2) ** 2)
    return 3958.76 * 2 * math.asin(math.sqrt(min(1, haversine)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip", default="78701")
    parser.add_argument("--radius", default=150, type=int)
    parser.add_argument("--output", type=Path, default=Path("data/austin-licensed-dealers.json"))
    args = parser.parse_args()

    index = download(DIRECTORY).decode("utf-8")
    link = re.search(r'href="(/dealers/servlet/servlet\.FileDownload\?[^"]+)"', index)
    if not link:
        parser.error("TxDMV download link missing")
    table = xlrd.open_workbook(file_contents=download(urljoin(DIRECTORY, unescape(link[1])))).sheet_by_index(0)
    columns = [str(key).strip() for key in table.row_values(0)]
    points = zip_points(download(CENSUS))
    if args.zip not in points or args.radius <= 0:
        parser.error("provide a Census ZIP and positive radius")

    locations = {}
    unknown_zip = 0
    for row_index in range(1, table.nrows):
        row = dict(zip(columns, table.row_values(row_index)))
        if (row["LicenseStatus"] != "Active" or row["LicenseType"] != "Motor Vehicle"
                or row["State"] != "Texas" or row["AddressType"] == "Mailing"):
            continue
        zip_code = str(row["Zip"])[:5]
        if zip_code not in points:
            unknown_zip += 1
            continue
        miles = distance(points[args.zip], points[zip_code])
        if miles > args.radius:
            continue
        business = str(row["BusinessName"]).strip()
        dba = str(row["DBAName"]).strip()
        aliases = [name.strip() for name in [business, *dba.split(", ")] if name.strip()]
        key = (row["LicenseNumber"], str(row["PhysicalAddress"]).strip().casefold(), zip_code)
        locations[key] = {
            "name": dba or business, "aliases": list(dict.fromkeys(aliases)), "zip": zip_code,
            "city": row["City"], "license": row["LicenseNumber"], "distance_miles": round(miles, 3),
        }
    if not locations:
        parser.error("the downloaded directory returned no matching locations")
    payload = {
        "zip": args.zip, "radius_miles": args.radius, "source": DIRECTORY, "distance_source": CENSUS,
        "downloaded_at": datetime.now(timezone.utc).isoformat(), "unknown_zip_statewide": unknown_zip,
        "dealers": sorted(locations.values(), key=lambda row: (row["distance_miles"], row["name"], row["license"])),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temp = args.output.with_name(f".{args.output.name}.tmp")
    temp.write_text(json.dumps(payload, indent=2) + "\n")
    temp.replace(args.output)
    print(f"Saved {len(locations):,} licensed locations to {args.output}")


if __name__ == "__main__":
    main()
