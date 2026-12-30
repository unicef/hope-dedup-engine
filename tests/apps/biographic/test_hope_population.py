"""HOPE's exported population, against a real cluster.

HOPE creates `hope_biographic_{ba}.{program}` with no body, the template this
deployment installs gives it its settings, and HOPE bulk-writes approved
documents keyed by `reference_pk`. These tests do the same, so they hold the
contract HOPE's export relies on.
"""

from typing import Any

import pytest
from elasticsearch import BadRequestError, NotFoundError
from elasticsearch.helpers import bulk

from hope_dedup_engine.apps.biographic.schemas import BiographicPayload, ProgramKey
from hope_dedup_engine.apps.biographic.search import index
from hope_dedup_engine.apps.biographic.search.backend import HopeIndexError, SearchItemError

from testutils.biographic import make_payload

pytestmark = pytest.mark.elasticsearch

ANA = {"given_name": "Ana", "family_name": "Silva", "full_name": "Ana Silva", "birth_date": "1990-01-01"}
JOSE = {"given_name": "Jose", "family_name": "Santos", "full_name": "Jose Santos", "birth_date": "1985-06-15"}


def hope_document(program: ProgramKey, payload: BiographicPayload) -> dict[str, Any]:
    """What HOPE's export writes for one person."""
    return index.to_document(payload, *program, index.HOPE_DATASET_ID, "approved")


@pytest.fixture
def program(group) -> ProgramKey:
    """The program of `group`: its HOPE index is the one a run of the group searches."""
    return ProgramKey(group[1], group[2])


@pytest.fixture
def template(search, es_client):
    search.install_hope_template()
    yield index.hope_template_name()
    es_client.options(ignore_status=404).indices.delete_index_template(name=index.hope_template_name())


@pytest.fixture
def hope_index(es_client, template, program):
    """The program's HOPE index, created as HOPE creates it: no body, settings from the template."""
    name = index.hope_index_name(*program)
    es_client.indices.create(index=name)
    yield name
    es_client.indices.delete(index=name, ignore_unavailable=True)


@pytest.fixture
def exported_people() -> list[BiographicPayload]:
    return [make_payload("h-ana", **ANA), make_payload("h-jose", **JOSE)]


@pytest.fixture
def exported(es_client, hope_index, program, exported_people) -> list[BiographicPayload]:
    """HOPE's export: one approved document per person, `_id` = `reference_pk`."""
    actions = [
        {"_index": hope_index, "_id": person.reference_pk, "_source": hope_document(program, person)}
        for person in exported_people
    ]
    bulk(es_client, actions, refresh=True)
    return exported_people


def search_both(search, group, program, payload, method):
    group_id = group[0]
    if method == "search":
        return search.search(group_id, payload, min_score=0.0, dataset_id="cw-set", hope_program=program)
    (hits,) = search.search_many(group_id, [payload], min_score=0.0, dataset_id="cw-set", hope_program=program)
    return hits


# --- the template -------------------------------------------------------------


def test_an_index_hope_creates_gets_this_versions_settings(es_client, hope_index):
    settings = es_client.indices.get_settings(index=hope_index)[hope_index]["settings"]["index"]
    mappings = es_client.indices.get_mapping(index=hope_index)[hope_index]["mappings"]

    assert settings["similarity"]["default"]["script"]["source"] == index.SIMILARITY_SCRIPT
    assert set(settings["analysis"]["analyzer"]) == {"phonetic", "text_analyzer"}
    assert (settings["number_of_shards"], settings["number_of_replicas"]) == ("1", "0")
    assert mappings["_meta"] == index.hope_meta()
    assert mappings["dynamic"] == "strict"
    assert mappings["properties"]["given_name"]["analyzer"] == "text_analyzer"


def test_a_field_the_mapping_lacks_is_refused(es_client, hope_index, program):
    """A field renamed on one side fails HOPE's write instead of being added and never read."""
    document = {**hope_document(program, make_payload("h1", **ANA)), "surname": "Silva"}

    with pytest.raises(BadRequestError, match="strict_dynamic_mapping_exception"):
        es_client.index(index=hope_index, id="h1", document=document)


def test_installing_the_template_again_is_harmless(search, template, es_client):
    search.install_hope_template()

    (found,) = es_client.indices.get_index_template(name=template)["index_templates"]
    assert found["index_template"]["template"]["mappings"]["_meta"] == index.hope_meta()


# --- finding and checking the index ---------------------------------------------


def test_a_program_hope_did_not_export_has_no_population(search, program):
    assert search.hope_population(program) is None


def test_the_population_is_counted(search, exported, program):
    assert search.hope_population(program) == 2


def test_an_index_created_without_the_template_is_refused(search, es_client, program):
    """No template, no `_meta`: Elasticsearch filled it with its defaults, which score differently."""
    name = index.hope_index_name(*program)
    es_client.indices.create(index=name)
    try:
        with pytest.raises(HopeIndexError, match="has _meta None"):
            search.hope_population(program)
    finally:
        es_client.indices.delete(index=name)


