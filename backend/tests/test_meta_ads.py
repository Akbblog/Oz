"""Active Advertisers (Meta Ad Library) search mode.

No browser or network: the Ad Library payload is a fixture, and the search
behind a unit is faked the same way the Maps scraper is in the job tests.
"""

import asyncio
import json
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

import meta_ads


# --------------------------------------------------------------------------- #
# parsing Meta's payload
# --------------------------------------------------------------------------- #

def _ad(archive_id, page_id, name, link=None, active=True, categories=("Plumber",), caption=None, deleted=False):
    return {
        "ad_archive_id": str(archive_id), "page_id": str(page_id), "page_name": name, "is_active": active,
        "page_is_deleted": deleted,
        "snapshot": {"page_id": str(page_id), "page_name": name, "link_url": link, "caption": caption,
                     "page_profile_uri": f"https://www.facebook.com/{page_id}/",
                     "page_categories": list(categories)},
    }


def _html(ads):
    blob = json.dumps({"require": [["x", {"__bbox": {"result": {"data": {"search_results": {"edges": [
        {"node": {"collated_results": ads}}]}}}}}]]})
    return f'<html><script type="application/json" data-sjs>{blob}</script><script type="application/json">{{"a":1}}</script></html>'


def test_ads_are_read_from_the_page_and_from_scroll_answers():
    ads = [_ad(111, 1, "Acme Plumbing", "https://www.acmeplumbing.com/book?utm=x"), _ad(112, 2, "High Tide Plumbing")]
    assert [a["ad_archive_id"] for a in meta_ads.extract_ads(_html(ads))] == ["111", "112"]
    graphql = json.dumps({"data": {"ad_library_main": {"edges": [{"node": ads[0]}]}}}) + "\n" + json.dumps({"x": 1})
    assert [a["ad_archive_id"] for a in meta_ads.extract_ads(graphql)] == ["111"]
    # Anything unexpected yields nothing rather than failing the search.
    assert meta_ads.extract_ads("") == [] and meta_ads.extract_ads("<html>ad_archive_id {broken") == []


def test_one_advertiser_per_page_with_an_active_ad_link_and_its_own_website():
    advertisers = meta_ads.advertisers_from_ads([
        _ad(111, 1, "Acme Plumbing", "https://www.facebook.com/acme"),          # social link: not a website
        _ad(112, 1, "Acme Plumbing", "https://www.acmeplumbing.com/book?utm=x"),
        _ad(113, 2, "High Tide Plumbing", None, caption="hightide.example"),
        _ad(114, 3, "Stopped Co", "https://stopped.example", active=False),      # not running now
        _ad(115, 4, "Gone Co", "https://gone.example", deleted=True),
        _ad("not-a-number", 5, "Odd Co"),
    ])
    assert [a["page_name"] for a in advertisers] == ["Acme Plumbing", "High Tide Plumbing"]
    acme, tide = advertisers
    assert acme["ad_url"] == "https://www.facebook.com/ads/library/?id=111"
    assert acme["website"] == "https://acmeplumbing.com/"
    assert tide["website"] == "https://hightide.example/" and tide["page_categories"] == ["Plumber"]


def test_search_url_asks_for_active_ads_in_the_country():
    url = meta_ads.search_url("US", "roofing contractor")
    assert "active_status=active" in url and "country=US" in url and "ad_type=all" in url
    assert "q=roofing+contractor" in url


# --------------------------------------------------------------------------- #
# matching and the state filter
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("advertiser,listing,expected", [
    ("Acme Plumbing", "Acme Plumbing LLC", True),
    ("Acme Plumbing", "Acme Plumbing - Dallas", True),
    ("Benjamin Franklin Plumbing", "Benjamin Franklin Plumbing of Austin", True),
    ("Acme Plumbing", "Apex Roofing", False),
    ("Angi", "Angie's Diner", False),
    ("", "Acme", False),
])
def test_names_match(advertiser, listing, expected):
    assert meta_ads.names_match(advertiser, listing) is expected


