import csv
import json
from datetime import date

from appraisenet import deal_tracking, dealer_inventory, deals
from appraisenet.cli import main


def test_csv_shortlist_uses_above_budget_comps_and_deduplicates_vins(tmp_path, capsys):
    source = tmp_path / "trucks.csv"
    with source.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow("vin year make model trim drivetrain price mileage distance_miles".split())
        for vin, price, mileage, distance, drive in [
            ("target", 36000, 45000, 75, "4x4"),
            ("target", 39000, 45000, 10, "4WD"),
            ("budget", 41000, 45000, 10, "4WD"),
            ("above", 42000, 55000, 10, "Four-wheel Drive"),
            ("mileage", 44000, 70000, 10, "4WD"),
            ("far", 20000, 45000, 151, "4WD"),
            ("rwd", 27000, 45000, 10, "RWD"),
        ]:
            writer.writerow([vin, 2024, "Toyota", "Tacoma", "SR5", drive, price, mileage, distance])
    assert main(["deals", "--min-score", "1", "--input", str(source), "--max-mileage", "50000"]) == 0
    output = capsys.readouterr().out
    assert "2 matches" in output
    assert "1. Used 2024 Toyota Tacoma SR5 4x4 | $36,000.00" in output
    assert "-14.3% vs median $42,000 (3 comps)" in output
    assert "2. Used 2024 Toyota Tacoma SR5 RWD | $27,000.00" in output
    assert "insufficient comps (0/3)" in output


def test_live_search_uses_austin_defaults_and_reads_all_pages(monkeypatch, capsys):
    monkeypatch.setenv("MARKETCHECK_API_KEY", "test-key")
    calls = []

    def page(params):
        calls.append(params)
        start = params["start"]
        return {"num_found": 51, "listings": [
            {"vin": str(index), "price": 37000, "miles": 35000, "dist": 1, "inventory_type": "new" if index == 0 else "used",
             "build": {"year": 2024, "make": "Toyota", "model": "Tundra", "trim": "SR5", "drivetrain": "RWD"}}
            for index in range(start, min(start + 50, 51))
        ]}

    monkeypatch.setattr(deals, "marketcheck_page", page)
    assert main(["deals", "--min-score", "1", "--marketcheck", "--limit", "1", "--no-history"]) == 0
    assert [params["start"] for params in calls] == [0, 50]
    assert calls[0]["zip"] == "78701"
    assert calls[0]["radius"] == 100
    assert "car_type" not in calls[0]
    assert calls[0]["model"] == "Tacoma,Tundra"
    assert "price_range" not in calls[0]
    assert "51 matches" in capsys.readouterr().out


def test_default_search_is_keyless_and_reports_live_feed_coverage(monkeypatch, capsys, tmp_path):
    calls = []

    def page(params):
        calls.append(params)
        condition = params["condition"]
        make, model = params["make"], params["model"]
        batch = []
        if condition == "new":
            batch = [{
                "vin": f"{model}-new", "make": make, "model": model, "year": 2026,
                "trim": "SR5", "price": 38000, "distanceMi": 100, "condition": condition,
                "listingUrl": "https://autos-xchange.com/cars/example",
                "seller": {"id": "dealer", "name": "Example Dealer", "type": "dealer"},
                "deal_tier": "good", "market_value": 40000, "comparable_n": 4,
            }]
        return {"total": len(batch), "results": batch}

    monkeypatch.setattr(deals, "autosxchange_page", page)
    monkeypatch.setenv("MARKETCHECK_API_KEY", "unused")
    monkeypatch.setattr(dealer_inventory, "fetch_new_inventory", lambda *args: ([], []))
    report = tmp_path / "report.json"
    assert main(["deals", "--min-score", "1", "--verify", "0", "--no-history", "--report", str(report)]) == 0
    payload = json.loads(report.read_text())
    assert len(payload["results"]) == 2
    assert all(1 <= result["rating"]["score"] <= 100 for result in payload["results"])
    assert payload["rating_weights"]["market_price"] == 44
    assert payload["rating_weights"]["reliability"] == 20
    assert all(query["status"] == "complete" for query in payload["sources"][:4])
    assert {(call["model"], call["condition"]) for call in calls} == {
        ("Tacoma", "new"), ("Tacoma", "used"), ("Tundra", "new"), ("Tundra", "used"),
    }
    assert all(call["radius_mi"] == 150 and call["price_max"] == 40999.99 for call in calls)
    output = capsys.readouterr().out
    assert "2 matches" in output
    assert "Dealer coverage: 1 represented" in output
    assert "New 2026 Toyota Tacoma SR5" in output
    assert "-5.0% vs AutosXchange market value $40,000 (4 comps)" in output


