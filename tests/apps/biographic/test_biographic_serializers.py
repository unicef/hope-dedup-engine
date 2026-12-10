import pytest

from hope_dedup_engine.apps.biographic.config import MAX_DUPLICATE_SCORE, MAX_MAX_HITS
from hope_dedup_engine.apps.biographic.phones import PHONE_FIELDS
from hope_dedup_engine.apps.biographic.schemas import PAYLOAD_FIELDS
from hope_dedup_engine.apps.biographic.serializers import (
    FULL_NAME_MAX_LENGTH,
    KEYWORD_FIELDS,
    KEYWORD_MAX_LENGTH,
    MAX_VERSION,
    NAME_FIELDS,
    NAME_MAX_LENGTH,
    BiographicPayloadSerializer,
    PersonChangeSerializer,
    ProcessOverridesSerializer,
)

FULL_PAYLOAD = {
    "given_name": "Maria",
    "middle_name": "",
    "family_name": "Gonzalez",
    "full_name": "Maria Gonzalez",
    "birth_date": "1990-05-15",
    # Already as HOPE stores it: see `test_phones_are_stored_as_hope_stores_them`.
    "phone_no": "+93700000001",
    "phone_no_alternative": None,
    "sex": "FEMALE",
    "relationship": "HEAD",
}


def validated(data):
    serializer = BiographicPayloadSerializer(data=data)
    assert serializer.is_valid(), serializer.errors
    return serializer.validated_data


def errors(data):
    serializer = BiographicPayloadSerializer(data=data)
    assert not serializer.is_valid()
    return serializer.errors


def test_fields_are_generated_from_the_contract():
    assert tuple(BiographicPayloadSerializer().fields) == PAYLOAD_FIELDS


def test_a_full_payload_round_trips_unchanged():
    assert validated(FULL_PAYLOAD) == FULL_PAYLOAD


def test_only_full_name_is_required_and_absent_keys_stay_absent():
    assert validated({"full_name": "Maria"}) == {"full_name": "Maria"}


@pytest.mark.parametrize(
    "data", [{}, {"full_name": None}, {"full_name": ""}, {"full_name": "  \t"}, {"given_name": "Maria"}]
)
def test_full_name_is_required(data):
    assert set(errors(data)) == {"full_name"}


def test_unknown_keys_are_dropped_not_rejected():
    data = {"full_name": "Maria", "identities": [{"number": "1", "partner": "UNHCR"}], "admin1": "AF01"}
    assert validated(data) == {"full_name": "Maria"}


def test_whitespace_is_kept_as_sent():
    data = {"full_name": " Maria  Gonzalez ", "given_name": "  Maria "}
    assert validated(data) == data


@pytest.mark.parametrize("value", ["15/05/1990", "1990-13-01", "1990-05-15T10:00:00", "yesterday", 19900515])
def test_birth_date_must_be_an_iso_date(value):
    assert "birth_date" in errors({"birth_date": value})


def test_birth_date_is_stored_as_a_canonical_iso_string():
    assert validated({"full_name": "Maria", "birth_date": "1990-5-15"})["birth_date"] == "1990-05-15"


@pytest.mark.parametrize("name", sorted(KEYWORD_FIELDS))
def test_exact_match_fields_are_capped_below_what_the_index_accepts(name):
    assert name in errors({"full_name": "Maria", name: "x" * (KEYWORD_MAX_LENGTH + 1)})
    assert validated({"full_name": "Maria", name: "x" * KEYWORD_MAX_LENGTH})[name]


@pytest.mark.parametrize(
    ("name", "limit"),
    [*((name, NAME_MAX_LENGTH) for name in sorted(NAME_FIELDS)), ("full_name", FULL_NAME_MAX_LENGTH)],
)
def test_names_are_capped_at_hopes_limits(name, limit):
    """Longer names make the query too big for Elasticsearch, which fails the whole set."""
    assert name in errors({"full_name": "Maria", name: "x" * (limit + 1)})
    assert validated({"full_name": "Maria", name: "x" * limit})[name]


# What a client sends, and what HOPE's `PhoneNumberField` would have stored for it.
PHONES_AS_HOPE_STORES_THEM = [
    ("+93 70 123 4567", "+93701234567"),
    ("+93701234567", "+93701234567"),
    ("+48 500 100 200", "+48500100200"),
    # Read with HOPE's default region, US.
    ("202-456-1111", "+12024561111"),
    # Not valid in the US: kept as typed, as HOPE keeps it.
    ("0701234567", "0701234567"),
    ("0093701234567", "0093701234567"),
    ("not a phone", "not a phone"),
    ("", ""),
]


@pytest.fixture(params=sorted(PHONE_FIELDS))
def phone_field(request) -> str:
    return request.param


@pytest.fixture(params=PHONES_AS_HOPE_STORES_THEM, ids=[sent or "empty" for sent, _ in PHONES_AS_HOPE_STORES_THEM])
def phone(request) -> tuple[str, str]:
    return request.param


def test_phones_are_stored_as_hope_stores_them(phone_field, phone):
    sent, stored = phone

    assert validated({"full_name": "Maria", phone_field: sent})[phone_field] == stored


def test_phones_in_hopes_changes_are_stored_as_hope_stores_them(phone_field, phone):
    sent, stored = phone
    serializer = PersonChangeSerializer(
        data={"op": "upsert", "reference_pk": "p1", "payload": {"full_name": "Maria", phone_field: sent}}
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["payload"][phone_field] == stored


@pytest.mark.parametrize("payload", [{}, {"phone_no": None}], ids=["left-out", "null"])
def test_a_missing_phone_stays_missing(payload):
    assert validated({"full_name": "Maria", **payload}) == {"full_name": "Maria", **payload}


def test_a_version_must_fit_the_database():
    change = {"op": "delete", "reference_pk": "p1"}
    assert PersonChangeSerializer(data={**change, "version": MAX_VERSION}).is_valid()
    assert not PersonChangeSerializer(data={**change, "version": MAX_VERSION + 1}).is_valid()


def test_text_fields_reject_structures():
    assert "full_name" in errors({"full_name": {"first": "Maria"}})


def test_process_overrides_accept_known_settings():
    serializer = ProcessOverridesSerializer(data={"duplicate_score": 11, "max_hits": 20})
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data == {"duplicate_score": 11.0, "max_hits": 20}


def test_process_overrides_accept_the_maximum():
    serializer = ProcessOverridesSerializer(data={"duplicate_score": MAX_DUPLICATE_SCORE, "max_hits": MAX_MAX_HITS})
    assert serializer.is_valid(), serializer.errors


def test_process_overrides_may_be_empty():
    serializer = ProcessOverridesSerializer(data={})
    assert serializer.is_valid()
    assert serializer.validated_data == {}


def test_a_misspelt_setting_is_an_error_not_ignored():
    serializer = ProcessOverridesSerializer(data={"duplicate_scor": 11})
    assert not serializer.is_valid()
    assert serializer.errors == {"duplicate_scor": ["Unknown setting."]}


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("duplicate_score", -1),
        ("duplicate_score", MAX_DUPLICATE_SCORE + 0.1),
        ("duplicate_score", float("inf")),
        ("max_hits", 0),
        ("max_hits", MAX_MAX_HITS + 1),
        ("max_hits", 1.5),
    ],
)
def test_process_overrides_are_range_and_type_checked(name, value):
    serializer = ProcessOverridesSerializer(data={name: value})
    assert not serializer.is_valid()
    assert name in serializer.errors
