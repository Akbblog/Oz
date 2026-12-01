"""Is a lead's phone number likely to be on WhatsApp?

WhatsApp has no public lookup, so this is an offline estimate from the number
itself: a valid *mobile* number in a country where WhatsApp is in use counts as
"likely". Landlines, toll-free and shared-cost numbers do not. Countries whose
numbering plan cannot tell mobile from landline (USA, Canada) stay unknown, and
so does China, where WhatsApp is blocked.
"""

from __future__ import annotations

from typing import Any, Optional

try:  # optional dependency, as in user_profile.py
    import phonenumbers
    from phonenumbers import PhoneNumberFormat, PhoneNumberType
except Exception:  # pragma: no cover - library missing
    phonenumbers = None  # type: ignore[assignment]

# Names used by the location data and common spellings typed by hand.
_REGIONS = {
    "usa": "US", "us": "US", "united states": "US", "united states of america": "US",
    "uk": "GB", "gb": "GB", "united kingdom": "GB", "great britain": "GB", "england": "GB",
    "uae": "AE", "ae": "AE", "united arab emirates": "AE", "emirates": "AE",
    "ksa": "SA", "sa": "SA", "saudi arabia": "SA", "saudi": "SA",
    "australia": "AU", "au": "AU", "canada": "CA", "ca": "CA", "india": "IN", "in": "IN",
    "qatar": "QA", "qa": "QA", "indonesia": "ID", "id": "ID", "malaysia": "MY", "my": "MY",
    "singapore": "SG", "sg": "SG", "china": "CN", "cn": "CN", "finland": "FI", "fi": "FI",
    "germany": "DE", "de": "DE", "france": "FR", "fr": "FR", "pakistan": "PK", "pk": "PK",
}
_NO_WHATSAPP = {"CN"}


def region_for(country: Any) -> Optional[str]:
    key = str(country or "").strip().lower()
    if not key:
        return None
    if key in _REGIONS:
        return _REGIONS[key]
    return key.upper() if len(key) == 2 and key.isalpha() else None


def whatsapp_number(phone: Any, country: Any = None) -> Optional[str]:
    """The number in international form (``+9715...``) when it is likely on
    WhatsApp, else ``None``. Never raises."""
    raw = str(phone or "").strip()
    if phonenumbers is None or not raw:
        return None
    try:
        if raw.startswith("00"):
            raw = "+" + raw[2:]
        parsed = phonenumbers.parse(raw, None if raw.startswith("+") else region_for(country))
        if not phonenumbers.is_valid_number(parsed):
            return None
        if phonenumbers.region_code_for_number(parsed) in _NO_WHATSAPP:
            return None
        if phonenumbers.number_type(parsed) != PhoneNumberType.MOBILE:
            return None
        return phonenumbers.format_number(parsed, PhoneNumberFormat.E164)
    except Exception:
        return None