def test_public_search_reports_provider_page_cap(monkeypatch, capsys):
    pages = []

    def page(params):
        pages.append((params["radius_mi"], params["page"], params.get("price_min"), params.get("price_max")))
        if params["radius_mi"] == 100:
            return {"total": 0, "results": []}
        return {"total": 101, "results": [{"seller": {"type": "private"}}] * 25}

    monkeypatch.setattr(deals, "autosxchange_page", page)
    monkeypatch.setattr(deals, "AUTOSXCHANGE_DELAY", 0.0)
    assert main(["deals", "--min-score", "1", "--model", "Tacoma", "--condition", "used", "--no-history"]) == 0
    assert pages[:4] == [
        (150, 1, None, 40999.99), (150, 2, None, 40999.99),
        (150, 3, None, 40999.99), (150, 4, None, 40999.99),
    ]
    assert any(p[2] == 25000.0 for p in pages)
    assert pages[-1][0] == 100
    output = capsys.readouterr().out
    assert "100 of 101 provider matches retrieved" in output
    assert "0 matches with asking prices" in output


def test_autosxchange_price_bucket_partitioning_beats_100_cap(monkeypatch):
    def item(vin: int, price: float) -> dict:
        return {
            "vin": f"VIN{vin:014d}", "make": "Toyota", "model": "Tacoma", "year": 2024,
            "trim": "SR5", "title": "2024 Toyota Tacoma SR5 4WD Double Cab", "price": price,
            "miles": 20000, "distanceMi": 25, "condition": "used",
            "listingUrl": f"https://autos-xchange.com/cars/{vin}",
            "seller": {"id": "d", "name": "Dealer", "type": "dealer"},
        }

    all_items = [item(i, 20000 + i * 150) for i in range(130)]

    def page(params):
        lo = params.get("price_min") or 0.0
        hi = params.get("price_max") or 999999.0
        filtered = [x for x in all_items if lo <= x["price"] <= hi]
        start = (params["page"] - 1) * 25
        return {"total": len(filtered), "results": filtered[start:start + 25]}

    monkeypatch.setattr(deals, "autosxchange_page", page)
    monkeypatch.setattr(deals, "AUTOSXCHANGE_DELAY", 0.0)
    monkeypatch.setattr(dealer_inventory, "fetch_new_inventory", lambda *args: ([], []))
    audit = []
    args = deals.ArgumentParser()
    deals.add_arguments(args)
    ns = args.parse_args(["--model", "Tacoma", "--condition", "used", "--radius", "150", "--no-history"])
    found = deals.fetch_autosxchange(ns, audit)
    assert len(found) == 130
    assert audit[0]["status"] == "complete"
    assert all(d.listing.drivetrain == "4WD" and d.listing.cab_bed == "Double Cab" for d in found)


def test_csv_does_not_mix_new_and_used_comparables(tmp_path, capsys):
    source = tmp_path / "trucks.csv"
    source.write_text(
        "vin,year,make,model,trim,drivetrain,price,mileage,distance_miles,condition\n"
        "new,2026,Toyota,Tacoma,SR5,RWD,39000,,100,new\n"
        "used1,2026,Toyota,Tacoma,SR5,RWD,35000,1000,100,used\n"
        "used2,2026,Toyota,Tacoma,SR5,RWD,36000,2000,100,used\n"
        "used3,2026,Toyota,Tacoma,SR5,RWD,37000,3000,100,certified\n"
    )
    assert main(["deals", "--min-score", "1", "--input", str(source)]) == 0
    new = next(line for line in capsys.readouterr().out.splitlines() if "New 2026" in line)
    assert "mileage unlisted" in new
    assert "insufficient comps (0/3)" in new


