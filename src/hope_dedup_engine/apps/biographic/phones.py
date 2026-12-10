"""Phone numbers written the way HOPE writes them.

Phones are compared character for character (keyword fields, `similarity:
boolean`), so the same number must be the same string on both sides of a
match. HOPE stores phones in a `PhoneNumberField` and puts `str()` of it in the
index: a number that parses as valid is written in E164, anything else is kept
exactly as typed. Country Workspace sends what was typed. Applying HOPE's rule
here makes "+93 70 123 4567" from Country Workspace equal "+93701234567" from
HOPE, which it would otherwise miss by 2 points per phone.

The region is HOPE's `PHONENUMBER_DEFAULT_REGION`. It decides only how a number
without an international prefix is read; keeping HOPE's value keeps both sides
equal even where it is wrong, such as an Afghan national number left raw.
"""

from typing import Final

import phonenumbers

PHONE_FIELDS: Final[frozenset[str]] = frozenset({"phone_no", "phone_no_alternative"})
HOPE_DEFAULT_REGION: Final[str] = "US"


def normalize(value: str) -> str:
    """Return the phone as HOPE stores it: E164 when valid, otherwise unchanged."""
    try:
        number = phonenumbers.parse(value, HOPE_DEFAULT_REGION)
    except phonenumbers.NumberParseException:
        return value
    if not phonenumbers.is_valid_number(number):
        return value
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)
