"""HOPE's changes to its people: `services.changes`."""

from typing import Any

import pytest
from testutils.biographic import FakeBiographicSearch, make_payload
from testutils.factories.biographic import (
    BiographicFindingFactory,
    BiographicGroupFactory,
    BiographicRecordFactory,
    BiographicSetFactory,
)

from hope_dedup_engine.apps.biographic.models import (
    BiographicChangeVersion,
    BiographicGroup,
    BiographicRecord,
    BiographicSet,
)
from hope_dedup_engine.apps.biographic.schemas import ProgramKey
from hope_dedup_engine.apps.biographic.search.backend import IndexMappingError
from hope_dedup_engine.apps.biographic.services import changes, process, status

pytestmark = pytest.mark.django_db

State = BiographicSet.State

# The program the messages are about, as the group and HOPE's index name it.
PROGRAM = ProgramKey("afg", "prog1")

OLD_PAYLOAD = {"full_name": "Maria Gonzalez", "given_name": "Maria", "family_name": "Gonzalez"}
NEW_PAYLOAD = {"full_name": "Maria Gonzales", "given_name": "Maria", "family_name": "Gonzales"}


def upsert(reference_pk: str, version: int | None = None, **payload: Any) -> dict[str, Any]:
    return {"op": "upsert", "reference_pk": reference_pk, "version": version, "payload": payload or NEW_PAYLOAD}


def delete(reference_pk: str, version: int | None = None) -> dict[str, Any]:
    return {"op": "delete", "reference_pk": reference_pk, "version": version}


def documents(search: FakeBiographicSearch, group: BiographicGroup) -> dict[str, Any]:
    return {key: doc.payload for key, doc in search.documents(group.pk).items()}


@pytest.fixture
def search() -> FakeBiographicSearch:
    return FakeBiographicSearch()


@pytest.fixture
def group() -> BiographicGroup:
    return BiographicGroupFactory(business_area="afg", program_code="prog1")


def _indexed_set(group: BiographicGroup, search: FakeBiographicSearch, state: str, status: str) -> BiographicSet:
    dataset = BiographicSetFactory(group=group, state=state)
    search.ensure_index(group.pk)
    records = [BiographicRecordFactory(dataset=dataset, reference_pk=pk, payload=OLD_PAYLOAD) for pk in ("p1", "p2")]
    search.index_records(
        group.pk,
        group.business_area,
        group.program_code,
        str(dataset.pk),
        [process.to_payload(record) for record in records],
        status,
    )
    return dataset


@pytest.fixture
def approved(group, search) -> BiographicSet:
    """An approved set: people p1 and p2, in Postgres and in the index."""
    return _indexed_set(group, search, State.APPROVED, "approved")


@pytest.fixture
def in_review(group, search, approved) -> BiographicSet:
    """A set still awaiting a decision, with its own pending p1 and p2."""
    return _indexed_set(group, search, State.DEDUPLICATED, "pending")


@pytest.fixture
def undecided_state() -> str:
    return State.DEDUPLICATED


@pytest.fixture
def undecided(group, search, undecided_state) -> BiographicSet:
    """The program's only set, not approved yet: HOPE has merged its people, the approval is still to come."""
    return _indexed_set(group, search, undecided_state, "pending")


@pytest.fixture
def decided_meanwhile(undecided, search, mocker):
    """Approve `undecided`, and mirror it into the index, just before a change writes its documents."""
    write = search.index_records

    def _approve_then_write(*args: Any, **kwargs: Any) -> int:
        BiographicSet.objects.filter(pk=undecided.pk).update(state=State.APPROVED, search_sync_pending=True)
        status.sync(BiographicSet.objects.get(pk=undecided.pk), search)
        return write(*args, **kwargs)

    mocker.patch.object(search, "index_records", side_effect=_approve_then_write)
    return undecided


