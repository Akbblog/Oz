"""The Asia pass (2026-12): 42 countries added to the location catalog.

The existing catalog tests already check every data file is well formed; these
cover what only matters once there are many countries: nothing collides.
"""

import locations
import meta_ads

ORIGINAL = ["USA", "UK", "UAE", "KSA", "Australia", "Canada", "India", "Qatar", "Indonesia", "Malaysia",
            "Singapore", "China", "Finland", "Germany", "France"]


def test_the_original_countries_come_first_and_all_new_ones_are_registered():
    keys = list(locations.COUNTRY_DATA_FILES)
    assert keys[:15] == ORIGINAL
    new = keys[15:57]
    assert len(new) == 42 and new == sorted(new)
    assert keys[57:] == ["Brazil"]
    assert "North Korea" not in keys
    for country in ("Pakistan", "Japan", "Turkey", "South Korea", "Hong Kong", "Timor-Leste", "Palestine"):
        assert country in new
    for country in new:
        assert locations.COUNTRY_REGION_FIELD[country]
        assert locations.load_country_data(country), country


def test_region_names_and_places_are_unique_across_every_country():
    """A region must name one country, and a "City, Region" string one place:
    job history, the Find flow and the state filter all resolve by these strings."""
    regions, places = {}, {}
    for country in locations.COUNTRY_DATA_FILES:
        for region, items in locations.load_country_data(country).items():
            assert regions.setdefault(region.casefold(), country) == country, (region, country)
            if country in ORIGINAL:
                continue  # the older files are covered by their own curation tests
            assert "," not in region
            for item in items:
                assert item == f"{item.split(',')[0].strip()}, {region}", (country, item)
                assert places.setdefault(item.casefold(), country) == country, item


def test_new_places_resolve_to_their_country_and_region():
    assert locations.resolve_location("Lahore, Punjab (Pakistan)") == ("Pakistan", "Punjab (Pakistan)")
    # India keeps its own Punjab, and the US state of Georgia is not the country.
    assert locations.find_country_for_region("Punjab") == "India"
    assert locations.find_country_for_region("Georgia") == "USA"
    assert locations.resolve_location("Atlanta, Georgia")[0] == "USA"
    for country in list(locations.COUNTRY_DATA_FILES)[15:57]:
        region, items = next(iter(locations.load_country_data(country).items()))
        assert locations.resolve_location(items[0]) == (country, region)
        assert locations.derive_job_location(items[:2])["country"] == country


def test_searching_by_country_name_or_alias_finds_its_regions():
    assert "Punjab (Pakistan)" in locations.country_query_suffixes("pakistan")
    assert "South Korea" in locations.country_query_suffixes("korea")
    assert "Turkey" in locations.country_query_suffixes("turkiye")


def test_active_advertisers_covers_the_new_countries_meta_serves(test_db):
    new = list(locations.COUNTRY_DATA_FILES)[15:57]
    assert {c for c in new if c not in meta_ads.COUNTRY_CODES} == {"Iran", "Syria"}
    codes = [meta_ads.COUNTRY_CODES[c] for c in meta_ads.COUNTRY_CODES]
    assert len(codes) == len(set(codes)) and all(len(c) == 2 and c.isupper() for c in codes)
    assert meta_ads.normalize_units(["Punjab (Pakistan)"]) == ["All areas, Punjab (Pakistan)"]
    assert meta_ads.address_in_region("12 Mall Rd, Lahore, Punjab 54000, Pakistan", "Punjab (Pakistan)", "Pakistan",
                                      ("Lahore, Punjab (Pakistan)",))
    assert not meta_ads.address_in_region("12 Mall Rd, Ludhiana, Punjab 141001, India", "Punjab (Pakistan)",
                                          "Pakistan", ("Lahore, Punjab (Pakistan)",))
    # The region's plain name counts too: addresses say "Punjab", not "Punjab (Pakistan)".
    assert meta_ads.address_in_region("Canal Rd, Faisalabad, Punjab, Pakistan", "Punjab (Pakistan)", "Pakistan", ())
    assert meta_ads.address_in_region("1 Chome Marunouchi, Chiyoda City, Tokyo 100-0005, Japan", "Tokyo Prefecture",
                                      "Japan", ())
    assert meta_ads.address_in_region("Japan, 160-0022 Tokyo, Shinjuku City, Shinjuku, 3 Chome-24-2", "Tokyo Prefecture",
                                      "Japan", ())
    assert not meta_ads.address_in_region("Japan Tobacco Rd, Tokyo Tower, Manila, Philippines", "Tokyo Prefecture",
                                          "Japan", ())
    # Brazil: the catalog is plain ASCII, Maps writes the accents.
    assert meta_ads.COUNTRY_CODES["Brazil"] == "BR"
    assert locations.resolve_location("Campinas, Sao Paulo State") == ("Brazil", "Sao Paulo State")
    assert meta_ads.address_in_region("Av. Paulista, 1000 - Bela Vista, S\u00e3o Paulo - SP, 01310-100, Brazil",
                                      "Sao Paulo State", "Brazil", ())
    assert meta_ads.address_in_region("R. \u00c1lvares Cabral, 50 - Centro, Ribeir\u00e3o Preto - SP, 14010-080, Brazil",
                                      "Sao Paulo State", "Brazil", ("Ribeirao Preto, Sao Paulo State",))
    assert not meta_ads.address_in_region("Av. Atl\u00e2ntica, 1702 - Copacabana, Rio de Janeiro - RJ, 22021-001, Brazil",
                                          "Sao Paulo State", "Brazil", ("Campinas, Sao Paulo State",))
    assert meta_ads.address_in_region("Kadikoy, 34710 Istanbul, Türkiye", "Istanbul Province", "Turkey",
                                      ("Kadikoy, Istanbul Province",))
