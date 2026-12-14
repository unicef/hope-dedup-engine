"""Integration tests against a real cluster.

The query path is never mocked: the point of these tests is that the engine
itself produces the expected scores.
"""

from uuid import uuid4

import pytest

from hope_dedup_engine.apps.biographic.search import index
from hope_dedup_engine.apps.biographic.search.backend import IndexMappingError

from testutils.biographic import make_payload

pytestmark = pytest.mark.elasticsearch

# Real set ids: numeric strings would pass on the old `long` mapping too.
DATASET = str(uuid4())
OTHER = str(uuid4())
THIRD = str(uuid4())


def index_records(search, group, records, dataset_id=DATASET):
    group_id, business_area, program_code = group
    indexed = search.index_records(group_id, business_area, program_code, dataset_id, records)
    search.refresh(group_id)
    return indexed


def find(search, group, payload, *, min_score=0.0, dataset_id=DATASET, size=100):
    group_id = group[0]
    return search.search(
        group_id,
        payload,
        min_score=min_score,
        dataset_id=dataset_id,
        size=size,
    )


def best_score(hits):
    return hits[0].score if hits else 0.0


def test_index_exists_follows_the_index(search, group, es_client):
    group_id = group[0]
    assert search.index_exists(group_id)

    es_client.indices.delete(index=index.index_name(group_id))

    assert not search.index_exists(group_id)
    search.ensure_index(group_id)
    assert search.index_exists(group_id)


def test_an_index_with_the_old_mapping_is_refused_up_front(search, group, es_client):
    """Before set ids were UUIDs, `dataset_id` was a `long`: every query on it would fail."""
    group_id = group[0]
    name = index.index_name(group_id)
    es_client.indices.delete(index=name)
    mapping = index.index_mapping()
    mapping["properties"]["dataset_id"] = {"type": "long"}
    es_client.indices.create(index=name, settings=index.index_settings(), mappings=mapping)

    with pytest.raises(IndexMappingError, match="maps `dataset_id` as long, not keyword"):
        search.index_exists(group_id)
    with pytest.raises(IndexMappingError):
        search.ensure_index(group_id)


def test_documents_hope_wrote_with_a_numeric_dataset_id_are_population(search, group, es_client):
    """HOPE puts its own people in program indexes as `dataset_id` 0, a number."""
    group_id, business_area, program_code = group
    name = index.index_name(group_id)
    hope = index.to_document(
        make_payload("hope-1", given_name="Test", family_name="Testowski"), business_area, program_code, "0", "approved"
    )
    es_client.index(index=name, id="0:hope-1", document={**hope, "dataset_id": 0}, refresh=True)
    index_records(search, group, [make_payload("mine", given_name="Test", family_name="Testowski")])

    hits = find(search, group, make_payload("q", given_name="Test", family_name="Testowski"))

    assert {hit.reference_pk: (hit.dataset_id, hit.status) for hit in hits} == {
        "hope-1": ("0", "approved"),
        "mine": (DATASET, "pending"),
    }


def test_index_records_counts_and_needs_a_refresh(search, group):
    group_id, business_area, program_code = group
    records = [
        make_payload("a", given_name="Test", family_name="Testowski", full_name="Test Testowski"),
        make_payload("b", given_name="Tesa", family_name="Testowski", full_name="Tesa Testowski"),
    ]

    indexed = search.index_records(group_id, business_area, program_code, DATASET, records)
    assert indexed == 2

    probe = make_payload("probe", given_name="Test", family_name="Testowski", full_name="Test Testowski")
    assert find(search, group, probe) == []

    search.refresh(group_id)
    assert len(find(search, group, probe)) == 2


def test_indexing_nothing_is_not_an_error(search, group):
    group_id, business_area, program_code = group

    assert search.index_records(group_id, business_area, program_code, DATASET, []) == 0


def test_phonetic_match_on_spelling_variants(search, group):
    index_records(
        search,
        group,
        [make_payload("a", given_name="Stephen", family_name="Smith", full_name="Stephen Smith")],
    )

    hits = find(search, group, make_payload("b", given_name="Steven", family_name="Smith", full_name="Steven Smith"))

    assert [hit.reference_pk for hit in hits] == ["a"]