def test_same_business_accepts_a_shared_website_even_when_names_differ():
    advertiser = {"page_name": "Call Stegall", "website": "https://callstegall.com/"}
    assert meta_ads.same_business(advertiser, {"business_name": "Stegall Mechanical", "website": "https://www.callstegall.com/careers"})
    assert not meta_ads.same_business(advertiser, {"business_name": "Other Mechanical", "website": "https://other.example"})


@pytest.mark.parametrize("address,region,country,places,expected", [
    ("123 Main St, Dallas, TX 75201, United States", "Texas", "USA", (), True),
    ("123 Texas Ave, Shreveport, LA 71101, United States", "Texas", "USA", (), False),   # a street named Texas
    ("500 Georgia Ave NW, Washington, DC 20001", "Georgia", "USA", (), False),
    ("1 King St W, Toronto, ON M5H 1A1, Canada", "Ontario", "Canada", (), True),
    ("1 George St, Sydney NSW 2000, Australia", "New South Wales", "Australia", (), True),
    ("Sheikh Zayed Rd - Dubai - United Arab Emirates", "Dubai", "UAE", (), True),
    ("Khalifa St - Al Ain - Abu Dhabi - United Arab Emirates", "Dubai", "UAE", (), False),
    # UK addresses name the city, not the region: the region's listed places decide.
    ("12 High St, Croydon CR0 1AA, United Kingdom", "Greater London", "UK", ("Croydon, Greater London",), True),
    ("12 High St, Leeds LS1 1AA, United Kingdom", "Greater London", "UK", ("Croydon, Greater London",), False),
    # A foreign address that happens to contain a Texas city's name.
    ("S-12A Heights near Orange Line, Sabzazar, Lahore, 54572, Pakistan", "Texas", "USA", ("Orange, Texas",), False),
    ("12 Main St, Orange, Texas, United States", "Texas", "USA", ("Orange, Texas",), True),
    ("King Fahd Rd, Riyadh 12271, Saudi Arabia", "Riyadh", "KSA", (), True),
    # Local Gulf addresses stop at the emirate or the city, with no country.
    ("Al Ittihad Rd - Port Saeed - Deira - Dubai", "Dubai", "UAE", (), True),
    ("Khalifa St - Central District - Al Ain", "Abu Dhabi", "UAE", ("Al Ain, Abu Dhabi",), True),
    ("Al Teneiji Building, First Floor 102 - Sharjah", "Dubai", "UAE", (), False),
    ("Riyadh Tower, Karachi, Pakistan", "Riyadh", "KSA", (), False),
    ("", "Texas", "USA", (), False),                                                   # unverified location
])
def test_address_in_region(address, region, country, places, expected):
    assert meta_ads.address_in_region(address, region, country, places) is expected


def test_units_are_one_state_each_in_one_supported_country(test_db):
    assert meta_ads.normalize_units(["All areas, Texas", "California", "All areas, Texas"]) == [
        "All areas, Texas", "All areas, California"]
    for bad, message in [
        (["Atlantis"], "not recognised"),
        (["All areas, Anhui"], "not available for China"),
        (["Texas", "Ontario"], "one country"),
        ([], "at least one"),
    ]:
        with pytest.raises(meta_ads.UnitError) as err:
            meta_ads.normalize_units(bad)
        assert message in str(err.value)


# --------------------------------------------------------------------------- #
# the search itself, with the browser parts faked
# --------------------------------------------------------------------------- #

class _FakeMaps:
    """Stands in for GoogleBusinessScraper.lookup_business."""

    def __init__(self, listings):
        self.listings = listings
        self.lookups = []
        self.page = object()

    async def lookup_business(self, name, area, *, accept=None, want_email=False, max_candidates=3):
        self.lookups.append((name, area))
        for listing in self.listings.get(name, []):
            if accept is None or accept(listing):
                return {**listing, "email": listing.get("email", "")}
        return None

    async def close(self):
        pass


def _maps_url(n):
    return f"https://www.google.com/maps/place/Biz+{n}/data=!4m7!3m6!1s0x3e45c{n:04x}:0x{n:08x}!8m2"


