"""Applying the changes HOPE makes to approved people.

HOPE no longer writes to the biographic index. When it updates the biographic
fields of an approved individual, or deletes one, it publishes the change to
RabbitMQ and the listener (`biographic.stream`) hands it to `apply`.

Postgres is changed first, then Elasticsearch, so a rebuild of the index from
Postgres never brings back what HOPE changed. Both writes are idempotent: a
message applied twice, because the listener stopped before acknowledging it,
leaves the same result.

A rebuild running at the same time cannot write a person's old payload over the
new one: it reads each chunk of records under a row lock held until the chunk is
in the index (`process.rebuild`), and `apply` takes the same rows' locks to
change them. Whichever comes second sees the other's result.
"""

import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from itertools import batched
from typing import Any, Final

from django.db import transaction

from hope_dedup_engine.apps.biographic.models import (
    BULK_CREATE_BATCH_SIZE,
    FULL_NAME_FIELD,
    FULL_NAME_LENGTH,
    BiographicChangeVersion,
    BiographicGroup,
    BiographicRecord,
    BiographicSet,
)
from hope_dedup_engine.apps.biographic.protocols import BiographicSearch
from hope_dedup_engine.apps.biographic.schemas import PAYLOAD_FIELDS, PAYLOAD_VERSION, BiographicPayload
from hope_dedup_engine.apps.biographic.search.backend import IndexMappingError
from hope_dedup_engine.apps.biographic.serializers import ChangesMessageSerializer, PersonChangeSerializer
from hope_dedup_engine.apps.biographic.services.status import STATUS_APPROVED

logger = logging.getLogger(__name__)

UPSERT: Final[str] = PersonChangeSerializer.UPSERT
DELETE: Final[str] = PersonChangeSerializer.DELETE

# People changed per transaction and per Elasticsearch request. A message may be
# larger; it is applied a chunk at a time.
CHUNK_SIZE: Final[int] = 1_000


class InvalidMessageError(ValueError):
    """The message cannot be applied at all: not JSON, or no program to apply it to."""


@dataclass(frozen=True)
class PersonChange:
    op: str
    reference_pk: str
    version: int | None
    payload: dict[str, Any] | None = None

    def to_payload(self) -> BiographicPayload:
        payload = self.payload or {}
        return BiographicPayload(reference_pk=self.reference_pk, **{f: payload.get(f) for f in PAYLOAD_FIELDS})


@dataclass(frozen=True)
class ChangesMessage:
    business_area: str
    program_code: str
    changes: list[PersonChange]
    # Items that failed validation, by position in the message, with their errors.
    rejected: dict[int, Any] = field(default_factory=dict)


@dataclass
class ApplyResult:
    """What one message did, for the listener's log."""

    received: int
    group_found: bool = True
    # Older than a change already applied to the same person.
    stale: int = 0
    records_updated: int = 0
    records_removed: int = 0
    documents_updated: int = 0
    documents_deleted: int = 0
    # The program has no usable index: Postgres has the changes, a rebuild puts them there.
    index_skipped: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse(data: Any) -> ChangesMessage:
    """Validate a message's payload. Raises `InvalidMessageError` if none of it can be applied.

    An invalid item is set aside in `rejected` and the rest are kept.
    """
    envelope = ChangesMessageSerializer(data=data)
    if not envelope.is_valid():
        raise InvalidMessageError(f"Invalid message: {envelope.errors}")

    changes: list[PersonChange] = []
    rejected: dict[int, Any] = {}
    for position, item in enumerate(envelope.validated_data["items"]):
        serializer = PersonChangeSerializer(data=item)
        if not serializer.is_valid():
            rejected[position] = serializer.errors
            continue
        changes.append(PersonChange(**serializer.validated_data))
    return ChangesMessage(
        business_area=envelope.validated_data["business_area"],
        program_code=envelope.validated_data["program_code"],
        changes=changes,
        rejected=rejected,
    )


def apply(
    message: ChangesMessage, search: BiographicSearch, keep_alive: Callable[[], None] | None = None
) -> ApplyResult:
    """Apply a message's changes to Postgres and to the program's index.

    A program that dedup does not know, or that was deleted, has nobody to change.
    Raises whatever Postgres or Elasticsearch raise; the caller retries the whole
    message, which is safe because every step is idempotent. `keep_alive` is
    called after every chunk: the listener answers the broker's heartbeats there,
    or a large message would outlast them and never be acknowledged.
    """
    result = ApplyResult(received=len(message.changes))
    # Lowercased like the API does: group keys are part of an index name.
    group = BiographicGroup.objects.filter(
        business_area=message.business_area.lower(), program_code=message.program_code.lower(), deleted=False
    ).first()
    if group is None:
        result.group_found = False
        return result

    for chunk in batched(_latest_per_person(message.changes), CHUNK_SIZE):
        _apply_chunk(group, list(chunk), search, result)
        if keep_alive is not None:
            keep_alive()
    return result


def _latest_per_person(changes: list[PersonChange]) -> list[PersonChange]:
    """Keep one change per person: the highest version, or the last one sent when versions cannot tell."""
    latest: dict[str, PersonChange] = {}
    for change in changes:
        seen = latest.get(change.reference_pk)
        if seen is None or seen.version is None or change.version is None or change.version >= seen.version:
            latest[change.reference_pk] = change
    return list(latest.values())