def test_fuzzy_matches_a_typo_but_not_a_different_name(search, group):
    index_records(
        search,
        group,
        [make_payload("a", given_name="Barbara", family_name="Kowalski", full_name="Barbara Kowalski")],
    )

    typo = find(search, group, make_payload("b", given_name="Barbora", family_name="Kowalski"))
    different = find(search, group, make_payload("c", given_name="Zygmunt", family_name="Kowalski"))

    # Both names match through the `must` branch, so the typo scores about 8.
    assert best_score(typo) > 4
    # Only the family name matches, so this resolves through `should`, about 1.
    assert best_score(different) < 2


def test_both_names_score_materially_higher_than_one(search, group):
    index_records(
        search,
        group,
        [
            make_payload("both", given_name="Test", family_name="Testowski", full_name="Test Testowski"),
            make_payload("family", given_name="Zygmunt", family_name="Testowski", full_name="Zygmunt Testowski"),
        ],
    )

    hits = {
        hit.reference_pk: hit.score
        for hit in find(search, group, make_payload("q", given_name="Test", family_name="Testowski"))
    }

    assert hits["both"] > 3 * hits["family"]


def test_full_name_fallback_fires_when_a_name_is_missing(search, group):
    index_records(
        search,
        group,
        [make_payload("a", given_name="Test", family_name="Testowski", full_name="Test Testowski")],
    )

    hits = find(search, group, make_payload("b", full_name="Test Testowski"))

    assert [hit.reference_pk for hit in hits] == ["a"]
    assert best_score(hits) == pytest.approx(8.0, abs=0.5)


def test_min_score_drops_weak_matches(search, group):
    index_records(
        search,
        group,
        [make_payload("a", given_name="Zygmunt", family_name="Testowski", full_name="Zygmunt Testowski")],
    )
    probe = make_payload("b", given_name="Test", family_name="Testowski")

    assert find(search, group, probe, min_score=0.5) != []
    assert find(search, group, probe, min_score=5.0) == []


def test_the_record_itself_is_excluded(search, group):
    records = [
        make_payload("a", given_name="Test", family_name="Testowski", full_name="Test Testowski"),
        make_payload("b", given_name="Test", family_name="Testowski", full_name="Test Testowski"),
    ]
    index_records(search, group, records)

    hits = find(search, group, records[0])

    assert [hit.reference_pk for hit in hits] == ["b"]


def test_an_approved_copy_of_the_same_reference_pk_is_excluded_too(search, group):
    """A reference_pk names one person, so a record never matches an earlier copy of itself."""
    group_id = group[0]
    record = make_payload("same-pk", given_name="Test", family_name="Testowski", full_name="Test Testowski")
    index_records(search, group, [record], dataset_id=OTHER)
    search.set_status(group_id, OTHER, "approved")
    index_records(search, group, [record], dataset_id=DATASET)

    assert find(search, group, record) == []


def test_one_search_returns_both_sides_and_says_which_is_which(search, group):
    group_id = group[0]
    index_records(
        search, group, [make_payload("approved", given_name="Test", family_name="Testowski")], dataset_id=OTHER
    )
    search.set_status(group_id, OTHER, "approved")
    index_records(search, group, [make_payload("pending", given_name="Test", family_name="Testowski")])

    hits = find(search, group, make_payload("q", given_name="Test", family_name="Testowski"))

    assert {hit.reference_pk: (hit.dataset_id, hit.status) for hit in hits} == {
        "pending": (DATASET, "pending"),
        "approved": (OTHER, "approved"),
    }


def test_other_datasets_still_pending_are_not_candidates(search, group):
    """Two batches in flight must not see each other: only approved records are shared."""
    index_records(search, group, [make_payload("other", given_name="Test", family_name="Testowski")], dataset_id=OTHER)
    index_records(search, group, [make_payload("mine", given_name="Test", family_name="Testowski")])

    hits = find(search, group, make_payload("q", given_name="Test", family_name="Testowski"))

    assert [hit.reference_pk for hit in hits] == ["mine"]