def test_a_unit_keeps_only_advertisers_verified_in_the_state(test_db):
    maps = _FakeMaps({
        "Acme Plumbing": [{"business_name": "Acme Plumbing LLC", "phone": "(214) 555-0100", "website": "",
                           "address": "1 Elm St, Dallas, TX 75201, United States", "google_maps_url": _maps_url(1),
                           "email": "hi@acme.example"}],
        "Florida Drains": [{"business_name": "Florida Drains", "phone": "1", "website": "",
                            "address": "9 Ocean Dr, Miami, FL 33139, United States", "google_maps_url": _maps_url(2)}],
        "Lone Star Rooter": [{"business_name": "Totally Different", "phone": "2", "website": "",
                              "address": "5 Oak St, Austin, TX 78701, United States", "google_maps_url": _maps_url(3)}],
    })
    search = meta_ads.ActiveAdvertiserSearch(maps)
    queries = []

    async def fake_fetch(code, query, wanted, should_stop=None):
        queries.append((code, query))
        return meta_ads.advertisers_from_ads([
            _ad(111, 1, "Acme Plumbing", "https://acmeplumbing.example/x"),
            _ad(112, 2, "Florida Drains"),          # real business, wrong state
            _ad(113, 3, "Lone Star Rooter"),        # Maps found someone else
            _ad(114, 4, "Nowhere Online"),          # no Maps listing: location unverified
        ])

    search.fetch_advertisers = fake_fetch
    seen = []

    async def on_result(i, total, data):
        seen.append(data["business_name"])

    results = asyncio.run(search.scrape_location("plumber", meta_ads.AREA_LABEL, "Texas", 5, on_result=on_result))
    assert seen == ["Acme Plumbing LLC"] and len(results) == 1
    lead = results[0]
    assert lead["ad_url"] == "https://www.facebook.com/ads/library/?id=111"
    assert lead["website"] == "https://acmeplumbing.example/"          # Maps had none: the ad's site fills in
    assert lead["phone"] == "(214) 555-0100" and lead["email"] == "hi@acme.example"
    assert (lead["city"], lead["state"], lead["category"]) == ("All areas", "Texas", "plumber")
    assert queries == [("US", "plumber Texas"), ("US", "plumber")]      # the state-specific list first
    assert maps.lookups[0] == ("Acme Plumbing", "Texas, USA")
    assert len(maps.lookups) == 4, "each advertiser is looked up once, not once per query"


# --------------------------------------------------------------------------- #
# job flow: admin only, same charge, same runner
# --------------------------------------------------------------------------- #

def _user(conn, username, role="user", balance=1000):
    from auth import get_password_hash

    cur = conn.cursor()
    cur.execute(
        "INSERT INTO users (username, email, password_hash, is_approved, is_admin, role, created_at, credit_balance) "
        "VALUES (?, ?, ?, 1, ?, ?, ?, ?)",
        (username, f"{username}@example.com", get_password_hash("pw-strong-123"),
         1 if role in ("admin", "owner") else 0, role, datetime.now().isoformat(), balance),
    )
    conn.commit()
    return cur.lastrowid


