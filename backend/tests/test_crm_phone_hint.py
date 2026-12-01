"""The WhatsApp estimate: mobiles yes, landlines and unknowable numbers no."""

import pytest

from crm.phone_hint import region_for, whatsapp_number
from tests.crm_fixtures import crm  # noqa: F401


@pytest.mark.parametrize("phone,country,expected", [
    ("050 858 4182", "UAE", "+971508584182"),        # UAE mobile, local format
    ("+971 50 858 4182", None, "+971508584182"),
    ("00971508584182", None, "+971508584182"),
    ("600 523321", "UAE", None),                     # UAE shared-cost number
    ("02 555 1234", "UAE", None),                    # Abu Dhabi landline
    ("07400 123456", "UK", "+447400123456"),
    ("020 7946 0958", "UK", None),                   # London landline
    ("+1 201-577-2750", "USA", None),                # USA: mobile and landline look alike
    ("0412 345 678", "Australia", "+61412345678"),
    ("+86 138 0013 8000", "China", None),            # WhatsApp is blocked in China
    ("050 858 4182", None, None),                    # no country, no prefix: cannot tell
    ("not a number", "UAE", None),
    ("", "UAE", None),
    (None, None, None),
])
def test_whatsapp_number(phone, country, expected):
    assert whatsapp_number(phone, country) == expected


def test_region_names():
    assert region_for("KSA") == "SA" and region_for(" united kingdom ") == "GB"
    assert region_for("ae") == "AE" and region_for("Atlantis") is None and region_for(None) is None


def test_records_carry_the_estimate(crm):
    a = crm.user("wa-hint")
    mobile = a.new_record("Mobile Co", phone="050 858 4182", country="UAE")
    landline = a.new_record("Landline Co", phone="600 523321", country="UAE")
    assert a.record(mobile["id"])["company"]["whatsapp"] == "+971508584182"
    assert a.record(landline["id"])["company"]["whatsapp"] is None
    listed = {r["id"]: r["company"]["whatsapp"] for r in a.ok(a.get("/records"))["items"]}
    assert listed[mobile["id"]] == "+971508584182" and listed[landline["id"]] is None
