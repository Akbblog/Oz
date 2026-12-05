"""
Vercel Serverless Function Entry Point
Serves only static data endpoints (no Playwright/scraping)
"""
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from functools import lru_cache
import json
import os

app = FastAPI(title="Business Scraper API", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "backend")

_COUNTRY_DATA_FILES = {
    "USA": "states_cities_data.json",
    "UK": "uk_regions_cities.json",
    "UAE": "uae_cities_data.json",
    "KSA": "ksa_cities_data.json",
    "Australia": "australia_cities_data.json",
    "Canada": "canada_cities_data.json",
    "India": "india_cities_data.json",
    "Qatar": "qatar_cities_data.json",
    "Indonesia": "indonesia_cities_data.json",
    "Malaysia": "malaysia_cities_data.json",
    "Singapore": "singapore_cities_data.json",
    "China": "china_cities_data.json",
    "Finland": "finland_cities_data.json",
    "Germany": "germany_cities_data.json",
    "France": "france_cities_data.json",
    "Afghanistan": "afghanistan_cities_data.json",
    "Armenia": "armenia_cities_data.json",
    "Azerbaijan": "azerbaijan_cities_data.json",
    "Bahrain": "bahrain_cities_data.json",
    "Bangladesh": "bangladesh_cities_data.json",
    "Bhutan": "bhutan_cities_data.json",
    "Brunei": "brunei_cities_data.json",
    "Cambodia": "cambodia_cities_data.json",
    "Cyprus": "cyprus_cities_data.json",
    "Georgia": "georgia_cities_data.json",
    "Hong Kong": "hong_kong_cities_data.json",
    "Iran": "iran_cities_data.json",
    "Iraq": "iraq_cities_data.json",
    "Israel": "israel_cities_data.json",
    "Japan": "japan_cities_data.json",
    "Jordan": "jordan_cities_data.json",
    "Kazakhstan": "kazakhstan_cities_data.json",
    "Kuwait": "kuwait_cities_data.json",
    "Kyrgyzstan": "kyrgyzstan_cities_data.json",
    "Laos": "laos_cities_data.json",
    "Lebanon": "lebanon_cities_data.json",
    "Macau": "macau_cities_data.json",
    "Maldives": "maldives_cities_data.json",
    "Mongolia": "mongolia_cities_data.json",
    "Myanmar": "myanmar_cities_data.json",
    "Nepal": "nepal_cities_data.json",
    "Oman": "oman_cities_data.json",
    "Pakistan": "pakistan_cities_data.json",
    "Palestine": "palestine_cities_data.json",
    "Philippines": "philippines_cities_data.json",
    "South Korea": "south_korea_cities_data.json",
    "Sri Lanka": "sri_lanka_cities_data.json",
    "Syria": "syria_cities_data.json",
    "Taiwan": "taiwan_cities_data.json",
    "Tajikistan": "tajikistan_cities_data.json",
    "Thailand": "thailand_cities_data.json",
    "Timor-Leste": "timor_leste_cities_data.json",
    "Turkey": "turkey_cities_data.json",
    "Turkmenistan": "turkmenistan_cities_data.json",
    "Uzbekistan": "uzbekistan_cities_data.json",
    "Vietnam": "vietnam_cities_data.json",
    "Yemen": "yemen_cities_data.json",
    "Brazil": "brazil_cities_data.json",
}

_COUNTRY_REGION_FIELD = {
    "USA": "state",
    "UK": "region",
    "UAE": "emirate",
    "KSA": "region",
    "Australia": "state",
    "Canada": "province",
    "India": "state",
    "Qatar": "region",
    "Indonesia": "province",
    "Malaysia": "state",
    "Singapore": "region",
    "China": "province",
    "Finland": "region",
    "Germany": "state",
    "France": "region",
    "Afghanistan": "province",
    "Armenia": "province",
    "Azerbaijan": "region",
    "Bahrain": "governorate",
    "Bangladesh": "division",
    "Bhutan": "district",
    "Brunei": "district",
    "Cambodia": "province",
    "Cyprus": "district",
    "Georgia": "region",
    "Hong Kong": "region",
    "Iran": "province",
    "Iraq": "governorate",
    "Israel": "district",
    "Japan": "prefecture",
    "Jordan": "governorate",
    "Kazakhstan": "region",
    "Kuwait": "governorate",
    "Kyrgyzstan": "region",
    "Laos": "province",
    "Lebanon": "governorate",
    "Macau": "area",
    "Maldives": "atoll",
    "Mongolia": "province",
    "Myanmar": "region",
    "Nepal": "province",
    "Oman": "governorate",
    "Pakistan": "province",
    "Palestine": "governorate",
    "Philippines": "region",
    "South Korea": "province",
    "Sri Lanka": "province",
    "Syria": "governorate",
    "Taiwan": "region",
    "Tajikistan": "region",
    "Thailand": "province",
    "Timor-Leste": "municipality",
    "Turkey": "province",
    "Turkmenistan": "region",
    "Uzbekistan": "region",
    "Vietnam": "province",
    "Yemen": "governorate",
    "Brazil": "state",
}


@lru_cache(maxsize=None)
def _load_country_data(country: str) -> dict:
    filename = _COUNTRY_DATA_FILES.get(country)
    if not filename:
        raise KeyError(f"Unknown country: {country}")
    path = os.path.join(DATA_DIR, filename)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _find_country_for_region(region: str):
    for country in _COUNTRY_DATA_FILES.keys():
        if region in _load_country_data(country):
            return country
    return None


@app.get("/")
@app.get("/api")
async def root():
    return {
        "message": "Business Scraper API",
        "version": "2.0.0",
        "note": "Scraping disabled on Vercel",
    }


@app.get("/api/health")
async def health_check():
    from datetime import datetime

    return {"status": "healthy", "timestamp": datetime.now().isoformat()}


@app.get("/api/countries")
async def get_countries():
    return {"countries": list(_COUNTRY_DATA_FILES.keys())}


@app.get("/api/states")
async def get_states():
    return {country: list(_load_country_data(country).keys()) for country in _COUNTRY_DATA_FILES.keys()}


@app.get("/api/states/{state}/cities")
async def get_cities(state: str):
    from fastapi import HTTPException

    country = _find_country_for_region(state)
    if not country:
        raise HTTPException(status_code=404, detail="State or region not found")

    data = _load_country_data(country)
    payload = {"country": country, "cities": data[state]}
    payload[_COUNTRY_REGION_FIELD.get(country, "region")] = state
    return payload


# Vercel serverless handler
handler = app
