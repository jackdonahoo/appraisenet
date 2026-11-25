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
    assert payload["rating_weights"]["market_price"] == 60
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
        pages.append((params["radius_mi"], params["page"]))
        if params["radius_mi"] == 100:
            return {"total": 0, "results": []}
        return {"total": 101, "results": [{"seller": {"type": "private"}}] * 25}

    monkeypatch.setattr(deals, "autosxchange_page", page)
    assert main(["deals", "--min-score", "1", "--model", "Tacoma", "--condition", "used", "--no-history"]) == 0
    assert pages == [(150, 1), (150, 2), (150, 3), (150, 4), (100, 1)]
    output = capsys.readouterr().out
    assert "100 of 101 provider matches retrieved" in output
    assert "0 matches with asking prices" in output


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


def test_default_score_cutoff_excludes_90_from_terminal_and_report(tmp_path, monkeypatch, capsys):
    from appraisenet import deal_rating

    source = tmp_path / "trucks.csv"
    source.write_text(
        "vin,year,make,model,trim,drivetrain,price,mileage,distance_miles\n"
        "LOW,2024,Toyota,Tacoma,SR5,4WD,34000,20000,10\n"
        "HIGH,2024,Toyota,Tacoma,SR5,4WD,35000,20000,10\n"
    )
    report = tmp_path / "report.json"

    def rating(deal, **kwargs):
        return deal_rating.DealRating(90 if deal.listing.vin == "LOW" else 91, "high", {}, (), None)

    monkeypatch.setattr(deal_rating, "rate_deal", rating)
    assert main(["deals", "--input", str(source), "--report", str(report), "--sort", "price"]) == 0
    output = capsys.readouterr().out
    assert "91/100" in output
    assert "LOW" not in output
    payload = json.loads(report.read_text())
    assert payload["min_score"] == 91
    assert payload["candidates_rated"] == 2
    assert [deal["listing"]["vin"] for deal in payload["results"]] == ["HIGH"]
