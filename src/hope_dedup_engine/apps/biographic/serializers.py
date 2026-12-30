from typing import Any, Final

from rest_framework import serializers
from rest_framework.validators import UniqueValidator

from hope_dedup_engine.apps.api.models.deduplication import REFERENCE_PK_LENGTH
from hope_dedup_engine.apps.biographic import phones
from hope_dedup_engine.apps.biographic.config import BiographicConfig
from hope_dedup_engine.apps.biographic.models import (
    BUSINESS_AREA_LENGTH,
    NOTIFICATION_URL_LENGTH,
    PROGRAM_CODE_LENGTH,
    BiographicFinding,
    BiographicSet,
)
from hope_dedup_engine.apps.biographic.schemas import PAYLOAD_FIELDS

BIRTH_DATE_FIELD: Final[str] = "birth_date"
FULL_NAME_FIELD: Final[str] = "full_name"

MAX_RECORDS_PER_BATCH: Final[int] = 10_000

# Fields the index holds as one exact term. Elasticsearch refuses a term over
# 32,766 bytes, and would refuse the document every time it is sent again; the
# cap keeps it well under that for any UTF-8 text, and far above a real value.
KEYWORD_FIELDS: Final[frozenset[str]] = frozenset({"phone_no", "phone_no_alternative", "sex", "relationship"})
KEYWORD_MAX_LENGTH: Final[int] = 1024
# HOPE's own column limits. Every word of a name becomes fuzzy clauses in the
# query, so a much longer name makes Elasticsearch refuse it ("too many
# clauses") and fails the whole set on every retry.
NAME_MAX_LENGTH: Final[int] = 85
FULL_NAME_MAX_LENGTH: Final[int] = 255
NAME_FIELDS: Final[frozenset[str]] = frozenset({"given_name", "middle_name", "family_name"})
# Looked up by key, so a field added to `PAYLOAD_FIELDS` without a limit fails instead of being accepted uncapped.
MAX_LENGTHS: Final[dict[str, int]] = {
    **dict.fromkeys(NAME_FIELDS, NAME_MAX_LENGTH),
    **dict.fromkeys(KEYWORD_FIELDS, KEYWORD_MAX_LENGTH),
}
BLANK_FULL_NAME: Final[str] = "This field may not be blank."
# `BiographicChangeVersion.version` is a BigIntegerField.
MAX_VERSION: Final[int] = 2**63 - 1

DUPLICATE_IN_BATCH: Final[str] = "Duplicate reference_pk in this batch."


class IsoDateField(serializers.DateField):
    """Validate an ISO 8601 date but keep it a string: the payload is stored as JSON."""

    def to_internal_value(self, value: Any) -> str:  # type: ignore[override]
        return super().to_internal_value(value).isoformat()


class PhoneField(serializers.CharField):
    """A phone, stored as HOPE stores it (`phones.normalize`), so the same number matches on both sides."""

    def to_internal_value(self, data: Any) -> str:
        return phones.normalize(super().to_internal_value(data))