@pytest.fixture
def exported(search) -> str:
    """A person HOPE exported into the program's HOPE index: no set, no record, maybe no group here."""
    search.export_hope_population(PROGRAM, make_payload("m1", **OLD_PAYLOAD), make_payload("m2", **OLD_PAYLOAD))
    return "m1"


def ledger(reference_pk: str) -> BiographicChangeVersion:
    return BiographicChangeVersion.objects.get(
        business_area=PROGRAM.business_area, program_code=PROGRAM.program_code, reference_pk=reference_pk
    )


@pytest.fixture
def finding(approved) -> Any:
    return BiographicFindingFactory(record=approved.records.get(reference_pk="p1"))


@pytest.fixture
def apply(search):
    """Validate a message, as the listener does, and apply it to the fake index."""

    def _apply(*items: dict[str, Any], business_area: str = "AFG", program_code: str = "PROG1") -> changes.ApplyResult:
        message = changes.parse({"business_area": business_area, "program_code": program_code, "items": list(items)})
        return changes.apply(message, search)

    return _apply


def test_an_update_changes_the_record_and_its_document(apply, approved, search, group):
    result = apply(upsert("p1"))

    record = approved.records.get(reference_pk="p1")
    assert record.payload == NEW_PAYLOAD
    assert record.full_name == "Maria Gonzales"
    assert documents(search, group)[f"{approved.pk}:p1"].family_name == "Gonzales"
    assert documents(search, group)[f"{approved.pk}:p2"].family_name == "Gonzalez"
    assert result.records_updated == 1
    assert result.documents_updated == 1


def test_an_update_clears_the_fields_hope_cleared(apply, approved, search, group):
    apply(upsert("p1", full_name="Maria Gonzales"))

    assert documents(search, group)[f"{approved.pk}:p1"].given_name is None


def test_an_update_reaches_a_person_hope_exported(apply, exported, search, group):
    result = apply(upsert(exported))

    assert search.hope_documents(PROGRAM)["m1"].family_name == "Gonzales"
    assert search.hope_documents(PROGRAM)["m2"].family_name == "Gonzalez"
    assert (result.records_updated, result.documents_updated, result.hope_documents_updated) == (0, 0, 1)


def test_a_deletion_removes_the_document_and_marks_the_record(apply, approved, finding, search, group):
    result = apply(delete("p1"))

    assert f"{approved.pk}:p1" not in documents(search, group)
    record = approved.records.get(reference_pk="p1")
    assert record.removed
    assert record.findings.get() == finding
    assert result.records_removed == 1
    assert result.documents_deleted == 1


def test_a_deletion_reaches_a_person_hope_exported(apply, exported, search, group):
    result = apply(delete(exported))

    assert set(search.hope_documents(PROGRAM)) == {"m2"}
    assert result.hope_documents_deleted == 1


def test_hope_people_change_before_the_program_has_a_group(apply, exported, search):
    """Exported programs usually have no group until Country Workspace's first set."""
    result = apply(upsert("m1", version=3), delete("m2", version=3))

    assert (result.group_found, result.hope_population_found) == (False, True)
    assert search.hope_documents(PROGRAM)["m1"].family_name == "Gonzales"
    assert "m2" not in search.hope_documents(PROGRAM)
    assert ledger("m1").version == 3
    assert not BiographicGroup.objects.exists()


def test_an_older_change_to_a_hope_person_is_skipped_without_a_group(apply, exported, search):
    apply(upsert("m1", version=5))

    result = apply(upsert("m1", version=4, full_name="Old", family_name="Old"))

    assert result.stale == 1
    assert search.hope_documents(PROGRAM)["m1"].family_name == "Gonzales"


def test_a_deleted_group_does_not_stop_changes_to_hope_people(apply, approved, exported, search, group):
    group.soft_delete()

    result = apply(upsert(exported))

    assert (result.group_found, result.hope_documents_updated) == (False, 1)
    assert approved.records.get(reference_pk="p1").payload == OLD_PAYLOAD