def test_rejected_records_are_not_candidates(search, group):
    group_id = group[0]
    index_records(
        search, group, [make_payload("rejected", given_name="Test", family_name="Testowski")], dataset_id=OTHER
    )
    search.set_status(group_id, OTHER, "rejected")

    assert find(search, group, make_payload("q", given_name="Test", family_name="Testowski")) == []


def test_different_group_ids_are_isolated_even_for_the_same_program(search, make_group):
    mine = make_group()
    theirs = make_group(program_code=mine[2], business_area=mine[1])
    index_records(search, theirs, [make_payload("theirs", given_name="Test", family_name="Testowski")])
    index_records(search, mine, [make_payload("mine", given_name="Test", family_name="Testowski")])

    hits = find(search, mine, make_payload("q", given_name="Test", family_name="Testowski"))

    assert [hit.reference_pk for hit in hits] == ["mine"]


def test_set_status_touches_only_the_target_dataset(search, group, es_client):
    group_id = group[0]
    index_records(search, group, [make_payload("a", given_name="Test", family_name="Testowski")], dataset_id=DATASET)
    index_records(search, group, [make_payload("b", given_name="Test", family_name="Testowski")], dataset_id=OTHER)

    updated = search.set_status(group_id, DATASET, "approved")

    assert updated == 1
    name = index.index_name(group_id)
    assert es_client.get(index=name, id=f"{DATASET}:a")["_source"]["status"] == "approved"
    assert es_client.get(index=name, id=f"{OTHER}:b")["_source"]["status"] == "pending"


def test_rejected_cleanup_reports_per_index_and_spares_the_rest(search, make_group, es_client):
    first = make_group()
    second = make_group()
    for group in (first, second):
        group_id = group[0]
        index_records(
            search, group, [make_payload("rejected", given_name="Test", family_name="Testowski")], dataset_id=DATASET
        )
        search.set_status(group_id, DATASET, "rejected")
        index_records(
            search, group, [make_payload("approved", given_name="Test", family_name="Testowski")], dataset_id=OTHER
        )
        search.set_status(group_id, OTHER, "approved")
        index_records(
            search, group, [make_payload("pending", given_name="Test", family_name="Testowski")], dataset_id=THIRD
        )

    deleted = search.delete_by_status("rejected")

    for group in (first, second):
        name = index.index_name(group[0])
        assert deleted[name] == 1
        remaining = {
            hit["_source"]["reference_pk"]: hit["_source"]["status"]
            for hit in es_client.search(index=name, query={"match_all": {}})["hits"]["hits"]
        }
        assert remaining == {"approved": "approved", "pending": "pending"}


# --- search_many ------------------------------------------------------------


def test_search_many_returns_exactly_what_search_returns_per_payload(search, group, mocker):
    mocker.patch("hope_dedup_engine.apps.biographic.search.backend.MSEARCH_CHUNK_SIZE", 2)
    index_records(
        search,
        group,
        [
            make_payload("a", given_name="Test", family_name="Testowski", full_name="Test Testowski"),
            make_payload("b", given_name="Tesa", family_name="Testowski", full_name="Tesa Testowski"),
            make_payload("c", given_name="Zed", family_name="Zedowski", full_name="Zed Zedowski"),
        ],
    )
    probes = [
        make_payload("p1", given_name="Test", family_name="Testowski", full_name="Test Testowski"),
        make_payload("p2", given_name="Nobody", family_name="Nowhere", full_name="Nobody Nowhere"),
        make_payload("p3", given_name="Zed", family_name="Zedowski", full_name="Zed Zedowski"),
    ]
    group_id = group[0]

    batched = search.search_many(group_id, probes, min_score=1.0, dataset_id=DATASET, size=2)

    assert len(batched) == 3
    for probe, hits in zip(probes, batched, strict=True):
        assert hits == find(search, group, probe, min_score=1.0, size=2)
    assert [h.reference_pk for h in batched[0]] == ["a", "b"]
    assert batched[1] == []
    assert [h.reference_pk for h in batched[2]] == ["c"]


