"""Applying the changes HOPE makes to its people.

HOPE does not write to the biographic indexes. When it updates the biographic
fields of an individual it has merged, or deletes one, it publishes the change to
RabbitMQ and the listener (`biographic.stream`) hands it to `apply`.

A person is in one of two places, or both:

* the program's group: a record in Postgres and its document in the group's
  index, for people deduplicated here. Their set may not be approved yet:
  Country Workspace approves it in a separate task, after HOPE has the people;
* the program's HOPE population index, for people HOPE exported, who have no
  record here. That index is found by program, so their changes are applied
  whether or not the program has a group yet.

Postgres is changed first, then Elasticsearch, so a rebuild of the index from
Postgres never brings back what HOPE changed. Both writes are idempotent: a
message applied twice, because the listener stopped before acknowledging it,
leaves the same result.

A run or a rebuild indexing at the same time cannot write a person's old payload
over the new one: it reads each chunk of records under a row lock held until the
chunk is in the index (`process.index`, `process.rebuild`), and `apply` takes the
same rows' locks to change them. Whichever comes second sees the other's result.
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
from hope_dedup_engine.apps.biographic.schemas import PAYLOAD_FIELDS, PAYLOAD_VERSION, BiographicPayload, ProgramKey
from hope_dedup_engine.apps.biographic.search.backend import HopeIndexError, IndexMappingError
from hope_dedup_engine.apps.biographic.serializers import ChangesMessageSerializer, PersonChangeSerializer
from hope_dedup_engine.apps.biographic.services import status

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
    # The program has a usable HOPE population index, and its people were changed there.
    hope_population_found: bool = False
    # Older than a change already applied to the same person.
    stale: int = 0
    records_updated: int = 0
    records_removed: int = 0
    documents_updated: int = 0
    documents_deleted: int = 0
    # The program has no usable index: Postgres has the changes, a rebuild puts them there.
    index_skipped: bool = False
    hope_documents_updated: int = 0
    hope_documents_deleted: int = 0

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
    """Apply a message's changes to Postgres, the program's index and its HOPE population.

    A program with neither a live group nor a HOPE population has nobody to
    change. Raises whatever Postgres or Elasticsearch raise; the caller retries
    the whole message, which is safe because every step is idempotent.
    `keep_alive` is called after every chunk: the listener answers the broker's
    heartbeats there, or a large message would outlast them and never be
    acknowledged.
    """
    result = ApplyResult(received=len(message.changes))
    # Lowercased like the API does: group keys are part of an index name.
    program = ProgramKey(message.business_area.lower(), message.program_code.lower())
    group = BiographicGroup.objects.filter(
        business_area=program.business_area, program_code=program.program_code, deleted=False
    ).first()
    result.group_found = group is not None
    result.hope_population_found = _hope_population_usable(program, search)
    if group is None and not result.hope_population_found:
        return result

    for chunk in batched(_latest_per_person(message.changes), CHUNK_SIZE):
        _apply_chunk(program, group, list(chunk), search, result)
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
    program: ProgramKey,
    group: BiographicGroup | None,
    changes: list[PersonChange],
    search: BiographicSearch,
    result: ApplyResult,
) -> None:
    with transaction.atomic():
        fresh = _drop_stale(program, changes)
        result.stale += len(changes) - len(fresh)
        upserts = {change.reference_pk: change for change in fresh if change.op == UPSERT}
        deletes = [change.reference_pk for change in fresh if change.op == DELETE]
        records = _change_records(group, upserts, set(deletes)) if group is not None else []
        _store_versions(program, fresh)

    result.records_updated += sum(1 for record in records if not record.removed)
    result.records_removed += sum(1 for record in records if record.removed)
    if group is not None:
        _change_index(group, upserts, deletes, records, search, result)
    if result.hope_population_found:
        _change_hope_population(program, upserts, deletes, search, result)


def _drop_stale(program: ProgramKey, changes: list[PersonChange]) -> list[PersonChange]:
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
        .filter(business_area=program.business_area, program_code=program.program_code, reference_pk__in=versioned)
        .values_list("reference_pk", "version")
    )
    return [
        change
        for change in changes
        if change.version is None
        or change.reference_pk not in applied
        or change.version >= applied[change.reference_pk]
    ]


def _store_versions(program: ProgramKey, changes: list[PersonChange]) -> None:
    versions = [
        BiographicChangeVersion(
            business_area=program.business_area,
            program_code=program.program_code,
            reference_pk=change.reference_pk,
            version=change.version,
            removed=change.op == DELETE,
        )
        for change in changes
        if change.version is not None
    ]
    BiographicChangeVersion.objects.bulk_create(
        versions,
        batch_size=BULK_CREATE_BATCH_SIZE,
        update_conflicts=True,
        unique_fields=["business_area", "program_code", "reference_pk"],
        update_fields=["version", "removed", "updated_at"],
    )


def _change_records(
    group: BiographicGroup, upserts: dict[str, PersonChange], deletes: set[str]
) -> list[BiographicRecord]:
    """Change the records of these people. Returns them, as changed.

    Sets still waiting for their approval are changed too: the approval looks at
    nothing but the records, so a change skipped here would be lost. A person HOPE
    exported has no record, and is changed in the HOPE population index only. A
    deleted person's record is kept, for its findings, and marked removed; an
    upsert for them later brings them back.
    """
    records = list(
        BiographicRecord.objects.select_for_update(no_key=True)
        .filter(
            dataset__group=group,
            dataset__state__in=BiographicSet.HOPE_CHANGES_STATES,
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
    """Make the group's index say what Postgres now says about these people.

    A person with a record is indexed again from it, which also brings back one
    deleted earlier. Anyone else is updated where the index has them.
    """
    if not _index_usable(group, search):
        result.index_skipped = True
        return

    # Documents of a set not approved yet, or approved a moment ago, say pending: they go too.
    removed_from = {str(record.dataset_id) for record in records if record.removed}
    if removed_from:
        # A run may have just indexed them, and a deletion only finds what a search would.
        search.refresh(group.pk)
    result.documents_deleted += search.delete_approved(group.pk, deletes, removed_from)

    from_records: dict[str, list[BiographicPayload]] = defaultdict(list)
    for record in records:
        if record.reference_pk in upserts:
            from_records[str(record.dataset_id)].append(upserts[record.reference_pk].to_payload())
    with_record = {record.reference_pk for record in records}
    others = [change.to_payload() for pk, change in upserts.items() if pk not in with_record]

    result.documents_updated += search.update_approved(group.pk, others)
    if from_records:
        result.documents_updated += _index_from_records(group, from_records, search)


def _index_from_records(
    group: BiographicGroup, payloads_by_set: dict[str, list[BiographicPayload]], search: BiographicSearch
) -> int:
    """Index people again, each with the status of their set. Returns the number written.

    A set can be decided between reading its state and writing its documents. The
    task that mirrors the decision may then run before the write, which would
    leave these people pending in an approved set: missing from the population,
    with nothing left to correct it. So the state is read again once the documents
    can be found, and a decision made meanwhile is mirrored here.
    """
    written = 0
    undecided: list[BiographicSet] = []
    for dataset in BiographicSet.objects.select_related("group").filter(pk__in=payloads_by_set):
        document_status = status.DOCUMENT_STATUS.get(dataset.state, status.STATUS_PENDING)
        if document_status == status.STATUS_PENDING:
            undecided.append(dataset)
        written += search.index_records(
            group.pk,
            group.business_area,
            group.program_code,
            str(dataset.pk),
            payloads_by_set[str(dataset.pk)],
            document_status,
        )
    search.refresh(group.pk)
    for dataset in undecided:
        dataset.refresh_from_db(fields=["state"])
        if dataset.state in status.DOCUMENT_STATUS:
            status.sync(dataset, search)
    return written


def _change_hope_population(
    program: ProgramKey,
    upserts: dict[str, PersonChange],
    deletes: list[str],
    search: BiographicSearch,
    result: ApplyResult,
) -> None:
    """Apply the changes to the people HOPE exported, where they are.

    Only documents already in the index change: a person HOPE did not export is
    not added, and one deleted here comes back only with HOPE's next export.
    """
    result.hope_documents_deleted += search.delete_hope_population(program, deletes)
    result.hope_documents_updated += search.update_hope_population(
        program, [change.to_payload() for change in upserts.values()]
    )


def _hope_population_usable(program: ProgramKey, search: BiographicSearch) -> bool:
    """Whether the program has a HOPE population index that can take the changes.

    One that was not built from this version's template is skipped, not
    retried: only a new export from HOPE fixes it, and that export brings
    HOPE's current data anyway. Retrying would hold up every other program.
    """
    try:
        return search.hope_population(program) is not None
    except HopeIndexError:
        logger.exception("The HOPE population of %s/%s cannot take HOPE's changes.", *program)
        return False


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