def test_carchat_checks_exact_vin_and_extracts_only_advertised_price(monkeypatch):
    vin = "3TYKD5HN5TT057942"
    item = {"vin": vin, "dealer": {"id": "round-rock"}}
    detail = {
        **item, "condition": "new", "currency": "USD",
        "description": "Contact Round Rock Toyota to see this vehicle available for $37,194.",
    }
    monkeypatch.setattr(dealer_inventory, "carchat_get", lambda *args: detail)
    assert dealer_inventory.check_detail(item)["price"] == "37194"
    detail["description"] = "Contact dealer, monthly payment $389."
    assert dealer_inventory.check_detail(item) is None
    detail.update(price=37194, vin="3TYKD5HN8TT057854")
    assert dealer_inventory.check_detail(item) is None


def test_observations_keep_first_seen_and_previous_price(tmp_path):
    db = tmp_path / "history.sqlite3"
    first = "2026-11-24T10:00:00+00:00"
    second = "2026-11-25T10:00:00+00:00"
    deal_tracking.observe(db, [("VIN", "Round Rock", 38000)], first)
    changes = deal_tracking.observe(db, [("VIN", "ROUND ROCK", 37000)], second)
    assert changes[("VIN", "roundrock")] == {"first_seen": first, "last_seen": second, "previous_price": 38000}


def test_quote_filters_by_dealer_and_validity(tmp_path):
    path = tmp_path / "quotes.csv"
    path.write_text(
        "vin,dealer,out_the_door,quoted_on,valid_through\n"
        "vin,Round Rock,39000,2026-11-22,2026-11-24\n"
        "vin,Round Rock,40000,2026-11-24,2026-11-27\n"
        "vin,Cedar Park,38500,2026-11-24,2026-11-24\n"
    )
    assert deal_tracking.read_quotes(path, date(2026, 11, 25)) == {("VIN", "roundrock"): 40000}


def test_dealer_page_requires_an_exact_vin_and_matching_price(monkeypatch):
    from appraisenet import dealer_evidence

    page = dealer_evidence.ListingPage()
    page.feed('''
      <script type="application/ld+json">
        {"@graph":[{"vehicleIdentificationNumber":"TESTVIN","offers":{
          "price":37500,"priceCurrency":"USD","availability":"https://schema.org/InStock"
        }}]}
      </script>
    ''')
    monkeypatch.setattr(dealer_evidence, "read_page", lambda url: page)
    url = "https://dealer.example/truck"
    hosts = {"dealer.example"}
    assert dealer_evidence.check_dealer_page(url, "TESTVIN", 37500, hosts)["dealer_reported_availability"] == "InStock"
    assert dealer_evidence.check_dealer_page(url, "OTHER", 37500, hosts)["dealer_page_status"].endswith("confirmed")
    assert dealer_evidence.check_dealer_page(url, "TESTVIN", 37000, hosts)["dealer_page_status"].endswith("differs")


def test_rating_prefers_below_market_and_uses_documented_upgrades():
    from dataclasses import replace

    from appraisenet import deal_rating

    row = deals.Listing("VIN", 2024, "Toyota", "Tacoma", "TRD Off-Road", "4WD", 36000, 21000, 20,
                        "Toyota Dealer", "", upgrades=("Towing Package",))
    deal = deals.Deal(row, 12, 42000, 14.3)
    prefs = dict(current_year=2026, budget=41000, preferred_trims=frozenset({"trd off road"}),
                 preferred_upgrades=frozenset({"tow package"}))
    rating = deal_rating.rate_deal(deal, **prefs)
    no_options = deal_rating.rate_deal(replace(deal, listing=replace(row, upgrades=())), **prefs)
    above_market = deal_rating.rate_deal(replace(deal, discount_pct=-10), **prefs)
    missing_comps = deal_rating.rate_deal(replace(deal, discount_pct=None), **prefs)
    branded = deal_rating.rate_deal(replace(deal, listing=replace(row, title_status="rebuilt")), **prefs)
    assert rating.confidence == "high"
    assert rating.matched_upgrades == ("Towing Package",)
    assert rating.score > no_options.score > above_market.score
    assert missing_comps.confidence == "low" and missing_comps.score <= 69
    assert branded.score == 40
    assert deal_rating.title_upgrades("Tacoma TRD Off-Road without Tow Package") == ()