def _headers(client, username):
    r = client.post("/api/auth/login", json={"username": username, "password": "pw-strong-123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_only_admins_can_start_it_and_it_costs_what_a_maps_search_costs(db_connection):
    import job_service
    from main import app

    _user(db_connection, "plain_user")
    admin_id = _user(db_connection, "boss", role="admin")
    client = TestClient(app)
    body = {"category": "plumber", "cities_data": ["All areas, Texas", "All areas, California"],
            "max_results_per_city": 5, "source": "meta_ads"}

    refused = client.post("/api/jobs", json=body, headers=_headers(client, "plain_user"))
    assert refused.status_code == 403
    cur = db_connection.cursor()
    cur.execute("SELECT COUNT(*) FROM jobs")
    assert cur.fetchone()[0] == 0, "nothing is created or charged for a refused request"

    h = _headers(client, "boss")
    assert client.post("/api/jobs", json={**body, "cities_data": ["All areas, Anhui"]}, headers=h).status_code == 422
    assert client.post("/api/jobs", json={**body, "cities_data": ["Dallas, Nowhere"]}, headers=h).status_code == 422
    assert client.post("/api/jobs", json={**body, "source": "bing"}, headers=h).status_code == 422

    made = client.post("/api/jobs", json={**body, "cities_data": ["Texas", "All areas, California"]}, headers=h)
    assert made.status_code == 200, made.text
    job = made.json()
    assert job["source"] == "meta_ads" and job["cities"] == ["All areas, Texas", "All areas, California"]
    assert job["country"] == "USA" and job["regions"] == ["Texas", "California"]
    expected = job_service.estimate_cost(2, 5)
    assert job["credit_charged"] == expected
    cur.execute("SELECT credit_balance FROM users WHERE id = ?", (admin_id,))
    assert cur.fetchone()[0] == 1000 - expected

    listed = client.get("/api/jobs", headers=h).json()["jobs"][0]
    assert listed["source"] == "meta_ads"
    # An ordinary search is unchanged and reports its source.
    plain = client.post("/api/jobs", json={"category": "cafe", "cities_data": ["Doha, Qatar"]},
                        headers=_headers(client, "plain_user"))
    assert plain.status_code == 200 and plain.json()["source"] == "maps"


def test_the_runner_saves_ad_links_and_settles_like_any_search(db_connection, monkeypatch):
    import job_service
    import main

    admin_id = _user(db_connection, "runner_admin", role="admin")
    made = job_service.create_job_atomic(
        user_id=admin_id, category="plumber", cities=["All areas, Texas", "All areas, California"],
        max_results_per_city=3, idempotency_key=None, source="meta_ads")
    job_id = made["job_id"]
    units = []

    class FakeMaps:
        def __init__(self, *a, **k):
            pass

        async def close(self):
            pass

    async def fake_unit(self, category, city, state, max_results=10, *, on_result=None, should_stop=None,
                        exclude_keys=None, **_):
        units.append((city, state, max_results))
        found = [1, 2] if state == "Texas" else []
        for i, n in enumerate(found):
            await on_result(i, len(found), {
                "business_name": f"Advertiser {n}", "phone": "1", "website": "https://a.example/", "email": "",
                "address": "Dallas, TX 75201", "category": category, "city": city, "state": state,
                "google_maps_url": _maps_url(n), "ad_url": meta_ads.ad_url(9000 + n)})
        return []

    monkeypatch.setattr(main, "GoogleBusinessScraper", FakeMaps)
    monkeypatch.setattr(meta_ads.ActiveAdvertiserSearch, "scrape_location", fake_unit)
    monkeypatch.setattr(main, "_HEARTBEAT_SECONDS", 0.05)

    assert job_service.claim_job(job_id, "w1")
    asyncio.run(main.run_job_by_id(job_id, "w1"))

    assert units == [("All areas", "Texas", 3), ("All areas", "California", 3)]
    cur = db_connection.cursor()
    job = job_service.fetch_job_row(cur, job_id)
    assert job["status"] == "completed" and job["source"] == "meta_ads" and job["settled_at"]
    payload = job_service.job_payload(cur, job)
    assert [r["ad_url"] for r in payload["results"]] == [
        "https://www.facebook.com/ads/library/?id=9001", "https://www.facebook.com/ads/library/?id=9002"]
    # Charged for 2 states x 3 leads; 2 leads delivered: the unused slots come back.
    cfg = job_service.search_billing_config([])
    earned = cfg["base"] + 2 * cfg["per_city"] + 2 * cfg["per_result"]
    assert int(job["credit_refunded"]) == int(job["credit_charged"]) - max(earned, cfg["min_job"])

    # The download carries the ad link as its own column.
    from io import BytesIO
    from openpyxl import load_workbook

    sheet = load_workbook(BytesIO(main.create_formatted_xlsx(payload["results"], "plumber", "Texas"))).active
    assert sheet.cell(row=1, column=10).value == "Active Ad"
    assert sheet.cell(row=2, column=10).hyperlink.target == "https://www.facebook.com/ads/library/?id=9001"
    plain = load_workbook(BytesIO(main.create_formatted_xlsx(
        [{**payload["results"][0], "ad_url": None}], "cafe", "Doha"))).active
    assert plain.max_column == 9, "ordinary exports keep their nine columns"