def test_an_index_from_an_older_template_is_refused(search, hope_index, program, monkeypatch):
    monkeypatch.setattr(index, "HOPE_CONTRACT", index.HOPE_CONTRACT + 1)

    with pytest.raises(HopeIndexError, match="export the population again"):
        search.hope_population(program)


@pytest.fixture
def mistyped_index(es_client, template, program):
    """Carries the template's `_meta`, but its creator mapped `status` itself, which wins over the template."""
    name = index.hope_index_name(*program)
    es_client.indices.create(index=name, mappings={"properties": {"status": {"type": "text"}}})
    yield name
    es_client.indices.delete(index=name, ignore_unavailable=True)


@pytest.mark.usefixtures("mistyped_index")
def test_an_index_with_a_mistyped_key_field_is_refused(search, program):
    with pytest.raises(HopeIndexError, match="maps `status` as text, not keyword"):
        search.hope_population(program)


def test_the_population_is_found_through_an_alias(search, es_client, template, program):
    """HOPE may export into a new index and move an alias to it, so a re-export has no gap."""
    alias = index.hope_index_name(*program)
    concrete = f"{alias}-20261211"
    es_client.indices.create(index=concrete)
    es_client.indices.put_alias(index=concrete, name=alias)
    try:
        es_client.index(index=alias, id="h1", document=hope_document(program, make_payload("h1", **ANA)), refresh=True)

        assert search.hope_population(program) == 1
    finally:
        es_client.indices.delete(index=concrete)


# --- searching it ------------------------------------------------------------------


@pytest.mark.parametrize("method", ["search", "search_many"])
def test_people_hope_exported_are_found_as_population(search, group, program, exported, method):
    hits = search_both(search, group, program, make_payload("cw-1", **ANA), method)

    assert [(hit.reference_pk, hit.dataset_id, hit.status) for hit in hits] == [("h-ana", "hope", "approved")]


def test_a_person_scores_the_same_in_either_index(search, group, program, exported):
    """The scripted similarity ignores term rarity, so a HOPE hit and a group hit are comparable."""
    group_id, business_area, program_code = group
    search.index_records(
        group_id, business_area, program_code, "approved-set", [make_payload("cw-ana", **ANA)], "approved"
    )
    search.refresh(group_id)

    hits = search_both(search, group, program, make_payload("cw-new", **ANA), "search_many")

    scores = {hit.reference_pk: hit.score for hit in hits}
    assert set(scores) == {"h-ana", "cw-ana"}
    assert scores["h-ana"] == pytest.approx(scores["cw-ana"])


def test_the_hope_index_is_searched_only_when_asked(search, group, exported):
    hits = search.search(group[0], make_payload("cw-1", **ANA), min_score=0.0, dataset_id="cw-set")

    assert hits == []


@pytest.fixture
def lost(es_client, program, exported) -> None:
    """The HOPE index was there when the run looked it up, and is gone now."""
    es_client.indices.delete(index=index.hope_index_name(*program))


@pytest.mark.usefixtures("lost")
@pytest.mark.parametrize(("method", "error"), [("search", NotFoundError), ("search_many", SearchItemError)])
def test_a_hope_index_that_disappeared_fails_the_search(search, group, program, method, error):
    """Searched only once found, so losing it mid-run is an error, not a quiet half result."""

    with pytest.raises(error, match="no such index"):
        search_both(search, group, program, make_payload("cw-1", **ANA), method)


# --- HOPE's changes ------------------------------------------------------------


def test_an_update_replaces_the_fields_of_exported_people_only(search, program, exported, es_client):
    renamed = make_payload("h-ana", **{**ANA, "family_name": "Souza", "full_name": "Ana Souza"})

    updated = search.update_hope_population(program, [renamed, make_payload("not-exported", **ANA)])

    assert updated == 1
    name = index.hope_index_name(*program)
    assert es_client.get(index=name, id="h-ana")["_source"]["family_name"] == "Souza"
    assert es_client.get(index=name, id="h-jose")["_source"]["family_name"] == "Santos"
    assert not es_client.exists(index=name, id="not-exported")


def test_a_delete_removes_exported_people(search, program, exported):
    assert search.delete_hope_population(program, ["h-ana", "not-exported"]) == 1
    assert search.hope_population(program) == 1


def test_changing_nobody_asks_nothing(search, program, mocker):
    spy = mocker.spy(search.client, "delete_by_query")

    assert search.delete_hope_population(program, []) == 0
    assert search.update_hope_population(program, []) == 0
    spy.assert_not_called()


# --- cleanup ---------------------------------------------------------------------


def test_cleanup_never_touches_a_hope_index(search, program, hope_index, es_client):
    es_client.index(
        index=hope_index,
        id="h1",
        document={**hope_document(program, make_payload("h1", **ANA)), "status": "rejected"},
        refresh=True,
    )

    deleted = search.delete_by_status("rejected")

    assert hope_index not in deleted
    assert es_client.exists(index=hope_index, id="h1")