def test_default_score_cutoff_excludes_below_65_and_surfaces_unbenchmarked(tmp_path, monkeypatch, capsys):
    from appraisenet import deal_rating

    source = tmp_path / "trucks.csv"
    source.write_text(
        "vin,year,make,model,trim,drivetrain,price,mileage,distance_miles\n"
        "LOW,2024,Toyota,Tacoma,SR5,4WD,34000,20000,10\n"
        "HIGH,2024,Toyota,Tacoma,SR5,4WD,35000,20000,10\n"
        "NOCOMP,2024,Toyota,Tacoma,TRD Off-Road,4WD,32000,20000,10\n"
    )
    report = tmp_path / "report.json"

    def rating(deal, **kwargs):
        if deal.listing.vin == "NOCOMP":
            return deal_rating.DealRating(64, "low", {}, (), "insufficient market comparables")
        return deal_rating.DealRating(64 if deal.listing.vin == "LOW" else 65, "high", {}, (), None)

    monkeypatch.setattr(deal_rating, "rate_deal", rating)
    assert main(["deals", "--input", str(source), "--report", str(report), "--sort", "price"]) == 0
    output = capsys.readouterr().out
    assert "65/100" in output
    assert "LOW" not in output
    assert "Unbenchmarked low-price listings" in output
    assert "NOCOMP" in output
    payload = json.loads(report.read_text())
    assert payload["min_score"] == 65
    assert payload["candidates_rated"] == 3
    assert [deal["listing"]["vin"] for deal in payload["results"]] == ["HIGH"]
    assert [deal["listing"]["vin"] for deal in payload["unbenchmarked_low_price"]] == ["NOCOMP"]


def test_trim_spec_extraction_and_weight_renormalization():
    from appraisenet import deal_rating

    row = deals.Listing.from_row({
        "vin": "SPEC1", "year": 2022, "make": "Tundra", "model": "Tundra",
        "trim": "4dr Access Cab SR5 2WD SB V6", "drivetrain": "",
        "price": 32000, "mileage": 35000, "distance_miles": 25,
    })
    assert row.drivetrain == "2WD"
    assert row.cab_bed == "Access Cab Short Bed"
    assert row.powertrain == "V6"

    deal = deals.Deal(row, 8, 36000, 11.1)
    # Without trim/upgrade preferences, weights renormalize to 90 rather than penalizing with 50s.
    no_prefs = deal_rating.rate_deal(
        deal, current_year=2026, budget=41000,
        preferred_trims=frozenset(), preferred_upgrades=frozenset(),
    )
    assert no_prefs.score > 65


def test_otd_budget_works_with_estimated_tx_otd_and_carchat_trim_balance(tmp_path, monkeypatch, capsys):
    source = tmp_path / "trucks.csv"
    source.write_text(
        "vin,year,make,model,trim,drivetrain,price,mileage,distance_miles\n"
        "OVER,2024,Toyota,Tacoma,SR5,4WD,39500,20000,10\n"
        "UNDER,2024,Toyota,Tacoma,SR5,4WD,36000,20000,10\n"
    )
    assert main(["deals", "--input", str(source), "--min-score", "1", "--otd-budget", "41000"]) == 0
    output = capsys.readouterr().out
    assert "UNDER" in output
    assert "OVER" not in output
    assert "est. TX OTD $38,625" in output

    # Verify CarChat trim priority does not starve TRD Off-Road behind SR/SR5.
    checked = []
    monkeypatch.setattr(dealer_inventory, "carchat_get", lambda route, **p: (
        {"results": [
            {"vin": "1TFAW5BN0RX000001", "model": "Tacoma", "name": "2026 Toyota Tacoma SR",
             "dealer": {"id": "d1"}, "condition": "new", "currency": "USD"},
            {"vin": "1TFAW5BN0RX000002", "model": "Tacoma", "name": "2026 Toyota Tacoma TRD Off-Road 4WD",
             "dealer": {"id": "d1"}, "condition": "new", "currency": "USD"},
        ], "hasMore": False} if route == "inventory"
        else {"vin": route.split("/")[1], "dealer": {"id": "d1"}, "condition": "new", "currency": "USD", "price": 39000}
    ))
    original_check = dealer_inventory.check_detail
    def track_check(item):
        checked.append(item["vin"])
        return original_check(item)
    monkeypatch.setattr(dealer_inventory, "check_detail", track_check)
    dealer_inventory.query_dealer_inventory({"name": "D1"}, ["d1"], ["Tacoma"], checks=1)
    assert checked == ["1TFAW5BN0RX000002"]