def test_the_ledger_outlives_a_deleted_group(apply, approved, group):
    """Versions belong to the person in the program, not to one registration of it."""
    apply(upsert("p1", version=5))
    group.soft_delete()
    BiographicSetFactory(group=BiographicGroupFactory(business_area="afg", program_code="prog1"))

    result = apply(delete("p1", version=4))

    assert result.stale == 1


def test_a_person_in_both_places_is_changed_in_both(apply, approved, search, group):
    search.export_hope_population(PROGRAM, make_payload("p1", **OLD_PAYLOAD))

    result = apply(upsert("p1"))

    assert documents(search, group)[f"{approved.pk}:p1"].family_name == "Gonzales"
    assert search.hope_documents(PROGRAM)["p1"].family_name == "Gonzales"
    assert (result.documents_updated, result.hope_documents_updated) == (1, 1)


def test_an_unusable_hope_index_is_skipped_and_the_group_still_changes(apply, approved, exported, search):
    search.unusable_hope_indexes.add(PROGRAM)

    result = apply(upsert("p1"), upsert(exported))

    assert not result.hope_population_found
    assert approved.records.get(reference_pk="p1").payload == NEW_PAYLOAD
    assert search.hope_documents(PROGRAM)["m1"].family_name == "Gonzalez"


@pytest.mark.parametrize(
    "undecided_state", [State.INDEXING, State.INDEXED, State.DEDUPLICATING, State.DEDUPLICATED, State.FAILED]
)
def test_a_change_made_before_the_approval_is_applied(apply, undecided, search, group):
    result = apply(upsert("p1"), delete("p2"))

    assert undecided.records.get(reference_pk="p1").payload == NEW_PAYLOAD
    assert undecided.records.get(reference_pk="p2").removed
    docs = search.documents(group.pk)
    assert set(docs) == {f"{undecided.pk}:p1"}
    assert docs[f"{undecided.pk}:p1"].payload.family_name == "Gonzales"
    assert docs[f"{undecided.pk}:p1"].status == "pending"
    assert (result.records_updated, result.records_removed) == (1, 1)


@pytest.mark.parametrize("undecided_state", [State.PENDING, State.REJECTED, State.CANCELED])
def test_a_set_hope_has_no_people_from_is_left_alone(apply, undecided, search, group):
    apply(upsert("p1"), delete("p2"))

    assert undecided.records.get(reference_pk="p1").payload == OLD_PAYLOAD
    assert not undecided.records.get(reference_pk="p2").removed
    assert set(documents(search, group)) == {f"{undecided.pk}:p1", f"{undecided.pk}:p2"}


def test_an_approval_during_a_change_reaches_the_changed_person(apply, decided_meanwhile, search, group):
    apply(upsert("p1"))

    document = search.documents(group.pk)[f"{decided_meanwhile.pk}:p1"]
    assert (document.status, document.payload.family_name) == ("approved", "Gonzales")


def test_an_update_brings_back_a_person_deleted_earlier(apply, approved, search, group):
    apply(delete("p1"))

    apply(upsert("p1"))

    assert not approved.records.get(reference_pk="p1").removed
    assert documents(search, group)[f"{approved.pk}:p1"].family_name == "Gonzales"


def test_a_change_older_than_the_one_applied_is_skipped(apply, approved, search, group):
    apply(upsert("p1", version=5))

    result = apply(delete("p1", version=4))

    assert result.stale == 1
    assert not approved.records.get(reference_pk="p1").removed
    assert f"{approved.pk}:p1" in documents(search, group)
    assert ledger("p1").version == 5