def test_search_many_with_nothing_asks_nothing(search, group, mocker):
    spy = mocker.spy(search.client, "msearch")
    assert search.search_many(group[0], [], min_score=1.0, dataset_id=DATASET) == []
    spy.assert_not_called()


def test_search_many_raises_on_a_failed_item(search, group, mocker):
    from hope_dedup_engine.apps.biographic.search.backend import SearchItemError

    probe = make_payload("p", given_name="Test", family_name="Testowski", full_name="Test Testowski")
    mocker.patch.object(
        search.client,
        "msearch",
        return_value={
            "responses": [
                {"hits": {"hits": []}},
                {"error": {"type": "search_phase_execution_exception", "reason": "all shards failed"}, "status": 503},
            ]
        },
    )

    with pytest.raises(SearchItemError, match="Search 1 failed: search_phase_execution_exception") as info:
        search.search_many(group[0], [probe, probe], min_score=1.0, dataset_id=DATASET)
    assert info.value.position == 1


def source(es_client, group, dataset_id, reference_pk):
    return es_client.get(index=index.index_name(group[0]), id=index.document_id(dataset_id, reference_pk))["_source"]


@pytest.fixture
def population(search, group):
    """`a` and `b` approved in DATASET, `a` again pending in OTHER, a set still in review."""
    maria = {"given_name": "Maria", "family_name": "Gonzalez", "full_name": "Maria Gonzalez", "phone_no": "123"}
    group_id, business_area, program_code = group
    search.index_records(
        group_id,
        business_area,
        program_code,
        DATASET,
        [make_payload("a", **maria), make_payload("b", **maria)],
        "approved",
    )
    search.index_records(group_id, business_area, program_code, OTHER, [make_payload("a", **maria)])
    search.refresh(group_id)
    return group


def test_update_approved_replaces_the_fields_of_approved_documents_only(search, population, es_client):
    changed = make_payload("a", given_name="Mary", family_name="Gonzales", full_name="Mary Gonzales")

    assert search.update_approved(population[0], [changed]) == 1

    updated = source(es_client, population, DATASET, "a")
    assert (updated["given_name"], updated["full_name"], updated["phone_no"]) == ("Mary", "Mary Gonzales", None)
    assert (updated["dataset_id"], updated["status"], updated["reference_pk"]) == (DATASET, "approved", "a")
    assert source(es_client, population, OTHER, "a")["given_name"] == "Maria"
    assert source(es_client, population, DATASET, "b")["given_name"] == "Maria"


def test_an_updated_person_is_found_under_the_new_name(search, population):
    search.update_approved(population[0], [make_payload("a", given_name="Ahmad", family_name="Karimi")])

    probe = make_payload("p", given_name="Ahmad", family_name="Karimi", full_name="Ahmad Karimi")
    assert [hit.reference_pk for hit in find(search, population, probe, min_score=1.0, dataset_id=THIRD)] == ["a"]


def test_delete_approved_deletes_approved_documents_only(search, population, es_client):
    assert search.delete_approved(population[0], ["a", "unknown"]) == 1

    name = index.index_name(population[0])
    assert not es_client.exists(index=name, id=index.document_id(DATASET, "a"))
    assert es_client.exists(index=name, id=index.document_id(OTHER, "a"))
    assert es_client.exists(index=name, id=index.document_id(DATASET, "b"))


def test_delete_approved_also_deletes_the_named_sets_documents(search, population, es_client):
    """A set approved in Postgres whose documents still say pending."""
    assert search.delete_approved(population[0], ["a"], {OTHER}) == 2

    name = index.index_name(population[0])
    assert not es_client.exists(index=name, id=index.document_id(DATASET, "a"))
    assert not es_client.exists(index=name, id=index.document_id(OTHER, "a"))
    assert es_client.exists(index=name, id=index.document_id(DATASET, "b"))


def test_changing_nobody_asks_nothing(search, group, mocker):
    update = mocker.spy(search.client, "update_by_query")
    delete = mocker.spy(search.client, "delete_by_query")

    assert search.update_approved(group[0], []) == 0
    assert search.delete_approved(group[0], []) == 0

    update.assert_not_called()
    delete.assert_not_called()