def test_per_slice_retrieved_count_and_trade_in_and_backoff(tmp_path, monkeypatch, capsys):
    from io import BytesIO
    from urllib.error import HTTPError

    # 1. Per-slice retrieved count is isolated across models/conditions.
    monkeypatch.setattr(deals, "AUTOSXCHANGE_DELAY", 0.0)
    def multi_page(params):
        if params["model"] == "Tacoma":
            items = [{
                "vin": f"TAC{i:014d}", "make": "Toyota", "model": "Tacoma", "year": 2024,
                "trim": "SR5", "price": 35000, "miles": 20000, "distanceMi": 10, "condition": "used",
                "listingUrl": f"https://autos-xchange.com/cars/t{i}",
                "seller": {"id": "d", "name": "Dealer", "type": "dealer"},
            } for i in range(60)]
            start = (params["page"] - 1) * 25
            return {"total": 60, "results": items[start:start + 25]}
        # Tundra has 101 private/unmatched or truncated results: slice retrieved must not inherit Tacoma's 60!
        if params.get("price_min") is None and params["radius_mi"] == 150:
            return {"total": 105, "results": [{"seller": {"type": "private"}}] * 25}
        return {"total": 0, "results": []}

    monkeypatch.setattr(deals, "autosxchange_page", multi_page)
    audit = []
    ap = deals.ArgumentParser()
    deals.add_arguments(ap)
    ns = ap.parse_args(["--model", "Tacoma", "--model", "Tundra", "--condition", "used", "--radius", "150", "--no-history"])
    deals.fetch_autosxchange(ns, audit)
    tundra_150 = next(a for a in audit if a["model"] == "Tundra" and a["radius_miles"] == 150)
    assert tundra_150["retrieved"] == 100
    assert tundra_150["status"] == "partial"

    # 2. autosxchange_call retries on HTTP 429 and succeeds.
    sleeps = []
    monkeypatch.setattr(deals, "sleep", sleeps.append)
    monkeypatch.setattr(deals, "AUTOSXCHANGE_DELAY", 0.1)
    attempts = {"n": 0}
    class FakeResp:
        def __init__(self, data):
            self.data = data
        def __enter__(self):
            return BytesIO(self.data)
        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=20):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise HTTPError(req.full_url, 429, "Too Many Requests", {"Retry-After": "2"}, None)
        return FakeResp(json.dumps({"result": {"structuredContent": {"results": [], "total": 0}}}).encode())

    monkeypatch.setattr(deals, "urlopen", fake_urlopen)
    assert deals.autosxchange_call("search_listings", {"page": 1}) == {"results": [], "total": 0}
    assert attempts["n"] == 2 and sleeps == [2.25]

    # 3. Texas trade-in tax credit reduces estimated OTD and passes --otd-budget.
    source = tmp_path / "trucks.csv"
    source.write_text(
        "vin,year,make,model,trim,drivetrain,price,mileage,distance_miles\n"
        "TRUCK1,2024,Toyota,Tacoma,SR5,4WD,40000,20000,10\n"
    )
    # Without trade-in: 40000 + 2500 + 375 = 42875 (>= 42500)
    # With $10,000 trade-in: 40000 + 0.0625*(30000) + 375 = 42250 (< 42500)
    assert main(["deals", "--input", str(source), "--min-score", "1", "--otd-budget", "42500", "--trade-in", "10000"]) == 0
    out = capsys.readouterr().out
    assert "TRUCK1" in out
    assert "est. TX OTD $42,250" in out
    assert "$10,000 trade-in tax credit" in out


