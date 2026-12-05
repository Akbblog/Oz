"""Active Advertisers: businesses that are running ads right now.

An admin-only search mode. The source is the public Meta Ad Library website
(``facebook.com/ads/library``), read logged-out with the same headless browser
the Maps search uses. Meta's official Ad Library API was not an option: outside
the EU it only returns political ads, so it cannot answer "who is advertising
plumbing in Texas".

How one unit (a state or region) is answered:

1. Ask the Ad Library for *active* ads in the country matching the niche.
   The library only knows the country an ad runs in, never the state.
2. Reduce the ads to advertisers (one per Facebook page).
3. Look each advertiser up with the existing Google Maps business lookup,
   which supplies the phone, address, website and email, and gives a verified
   location. Only advertisers whose address is in the selected state are kept.

Everything that parses Meta's payload is a pure function so it can be tested
without a browser; :class:`ActiveAdvertiserSearch` does the browsing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlencode, urlparse

logger = logging.getLogger(__name__)

SOURCE_MAPS = "maps"
SOURCE_META_ADS = "meta_ads"
SOURCES = (SOURCE_MAPS, SOURCE_META_ADS)

# A unit of this search is a whole state, stored in the job's city list as
# "All areas, <State>" so the runner, billing and refunds work unchanged.
AREA_LABEL = "All areas"

# Country keys of locations.COUNTRY_DATA_FILES -> Ad Library country code.
# China is absent on purpose: Meta does not deliver ads there.
COUNTRY_CODES: Dict[str, str] = {
    "USA": "US", "UK": "GB", "UAE": "AE", "KSA": "SA", "Australia": "AU", "Canada": "CA", "India": "IN",
    "Qatar": "QA", "Indonesia": "ID", "Malaysia": "MY", "Singapore": "SG", "Finland": "FI", "Germany": "DE",
    "France": "FR",
    # Asia pass (2026-12); Iran and Syria are left out: Meta delivers no ads there.
    "Afghanistan": "AF", "Armenia": "AM", "Azerbaijan": "AZ", "Bahrain": "BH", "Bangladesh": "BD", "Bhutan":
    "BT", "Brunei": "BN", "Cambodia": "KH", "Cyprus": "CY", "Georgia": "GE", "Hong Kong": "HK", "Iraq":
    "IQ", "Israel": "IL", "Japan": "JP", "Jordan": "JO", "Kazakhstan": "KZ", "Kuwait": "KW", "Kyrgyzstan":
    "KG", "Laos": "LA", "Lebanon": "LB", "Macau": "MO", "Maldives": "MV", "Mongolia": "MN", "Myanmar": "MM",
    "Nepal": "NP", "Oman": "OM", "Pakistan": "PK", "Palestine": "PS", "Philippines": "PH", "South Korea":
    "KR", "Sri Lanka": "LK", "Taiwan": "TW", "Tajikistan": "TJ", "Thailand": "TH", "Timor-Leste": "TL",
    "Turkey": "TR", "Turkmenistan": "TM", "Uzbekistan": "UZ", "Vietnam": "VN", "Yemen": "YE",
    "Brazil": "BR",
}
# How the country is written in a Maps query.
COUNTRY_NAMES: Dict[str, str] = {
    "USA": "USA", "UK": "United Kingdom", "UAE": "United Arab Emirates", "KSA": "Saudi Arabia",
}

AD_LIBRARY_URL = "https://www.facebook.com/ads/library/"


def unit_timeout_seconds(max_results: int = 10) -> float:
    """Time allowed for one state. Longer than a Maps city: every advertiser
    costs one Maps lookup (about 20s), and many national advertisers are not
    in the state, so the allowance grows with the number of leads asked for."""
    try:
        base = max(120.0, float(os.getenv("META_ADS_UNIT_TIMEOUT_SECONDS", "900")))
    except ValueError:
        base = 900.0
    return min(3600.0, max(base, 60.0 * max(1, int(max_results or 1))))


def unit_entry(region: str) -> str:
    return f"{AREA_LABEL}, {region.strip()}"


class UnitError(ValueError):
    """A job's location list is not valid for this search mode."""