def _apply_chunk(
    group: BiographicGroup, changes: list[PersonChange], search: BiographicSearch, result: ApplyResult
) -> None:
    with transaction.atomic():
        fresh = _drop_stale(group, changes)
        result.stale += len(changes) - len(fresh)
        upserts = {change.reference_pk: change for change in fresh if change.op == UPSERT}
        deletes = [change.reference_pk for change in fresh if change.op == DELETE]
        records = _change_records(group, upserts, set(deletes))
        _store_versions(group, fresh)

    result.records_updated += sum(1 for record in records if not record.removed)
    result.records_removed += sum(1 for record in records if record.removed)
    _change_index(group, upserts, deletes, records, search, result)


def _drop_stale(group: BiographicGroup, changes: list[PersonChange]) -> list[PersonChange]:
    """Leave out changes older than one already applied to the same person.

    A change with the same version is applied again: it may be the retry of one
    whose Elasticsearch write failed after Postgres committed. A change without a
    version cannot be ordered, so it is always applied.
    """
    versioned = [change.reference_pk for change in changes if change.version is not None]
    if not versioned:
        return changes
    applied = dict(
        BiographicChangeVersion.objects.select_for_update()
        .filter(group=group, reference_pk__in=versioned)
        .values_list("reference_pk", "version")
    )
    return [
        change
        for change in changes
        if change.version is None
        or change.reference_pk not in applied
        or change.version >= applied[change.reference_pk]
    ]


def _store_versions(group: BiographicGroup, changes: list[PersonChange]) -> None:
    versions = [
        BiographicChangeVersion(
            group=group, reference_pk=change.reference_pk, version=change.version, removed=change.op == DELETE
        )
        for change in changes
        if change.version is not None
    ]
    BiographicChangeVersion.objects.bulk_create(
        versions,
        batch_size=BULK_CREATE_BATCH_SIZE,
        update_conflicts=True,
        unique_fields=["group", "reference_pk"],
        update_fields=["version", "removed", "updated_at"],
    )


def _change_records(
    group: BiographicGroup, upserts: dict[str, PersonChange], deletes: set[str]
) -> list[BiographicRecord]:
    """Change the approved records of these people. Returns them, as changed.

    Only approved sets are the population. A person migrated from HOPE has no
    record, and is changed in the index only. A deleted person's record is kept,
    for its findings, and marked removed; an upsert for them later brings them back.
    """
    records = list(
        BiographicRecord.objects.select_for_update(no_key=True)
        .filter(
            dataset__group=group,
            dataset__state=BiographicSet.State.APPROVED,
            reference_pk__in=[*upserts, *deletes],
        )
        .order_by("pk")
    )
    for record in records:
        change = upserts.get(record.reference_pk)
        if change is None:
            record.removed = True
            continue
        record.payload = change.payload
        record.full_name = ((change.payload or {}).get(FULL_NAME_FIELD) or "")[:FULL_NAME_LENGTH]
        record.payload_version = PAYLOAD_VERSION
        record.removed = False
    BiographicRecord.objects.bulk_update(
        records, ["payload", "full_name", "payload_version", "removed"], batch_size=BULK_CREATE_BATCH_SIZE
    )
    return records


def _change_index(  # noqa: PLR0913, PLR0917 - one chunk's changes and where they go
    group: BiographicGroup,
    upserts: dict[str, PersonChange],
    deletes: list[str],
    records: list[BiographicRecord],
    search: BiographicSearch,
    result: ApplyResult,
) -> None:
    """Make the index say what Postgres now says about these people.

    A person with an approved record is indexed again from it, which also brings
    back one deleted earlier. Anyone else is updated where the index has them.
    """
    if not _index_usable(group, search):
        result.index_skipped = True
        return

    # A set approved a moment ago may still have pending documents: they go too.
    removed_from = {str(record.dataset_id) for record in records if record.removed}
    result.documents_deleted += search.delete_approved(group.pk, deletes, removed_from)

    from_records: dict[str, list[BiographicPayload]] = defaultdict(list)
    for record in records:
        if record.reference_pk in upserts:
            from_records[str(record.dataset_id)].append(upserts[record.reference_pk].to_payload())
    with_record = {record.reference_pk for record in records}
    others = [change.to_payload() for pk, change in upserts.items() if pk not in with_record]

    result.documents_updated += search.update_approved(group.pk, others)
    for dataset_id, payloads in from_records.items():
        result.documents_updated += search.index_records(
            group.pk, group.business_area, group.program_code, dataset_id, payloads, STATUS_APPROVED
        )
    if from_records:
        search.refresh(group.pk)


def _index_usable(group: BiographicGroup, search: BiographicSearch) -> bool:
    """Whether the program's index can take the changes.

    A missing index is not created here: bulk indexing would create it with
    Elasticsearch's default mapping. Postgres already has the changes, and a
    rebuild puts them in the index. One with an unusable mapping must be deleted
    and rebuilt anyway; retrying would only hold up every other program's changes.
    """
    try:
        if search.index_exists(group.pk):
            return True
    except IndexMappingError:
        logger.exception("The index of %s cannot take HOPE's changes; they are in Postgres only.", group)
        return False
    logger.warning("The index of %s is missing; HOPE's changes are in Postgres only.", group)
    return False