def test_vin_prefix_and_mileage_adjusted_comps_and_flat_budget_fit():
    from appraisenet import deal_rating

    # Target has missing specs and high mileage (124k mi), plus a bad spec-blind provider comp ($28,995).
    target = deals.Deal(
        deals.Listing("3TYRX5GN4PT073093", 2023, "Toyota", "Tacoma", "", "", 17995, 124320, 20, "Dealer A", ""),
        5, 28995.0, 37.9, "AutosXchange market value",
    )
    peers = [
        deals.Deal(
            deals.Listing(f"3TYRX5GN{i}PT00000{i}", 2023, "Toyota", "Tacoma", "SR Access Cab 2WD", "2WD", 27500, 40000, 15, f"D{i}", ""),
            0, None, None, "AutosXchange market value",
        )
        for i in range(1, 4)
    ]
    enriched = deals.enrich_local_comps([target, *peers])
    fixed = enriched[0]
    assert fixed.listing.drivetrain == "2WD"
    assert fixed.benchmark == "mileage-adjusted same-VIN-build median"
    # 27500 + (40000 - 124320) * 0.13 = 16538.4 -> target at $17,995 is above market, not -37.9%!
    assert fixed.reference_price < 18000
    assert fixed.discount_pct < 0

    # Anything at or under budget scores 100 on budget_fit so a $38k 4WD isn't penalized vs a $20k 2WD.
    r_high = deal_rating.rate_deal(
        deals.Deal(deals.Listing("V1", 2025, "Toyota", "Tacoma", "TRD Off-Road", "4WD", 37995, 8557, 20, "D", ""), 15, 41997, 9.5),
        current_year=2026, budget=41000, preferred_trims=frozenset(), preferred_upgrades=frozenset(),
    )
    assert r_high.components["budget_fit"] == 100


def test_trim_family_comp_separation_and_package_scoring():
    from appraisenet import deal_rating

    # Shared vin[:8] 5TFLA5DB across SR ($40k) and SR5 ($43k) must not mix SR into SR5 comps.
    sr5_target = deals.Deal(deals.Listing("5TFLA5DB6SX257015", 2025, "Toyota", "Tundra", "SR5 CrewMax", "4WD", 39887, 11767, 10, "D", ""), 0, None, None)
    sr5_peers = [
        deals.Deal(deals.Listing(f"5TFLA5DB{i}SX00000{i}", 2025, "Toyota", "Tundra", "SR5", "4WD", 43200 + i * 100, 15000, 10, f"D{i}", ""), 0, None, None)
        for i in range(1, 4)
    ]
    sr_noise = [
        deals.Deal(deals.Listing(f"5TFLA5DB{i}SX10000{i}", 2025, "Toyota", "Tundra", "SR", "4WD", 38500, 15000, 10, f"S{i}", ""), 0, None, None)
        for i in range(4, 7)
    ]
    enriched = deals.enrich_local_comps([sr5_target, *sr5_peers, *sr_noise])
    assert enriched[0].benchmark == "same-VIN-build & trim median"
    assert enriched[0].reference_price >= 43200

    # Higher trim + documented packages + 4WD outscores base 2WD SR at equal market discount.
    loaded = deals.Deal(
        deals.Listing.from_row({
            "vin": "L1", "year": 2024, "make": "Toyota", "model": "Tacoma",
            "trim": "TRD Off-Road", "drivetrain": "4WD", "price": 38224, "mileage": 13678, "distance_miles": 22,
            "upgrades": "TRD Off-Road Upgrade Package|Heated Seats|Premium Audio|Wireless Charging",
        }),
        12, 38904, 1.7,
    )
    base = deals.Deal(
        deals.Listing.from_row({
            "vin": "B1", "year": 2024, "make": "Toyota", "model": "Tacoma",
            "trim": "SR", "drivetrain": "2WD", "price": 32000, "mileage": 13678, "distance_miles": 22,
        }),
        12, 32553, 1.7,
    )
    r_loaded = deal_rating.rate_deal(loaded, current_year=2026, budget=41000, preferred_trims=frozenset(), preferred_upgrades=frozenset())
    r_base = deal_rating.rate_deal(base, current_year=2026, budget=41000, preferred_trims=frozenset(), preferred_upgrades=frozenset())
    assert r_loaded.components["trim_fit"] == 85
    assert r_loaded.components["upgrades"] == 100
    assert r_loaded.score > r_base.score