def test_a_change_with_the_same_version_is_applied_again(apply, approved, search, group):
    """The retry of a message whose index write failed after Postgres committed."""
    search.fail_on = "index_records"
    with pytest.raises(RuntimeError):
        apply(upsert("p1", version=5))
    assert documents(search, group)[f"{approved.pk}:p1"].family_name == "Gonzalez"

    search.fail_on = None
    result = apply(upsert("p1", version=5))

    assert result.stale == 0
    assert documents(search, group)[f"{approved.pk}:p1"].family_name == "Gonzales"


def test_a_newer_version_is_stored(apply, approved, group):
    apply(upsert("p1", version=5))
    apply(delete("p1", version=7))

    version = ledger("p1")
    assert (version.version, version.removed) == (7, True)


def test_a_change_without_a_version_is_always_applied(apply, approved, group):
    apply(upsert("p1", version=5))

    result = apply(delete("p1"))

    assert result.stale == 0
    assert approved.records.get(reference_pk="p1").removed
    assert ledger("p1").version == 5


def test_the_newest_change_to_a_person_in_one_message_wins(apply, approved):
    apply(delete("p1", version=9), upsert("p1", version=3))
    apply(upsert("p2"), delete("p2"))

    assert approved.records.get(reference_pk="p1").removed
    assert approved.records.get(reference_pk="p2").removed


def test_the_connection_is_kept_alive_after_every_chunk(approved, search, monkeypatch, mocker):
    monkeypatch.setattr(changes, "CHUNK_SIZE", 1)
    keep_alive = mocker.Mock()
    message = changes.parse({"business_area": "afg", "program_code": "prog1", "items": [upsert("p1"), delete("p2")]})

    changes.apply(message, search, keep_alive)

    assert keep_alive.call_count == 2


@pytest.fixture
def without_versions() -> list[dict[str, Any]]:
    """Items as HOPE may send them: `version` left out, not sent as null."""
    return [
        {"op": "upsert", "reference_pk": "p1", "payload": NEW_PAYLOAD},
        {"op": "delete", "reference_pk": "p2"},
    ]


def test_items_may_leave_the_version_out(apply, approved, search, group, without_versions):
    result = apply(*without_versions)

    assert (result.records_updated, result.records_removed) == (1, 1)
    assert documents(search, group)[f"{approved.pk}:p1"].family_name == "Gonzales"
    assert f"{approved.pk}:p2" not in documents(search, group)
    assert not BiographicChangeVersion.objects.exists()


@pytest.fixture
def just_approved(group, search) -> BiographicSet:
    """Approved in Postgres, its documents still pending: the task mirroring the decision has not run."""
    return _indexed_set(group, search, State.APPROVED, "pending")


def test_a_person_deleted_before_the_approval_reaches_the_index_stays_deleted(apply, just_approved, search, group):
    apply(delete("p1"))
    search.set_status(group.pk, str(just_approved.pk), "approved")

    assert f"{just_approved.pk}:p1" not in documents(search, group)
    assert f"{just_approved.pk}:p2" in documents(search, group)


def test_a_person_in_two_sets_is_changed_in_both(apply, approved, in_review, search, group):
    apply(upsert("p1"), delete("p2"))

    docs = search.documents(group.pk)
    assert set(docs) == {f"{approved.pk}:p1", f"{in_review.pk}:p1"}
    assert {doc.payload.family_name for doc in docs.values()} == {"Gonzales"}
    assert (docs[f"{approved.pk}:p1"].status, docs[f"{in_review.pk}:p1"].status) == ("approved", "pending")


@pytest.mark.parametrize("deleted", [False, True], ids=["unknown", "deleted"])
def test_a_program_dedup_does_not_know_changes_nothing(apply, approved, search, deleted):
    approved.group.deleted = deleted
    approved.group.save()

    result = apply(upsert("p1"), program_code="prog1" if deleted else "other")

    assert not result.group_found
    assert not result.hope_population_found
    assert approved.records.get(reference_pk="p1").payload == OLD_PAYLOAD
    assert not [call for call in search.calls if call[0].startswith(("update_", "delete_"))]
    assert not BiographicChangeVersion.objects.exists()