class BiographicPayloadSerializer(serializers.Serializer):
    """One person's scoreable fields, generated from `schemas.PAYLOAD_FIELDS`.

    Keys outside that list are dropped rather than rejected: a client may hold more
    about a person than we score. Values are stored as sent - no trimming - so a
    payload reads back exactly as it was posted. Phones are the exception: they
    are written the way HOPE writes them (`phones.normalize`).

    `full_name` is the one required field. The upstream services always send it, and
    the name query falls back to it whenever given or family name is missing, so a
    record without it could not be searched by name at all.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        for name in PAYLOAD_FIELDS:
            if name == BIRTH_DATE_FIELD:
                self.fields[name] = IsoDateField(required=False, allow_null=True)
            elif name == FULL_NAME_FIELD:
                self.fields[name] = serializers.CharField(
                    trim_whitespace=False, max_length=FULL_NAME_MAX_LENGTH, validators=[_not_blank]
                )
            else:
                field_class = PhoneField if name in phones.PHONE_FIELDS else serializers.CharField
                self.fields[name] = field_class(
                    required=False,
                    allow_null=True,
                    allow_blank=True,
                    trim_whitespace=False,
                    max_length=MAX_LENGTHS[name],
                )


def _not_blank(value: str) -> None:
    # Values are stored untrimmed, so DRF's own blank check lets spaces through.
    if not value.strip():
        raise serializers.ValidationError(BLANK_FULL_NAME)


class BiographicRecordSerializer(serializers.Serializer):
    reference_pk = serializers.CharField(max_length=REFERENCE_PK_LENGTH, trim_whitespace=False)
    payload = BiographicPayloadSerializer()


class RecordsBatchSerializer(serializers.Serializer):
    """A batch of people to add to a pending set.

    Re-sending a `reference_pk` already in the set replaces it, so a client that
    retries a batch after a timeout cannot create duplicates.
    """

    records = BiographicRecordSerializer(many=True, allow_empty=False, max_length=MAX_RECORDS_PER_BATCH)

    def validate_records(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # Keyed by position, the shape DRF itself uses for errors in a list.
        seen: set[str] = set()
        errors: dict[int, dict[str, list[str]]] = {}
        for position, record in enumerate(records):
            if record["reference_pk"] in seen:
                errors[position] = {"reference_pk": [DUPLICATE_IN_BATCH]}
            seen.add(record["reference_pk"])
        if errors:
            raise serializers.ValidationError(errors)
        return records


class PersonChangeSerializer(serializers.Serializer):
    """One change HOPE made to an approved person, as it arrives from RabbitMQ.

    An `upsert` carries the person's whole payload, not the fields that changed,
    so applying it twice, or after a newer one was lost, is harmless.
    """

    UPSERT: Final[str] = "upsert"
    DELETE: Final[str] = "delete"

    op = serializers.ChoiceField(choices=(UPSERT, DELETE))
    reference_pk = serializers.CharField(max_length=REFERENCE_PK_LENGTH, trim_whitespace=False)
    # `default` keeps the key in `validated_data` when HOPE leaves it out.
    version = serializers.IntegerField(
        required=False, allow_null=True, min_value=0, max_value=MAX_VERSION, default=None
    )
    payload = BiographicPayloadSerializer(required=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["op"] == self.UPSERT and "payload" not in attrs:
            raise serializers.ValidationError({"payload": ["Required for an upsert."]})
        if attrs["op"] == self.DELETE:
            attrs.pop("payload", None)
        return attrs


class ChangesMessageSerializer(serializers.Serializer):
    """The envelope of a message: which program, and its changes.

    Items are not validated here. Each one is validated on its own with
    `PersonChangeSerializer`, so one bad item does not cost the others.
    """

    business_area = serializers.CharField(max_length=BUSINESS_AREA_LENGTH)
    program_code = serializers.CharField(max_length=PROGRAM_CODE_LENGTH)
    items = serializers.ListField(allow_empty=False)


class RecordsBatchResultSerializer(serializers.Serializer):
    received = serializers.IntegerField(help_text="Records in this batch, new or replaced.")
    records_count = serializers.IntegerField(help_text="Records in the set after this batch.")


class BiographicSetCreateSerializer(serializers.ModelSerializer):
    """What a client may set when creating a set. All of it is optional."""

    dataset_id = serializers.UUIDField(
        source="id",
        required=False,
        validators=[UniqueValidator(queryset=BiographicSet.objects.all())],
        help_text="Id for the new set. Generated when omitted.",
    )

    # CharField, like the image API: URLField rejects internal service hosts such as http://hope:8000/.
    notification_url = serializers.CharField(
        max_length=NOTIFICATION_URL_LENGTH,
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="Pinged with a GET on every state change a run makes.",
    )

    class Meta:
        model = BiographicSet
        fields = ("dataset_id", "notification_url", "notify")
        extra_kwargs = {"notify": {"required": False}}


class BiographicSetSerializer(serializers.ModelSerializer):
    dataset_id = serializers.UUIDField(source="pk", read_only=True)
    status = serializers.CharField(source="state", read_only=True)
    records_count = serializers.IntegerField(read_only=True)
    batch_duplicates = serializers.IntegerField(
        read_only=True, help_text="Records with at least one duplicate inside this set."
    )
    population_duplicates = serializers.IntegerField(
        read_only=True, help_text="Records with at least one duplicate in the program's approved population."
    )

    class Meta:
        model = BiographicSet
        fields = (
            "dataset_id",
            "status",
            "error",
            "records_count",
            "batch_duplicates",
            "population_duplicates",
            "notification_url",
            "notify",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields


class BiographicFindingSerializer(serializers.ModelSerializer):
    reference_pk = serializers.CharField(source="record.reference_pk", read_only=True)

    class Meta:
        model = BiographicFinding
        fields = (
            "reference_pk",
            "matched_reference_pk",
            "scope",
            "score",
            "proximity_to_score",
            "matched_full_name",
            "matched_birth_date",
        )
        read_only_fields = fields


class ProcessOverridesSerializer(serializers.Serializer):
    """Optional per-run overrides of the group's settings.

    Unlike a payload, an unknown key here is an error: a misspelt threshold that is
    silently ignored would run the whole dataset with the wrong one.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        for f in BiographicConfig.setting_fields():
            meta = f.metadata
            field_class = serializers.FloatField if meta["kind"] is float else serializers.IntegerField
            self.fields[f.name] = field_class(
                required=False, min_value=meta["min_value"], max_value=meta["max_value"], help_text=meta["help_text"]
            )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        unknown = sorted(set(self.initial_data) - set(self.fields))
        if unknown:
            raise serializers.ValidationError(dict.fromkeys(unknown, ["Unknown setting."]))
        return attrs