def test_reliability_rubric_and_score_details_output(tmp_path, capsys):
    from appraisenet import deal_rating

    # Tacoma rubric: 2023 V6 (95) > 2026 (82) > 2024 SR5 (66) > 2024 TRD Off-Road (61) > 2024 Hybrid (54)
    t23_v6 = deals.Listing("V1", 2023, "Toyota", "Tacoma", "SR5 V6", "4WD", 33000, 30000, 10, "D", "")
    t23_i4 = deals.Listing("V2", 2023, "Toyota", "Tacoma", "SR 2.7L I4", "2WD", 28000, 30000, 10, "D", "")
    t26 = deals.Listing("V3", 2026, "Toyota", "Tacoma", "SR5", "4WD", 39000, 10, 10, "D", "")
    t24_mt = deals.Listing("V4", 2024, "Toyota", "Tacoma", "SR5 MT", "4WD", 36000, 15000, 10, "D", "")
    t24_or = deals.Listing("V5", 2024, "Toyota", "Tacoma", "TRD Off-Road", "4WD", 38000, 15000, 10, "D", "")
    t24_hyb = deals.Listing("V6", 2024, "Toyota", "Tacoma", "TRD Off-Road Hybrid", "4WD", 38000, 15000, 10, "D", "")
    assert deal_rating.score_reliability(t23_i4)[0] == 99
    assert deal_rating.score_reliability(t23_v6)[0] == 95
    assert deal_rating.score_reliability(t26)[0] == 82
    assert deal_rating.score_reliability(t24_mt)[0] == 70
    assert deal_rating.score_reliability(t24_or)[0] == 61
    assert deal_rating.score_reliability(t24_hyb)[0] == 49

    # Tundra rubric: 2021 V8 (97) > 2025 (74) > 2023 Hybrid (55) > 2023 non-hybrid (45) > >75k 2023 non-hybrid (35)
    u21 = deals.Listing("U1", 2021, "Toyota", "Tundra", "SR5", "4WD", 36000, 50000, 10, "D", "")
    u25 = deals.Listing("U2", 2025, "Toyota", "Tundra", "SR5", "4WD", 39887, 11767, 10, "D", "")
    u23_hyb = deals.Listing("U3", 2023, "Toyota", "Tundra", "Limited Hybrid", "4WD", 41000, 55000, 10, "D", "")
    u23_gas = deals.Listing("U4", 2023, "Toyota", "Tundra", "SR5", "4WD", 36000, 55000, 10, "D", "")
    u23_hi = deals.Listing("U5", 2023, "Toyota", "Tundra", "SR5", "4WD", 32000, 90000, 10, "D", "")
    assert deal_rating.score_reliability(u21)[0] == 97
    assert deal_rating.score_reliability(u25)[0] == 74
    assert deal_rating.score_reliability(u23_hyb)[0] == 55
    assert deal_rating.score_reliability(u23_gas)[0] == 45
    assert deal_rating.score_reliability(u23_hi)[0] == 35

    # Non-Toyota fallbacks
    assert deal_rating.score_reliability(deals.Listing("C1", 2026, "Chevrolet", "Silverado", "Custom", "2WD", 36000, 0, 10, "D", ""))[0] == 72
    assert deal_rating.score_reliability(deals.Listing("R1", 2025, "Ram", "1500", "Tradesman", "2WD", 38000, 0, 10, "D", ""))[0] == 58
    assert deal_rating.score_reliability(deals.Listing("X1", 2024, "Ford", "F-150", "XLT", "4WD", 38000, 20000, 10, "D", ""))[0] == 70

    # CLI --score-details prints reliability and Reliability notes
    source = tmp_path / "trucks.csv"
    source.write_text(
        "vin,year,make,model,trim,drivetrain,price,mileage,distance_miles\n"
        "VIN1,2021,Toyota,Tundra,SR5,4WD,35000,40000,10\n"
        "VIN2,2021,Toyota,Tundra,SR5,4WD,38000,40000,10\n"
        "VIN3,2021,Toyota,Tundra,SR5,4WD,38500,40000,10\n"
        "VIN4,2021,Toyota,Tundra,SR5,4WD,39000,40000,10\n"
    )
    assert main(["deals", "--input", str(source), "--min-score", "1", "--limit", "1", "--score-details"]) == 0
    out = capsys.readouterr().out
    assert "reliability 97" in out
    assert "Reliability notes: 2019-2021 5.7L V8 Tundra (gold-standard durability)" in out