def test_a_missing_index_is_not_created_and_postgres_keeps_the_change(apply, approved, search, group):
    search.indexes.clear()
    search.calls.clear()

    result = apply(upsert("p1"))

    assert result.index_skipped
    assert approved.records.get(reference_pk="p1").payload == NEW_PAYLOAD
    assert not search.index_exists(group.pk)
    assert search.calls == []


def test_an_unusable_index_is_skipped_and_postgres_keeps_the_change(apply, approved, search, mocker):
    mocker.patch.object(search, "index_exists", side_effect=IndexMappingError("x", "status", None, "keyword"))

    result = apply(delete("p1"))

    assert result.index_skipped
    assert approved.records.get(reference_pk="p1").removed


def test_a_large_message_is_applied_a_chunk_at_a_time(apply, approved, exported, search, monkeypatch):
    monkeypatch.setattr(changes, "CHUNK_SIZE", 2)
    search.calls.clear()

    result = apply(upsert("p1"), upsert("p2"), upsert(exported))

    assert result.records_updated == 2
    assert (result.documents_updated, result.hope_documents_updated) == (2, 1)
    assert [call for call in search.calls if call[0] == "update_approved"] == [
        ("update_approved", 0),
        ("update_approved", 1),
    ]


def test_a_rebuild_leaves_out_people_hope_deleted(apply, approved, search, group):
    apply(delete("p1"))
    search.indexes.clear()

    process.rebuild(group, search)

    assert set(documents(search, group)) == {f"{approved.pk}:p2"}


def test_a_rebuild_restores_what_hope_changed(apply, approved, search, group):
    apply(upsert("p1"))
    search.indexes.clear()

    process.rebuild(group, search)

    assert documents(search, group)[f"{approved.pk}:p1"].family_name == "Gonzales"


@pytest.mark.parametrize(
    "data",
    [
        None,
        "text",
        {"program_code": "prog1", "items": [delete("p1")]},
        {"business_area": "afg", "program_code": "prog1", "items": []},
        {"business_area": "afg", "program_code": "prog1", "items": "p1"},
    ],
    ids=["null", "text", "no-business-area", "no-items", "items-not-a-list"],
)
def test_a_message_without_a_program_or_items_is_invalid(data):
    with pytest.raises(changes.InvalidMessageError):
        changes.parse(data)


def test_invalid_items_are_set_aside_and_the_rest_kept():
    message = changes.parse(
        {
            "business_area": "afg",
            "program_code": "prog1",
            "items": [
                upsert("p1"),
                {"op": "upsert", "reference_pk": "p2"},
                {"op": "rename", "reference_pk": "p3"},
                upsert("p4", given_name="Maria"),
                delete("p5", version=-1),
                "p6",
                delete("p7"),
            ],
        }
    )

    assert [change.reference_pk for change in message.changes] == ["p1", "p7"]
    assert set(message.rejected) == {1, 2, 3, 4, 5}
    assert "payload" in message.rejected[1]
    assert "full_name" in message.rejected[3]["payload"]


def test_a_payload_keeps_only_the_scoreable_fields():
    message = changes.parse(
        {
            "business_area": "afg",
            "program_code": "prog1",
            "items": [upsert("p1", full_name="Maria", photo="x"), {**delete("p2"), "payload": NEW_PAYLOAD}],
        }
    )

    assert message.changes[0].payload == {"full_name": "Maria"}
    assert message.changes[1].payload is None


def test_records_of_other_programs_are_never_touched(apply, approved):
    other = BiographicRecordFactory(
        dataset=BiographicSetFactory(state=State.APPROVED), reference_pk="p1", payload=OLD_PAYLOAD
    )

    apply(upsert("p1"))

    other.refresh_from_db()
    assert other.payload == OLD_PAYLOAD
    assert BiographicRecord.objects.filter(payload=NEW_PAYLOAD).get().dataset == approved