def normalize_units(entries: Iterable[str]) -> List[str]:
    """Validate and canonicalise the location list of an Active Advertisers job.

    Each entry names one state or region (``"All areas, Texas"``, or just
    ``"Texas"``). All must belong to one supported country.
    """
    from locations import find_country_for_region

    units: List[str] = []
    countries = set()
    for raw in entries:
        text = str(raw or "").strip()
        region = text.rsplit(",", 1)[1].strip() if "," in text else text
        country = find_country_for_region(region) if region else None
        if not country:
            raise UnitError(f"Choose a state or region from the list (not recognised: {text[:80]})")
        if country not in COUNTRY_CODES:
            raise UnitError(f"Active Advertisers is not available for {country}")
        countries.add(country)
        entry = unit_entry(region)
        if entry not in units:
            units.append(entry)
    if not units:
        raise UnitError("Choose at least one state or region")
    if len(countries) > 1:
        raise UnitError("Choose states from one country per search")
    return units


# --------------------------------------------------------------------------- #
# Meta payload parsing (pure)
# --------------------------------------------------------------------------- #

def search_url(country_code: str, query: str) -> str:
    return AD_LIBRARY_URL + "?" + urlencode({
        "active_status": "active", "ad_type": "all", "country": country_code, "q": query,
        "search_type": "keyword_unordered", "media_type": "all",
    })


def ad_url(ad_archive_id: Any) -> str:
    """Public link to one ad in the Ad Library."""
    return f"{AD_LIBRARY_URL}?id={ad_archive_id}"


_JSON_SCRIPT_RE = re.compile(r'<script type="application/json"[^>]*>(.*?)</script>', re.S)


def _walk(node: Any, found: List[Dict[str, Any]]) -> None:
    if isinstance(node, dict):
        if "ad_archive_id" in node and isinstance(node.get("snapshot"), dict):
            found.append(node)
        for value in node.values():
            _walk(value, found)
    elif isinstance(node, list):
        for value in node:
            _walk(value, found)


def extract_ads(payload: str) -> List[Dict[str, Any]]:
    """Ad objects from an Ad Library page (HTML) or one of its GraphQL answers
    (one JSON document per line). Unknown shapes yield nothing, never raise."""
    found: List[Dict[str, Any]] = []
    text = payload or ""
    if "ad_archive_id" not in text:
        return found
    chunks = _JSON_SCRIPT_RE.findall(text) if "<script" in text else text.split("\n")
    for chunk in chunks:
        if "ad_archive_id" not in chunk:
            continue
        try:
            _walk(json.loads(chunk), found)
        except (ValueError, RecursionError):
            continue
    return found


# Link targets that are not the advertiser's own website.
_NOT_A_WEBSITE = (
    "facebook.com", "fb.com", "fb.me", "instagram.com", "messenger.com", "m.me", "wa.me", "whatsapp.com",
    "threads.net", "threads.com", "youtube.com", "youtu.be", "tiktok.com", "linktr.ee", "bit.ly",
    "apps.apple.com", "play.google.com", "amazon.com", "amzn.to", "docs.google.com", "forms.gle",
)


def domain_of(url: Any) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    try:
        host = (urlparse(text).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def website_from_link(link_url: Any) -> str:
    """The advertiser's site root from an ad's destination link ('' when the
    link goes to a social profile, an app store or a shortener)."""
    host = domain_of(link_url)
    if not host or "." not in host:
        return ""
    if any(host == d or host.endswith("." + d) for d in _NOT_A_WEBSITE):
        return ""
    return f"https://{host}/"


def advertisers_from_ads(ads: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One entry per advertiser (Facebook page), in first-seen order, each with
    a link to one of its ads that is active now."""
    out: Dict[str, Dict[str, Any]] = {}
    for ad in ads:
        if ad.get("is_active") is False or ad.get("page_is_deleted"):
            continue
        snap = ad.get("snapshot") or {}
        page_id = str(ad.get("page_id") or snap.get("page_id") or "").strip()
        name = str(ad.get("page_name") or snap.get("page_name") or "").strip()
        archive_id = str(ad.get("ad_archive_id") or "").strip()
        if not page_id or not name or not archive_id.isdigit():
            continue
        entry = out.get(page_id)
        if entry is None:
            entry = out[page_id] = {
                "page_id": page_id, "page_name": name, "ad_url": ad_url(archive_id), "website": "",
                "page_url": str(snap.get("page_profile_uri") or ""),
                "page_categories": [str(c) for c in (snap.get("page_categories") or []) if c],
            }
        if not entry["website"]:
            entry["website"] = website_from_link(snap.get("link_url")) or website_from_link(snap.get("caption"))
    return list(out.values())


# --------------------------------------------------------------------------- #
# Matching an advertiser to a Maps listing, and the state filter (pure)
# --------------------------------------------------------------------------- #

_NAME_NOISE = re.compile(r"\b(llc|l\.l\.c|inc|ltd|limited|co|corp|company|the|and|of|official|plc|gmbh|pty)\b")
_NON_WORD = re.compile(r"[^a-z0-9]+")


def _name_key(name: Any) -> str:
    text = _NON_WORD.sub(" ", str(name or "").casefold())
    return " ".join(_NAME_NOISE.sub(" ", text).split())


def names_match(advertiser: Any, listing: Any) -> bool:
    """Is a Maps listing the same business as the advertiser's page name?"""
    a, b = _name_key(advertiser), _name_key(listing)
    if not a or not b:
        return False
    if a == b:
        return True
    # A branch listing ("Acme Plumbing - Dallas") or a longer legal name.
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= 5 and re.search(r"\b" + re.escape(shorter) + r"\b", longer):
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.82


def same_business(advertiser: Dict[str, Any], listing: Dict[str, Any]) -> bool:
    ad_domain, listing_domain = domain_of(advertiser.get("website")), domain_of(listing.get("website"))
    if ad_domain and listing_domain and ad_domain == listing_domain:
        return True
    return names_match(advertiser.get("page_name"), listing.get("business_name"))


# Postal abbreviations, for countries whose addresses use them for the state.
_STATE_CODES: Dict[str, Dict[str, str]] = {
    "USA": {
        "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA", "Colorado": "CO",
        "Connecticut": "CT", "Delaware": "DE", "Florida": "FL", "Georgia": "GA", "Hawaii": "HI", "Idaho": "ID",
        "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS", "Kentucky": "KY", "Louisiana": "LA",
        "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA", "Michigan": "MI", "Minnesota": "MN",
        "Mississippi": "MS", "Missouri": "MO", "Montana": "MT", "Nebraska": "NE", "Nevada": "NV",
        "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM", "New York": "NY", "North Carolina": "NC",
        "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK", "Oregon": "OR", "Pennsylvania": "PA",
        "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD", "Tennessee": "TN", "Texas": "TX",
        "Utah": "UT", "Vermont": "VT", "Virginia": "VA", "Washington": "WA", "West Virginia": "WV",
        "Wisconsin": "WI", "Wyoming": "WY", "District of Columbia": "DC", "Washington DC": "DC",
        "Washington D.C.": "DC",
    },
    "Canada": {
        "Alberta": "AB", "British Columbia": "BC", "Manitoba": "MB", "New Brunswick": "NB",
        "Newfoundland and Labrador": "NL", "Nova Scotia": "NS", "Ontario": "ON", "Prince Edward Island": "PE",
        "Quebec": "QC", "Saskatchewan": "SK", "Northwest Territories": "NT", "Nunavut": "NU", "Yukon": "YT",
    },
    "Australia": {
        "New South Wales": "NSW", "Victoria": "VIC", "Queensland": "QLD", "Western Australia": "WA",
        "South Australia": "SA", "Tasmania": "TAS", "Australian Capital Territory": "ACT",
        "Northern Territory": "NT",
    },
}


def _fold(text: str) -> str:
    """Lower case without accents, so "São Paulo" and "Sao Paulo" compare equal."""
    decomposed = unicodedata.normalize("NFKD", str(text or "").replace("\u0131", "i"))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def _contains_phrase(haystack: str, phrase: str) -> bool:
    haystack, phrase = _fold(haystack), _fold(phrase.strip())
    return bool(phrase) and re.search(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])", haystack) is not None


# How Maps (in English) ends an address in each country.
_ADDRESS_COUNTRY: Dict[str, Tuple[str, ...]] = {
    "USA": ("United States", "USA"), "UK": ("United Kingdom", "UK"), "UAE": ("United Arab Emirates", "UAE"),
    "KSA": ("Saudi Arabia", "KSA"),
    "Turkey": ("T\u00fcrkiye", "Turkiye", "Turkey"), "Macau": ("Macao", "Macau"), "Myanmar": ("Myanmar", "Burma"),
    "Timor-Leste": ("Timor-Leste", "East Timor"), "Palestine": ("Palestine", "West Bank", "Gaza"),
    "Brazil": ("Brazil", "Brasil"),
}


_REGION_WORDS = re.compile(
    r"\s+(province|governorate|region|prefecture|district|division|municipality|metropolis|"
    r"special city|metropolitan city|city|county|state|aimag)$", re.I)


def _plain_region_name(region: str) -> str:
    """"Punjab (Pakistan)" -> "Punjab"; "Tokyo Prefecture" -> "Tokyo" (how an address writes it)."""
    name = re.sub(r"\s*\([^)]*\)\s*$", "", region or "").strip()
    plain = _REGION_WORDS.sub("", name).strip()
    return plain if len(plain) >= 3 else name


def _address_ends_here(text: str, country: Optional[str], region: str, places: Sequence[str]) -> bool:
    """Is the last part of the address the country, the region or one of its places?

    Maps ends an address with the country ("..., TX 75201, United States") or,
    for local ones, with the emirate or city ("... - Deira - Dubai").
    """
    parts = re.split(r"\s*[,\u060c]\s*|\s+[-\u2013]\s+", text.strip())
    country_names = _ADDRESS_COUNTRY.get(country or "", (country,) if country else ())
    # East Asian addresses run the other way: "Japan, 160-0022 Tokyo, Shinjuku City, ...".
    if len(parts) > 1 and _fold(parts[0].strip()) in {_fold(n) for n in country_names}:
        return True
    last = parts[-1].casefold()
    names = list(_ADDRESS_COUNTRY.get(country or "", (country,) if country else ())) + [region]
    names += [str(p or "").split(",", 1)[0] for p in places]
    return any(len(n.strip()) >= 3 and _contains_phrase(last, n) for n in names if n) or not country


def address_in_region(address: Any, region: str, country: Optional[str], places: Iterable[str] = ()) -> bool:
    """Does a Maps address lie in the selected state or region?

    True when the address names the region, carries its postal abbreviation
    (``"Dallas, TX 75201"``), or names one of the region's listed ``places``
    (addresses in the UK or the Gulf usually give the city, not the region).
    An empty address is never a match: the location must be verified.
    """
    text = str(address or "")
    if not text.strip() or not region:
        return False
    folded = text.casefold()
    code = _STATE_CODES.get(country or "", {}).get(region)
    if code:
        # Abbreviations are case-sensitive tokens followed by a postcode or the
        # end of a part: "TX 75201", "ON M5V 2T6", "NSW 2000".
        if re.search(r"(?<![A-Za-z0-9])" + re.escape(code) + r"(?=\s+[A-Z0-9]|\s*,|\s*$)", text):
            return True
        # With a postal code system, a bare state name can be a street or city
        # in another state ("Washington St, Boston, MA"), so require the code
        # unless the address has no abbreviation at all.
        other_codes = {c for c in _STATE_CODES[country].values() if c != code}
        if any(re.search(r"(?<![A-Za-z0-9])" + re.escape(c) + r"\s+[A-Z0-9]", text) for c in other_codes):
            return False
    # A region or city name alone proves nothing abroad ("Orange Line, Lahore"
    # is not Orange, Texas): the address must also end in this country or region.
    places = list(places)
    if not _address_ends_here(text, country, region, places):
        return False
    if _contains_phrase(folded, region) or _contains_phrase(folded, _plain_region_name(region)):
        return True
    for place in places:
        name = str(place or "").split(",", 1)[0]
        if len(name.strip()) >= 3 and _contains_phrase(folded, name):
            return True
    return False


def region_places(country: Optional[str], region: str) -> List[str]:
    """City names listed for a region in the location data."""
    if not country:
        return []
    try:
        from locations import load_country_data

        items = load_country_data(country).get(region) or []
    except Exception:  # location data is best effort here
        return []
    return [i for i in items if isinstance(i, str)]


# --------------------------------------------------------------------------- #
# The search
# --------------------------------------------------------------------------- #

OnResult = Callable[[int, int, Dict[str, Any]], Awaitable[None]]


class ActiveAdvertiserSearch:
    """Runs Active Advertisers units for one job.

    Exposes the same ``scrape_location`` / ``close`` surface as the Maps
    scraper, so the job runner drives either one. ``maps`` is the existing
    ``GoogleBusinessScraper``; its browser is shared.
    """

    MAX_ADVERTISERS = 150

    def __init__(self, maps):
        self.maps = maps
        self._ads_page = None
        self._advertisers: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}

    async def close(self) -> None:
        try:
            if self._ads_page is not None:
                await self._ads_page.close()
        except Exception:
            pass
        self._ads_page = None
        await self.maps.close()

    async def _page(self):
        if self._ads_page is None:
            if not self.maps.page:
                await self.maps.init_browser()
            self._ads_page = await self.maps.context.new_page()
        return self._ads_page

    async def fetch_advertisers(self, country_code: str, query: str, wanted: int, should_stop=None) -> List[Dict[str, Any]]:
        """Advertisers with an active ad for ``query`` in the country (cached per job)."""
        key = (country_code, query.casefold())
        if key in self._advertisers:
            return self._advertisers[key]
        page = await self._page()
        ads: List[Dict[str, Any]] = []
        bodies: List[str] = []

        async def on_response(response):
            if "/api/graphql" in response.url:
                try:
                    bodies.append(await response.text())
                except Exception:
                    pass

        page.on("response", on_response)
        try:
            # Meta answers this page with HTTP 403 for automated browsers yet
            # still renders the results, so the status is not checked.
            await page.goto(search_url(country_code, query), wait_until="domcontentloaded", timeout=45000)
            await asyncio.sleep(6)
            ads.extend(extract_ads(await page.content()))
            idle = 0
            for _ in range(25):
                if len(advertisers_from_ads(ads)) >= wanted or idle >= 3:
                    break
                if should_stop is not None and await should_stop():
                    break
                before = len(bodies)
                await page.keyboard.press("End")
                await page.mouse.wheel(0, 6000)
                await asyncio.sleep(2.5)
                fresh = [a for body in bodies[before:] for a in extract_ads(body)]
                idle = 0 if fresh else idle + 1
                ads.extend(fresh)
        finally:
            try:
                page.remove_listener("response", on_response)
            except Exception:
                pass
        found = advertisers_from_ads(ads)[: self.MAX_ADVERTISERS]
        logger.info("Ad Library: %d advertisers for %r in %s", len(found), query, country_code)
        self._advertisers[key] = found
        return found

    async def scrape_location(
        self,
        category: str,
        city: str,
        state: str,
        max_results: int = 10,
        *,
        on_result: Optional[OnResult] = None,
        should_stop=None,
        exclude_keys=None,
        required_fields: Tuple[str, ...] = (),
        missing_fields: Optional[Tuple[str, ...]] = None,
    ) -> List[Dict[str, Any]]:
        """One unit: advertisers of ``category`` verified to be in ``state``.

        ``city`` is the unit label (:data:`AREA_LABEL`) and is stored as-is so
        the per-unit lead counts line up with the job's location list.
        """
        from job_service import dedupe_key_for, matches_required_fields
        from locations import find_country_for_region

        exclude_keys = exclude_keys if exclude_keys is not None else set()
        country = find_country_for_region(state)
        code = COUNTRY_CODES.get(country or "")
        if not code:
            logger.warning("Active Advertisers: no supported country for region %r", state)
            return []
        places = region_places(country, state)
        country_name = COUNTRY_NAMES.get(country, country)
        results: List[Dict[str, Any]] = []
        tried: set = set()
        # The state-specific query first: ads that mention the state are far
        # more likely to belong to a local business than the national list.
        wanted = min(self.MAX_ADVERTISERS, max(40, max_results * 8))
        try:
            for query in (f"{category} {state}", category):
                if len(results) >= max_results:
                    break
                if should_stop is not None and await should_stop():
                    break
                try:
                    advertisers = await self.fetch_advertisers(code, query, wanted, should_stop)
                except Exception as exc:
                    logger.warning("Ad Library search failed for %r in %s: %r", query, code, exc)
                    continue
                pending = [a for a in advertisers if a["page_id"] not in tried]
                for index, advertiser in enumerate(pending):
                    if len(results) >= max_results:
                        break
                    if should_stop is not None and await should_stop():
                        break
                    tried.add(advertiser["page_id"])
                    try:
                        listing = await self.maps.lookup_business(
                            advertiser["page_name"], f"{state}, {country_name}",
                            accept=lambda found, a=advertiser: same_business(a, found)
                            and address_in_region(found.get("address"), state, country, places),
                            want_email=True,
                        )
                    except Exception as exc:
                        logger.debug("Maps lookup failed for %r: %r", advertiser["page_name"], exc)
                        continue
                    if not listing:
                        continue
                    business = {
                        "business_name": listing.get("business_name") or advertiser["page_name"],
                        "phone": listing.get("phone") or "",
                        "website": listing.get("website") or advertiser["website"],
                        "email": listing.get("email") or "",
                        "address": listing.get("address") or "",
                        "category": category,
                        "city": city,
                        "state": state,
                        "google_maps_url": listing.get("google_maps_url") or "",
                        "ad_url": advertiser["ad_url"],
                    }
                    if dedupe_key_for(business) in exclude_keys:
                        continue
                    if not matches_required_fields(business, required_fields, missing_fields or ()):
                        continue
                    results.append(business)
                    if on_result is not None:
                        await on_result(index, len(pending), business)
        except Exception as exc:
            logger.exception("Active Advertisers search failed for %s: %r", state, exc)
        logger.info("Active Advertisers: %d businesses verified in %s", len(results), state)
        return results
