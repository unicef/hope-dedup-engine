import fnmatch

import pytest

from hope_dedup_engine.apps.biographic import schemas
from hope_dedup_engine.apps.biographic.search import client, index

from testutils.biographic import make_payload


def test_scoreable_mapping_matches_the_contract():
    """The serializer validates against PAYLOAD_FIELDS; the mapping may not drift from it."""
    assert index.scoreable_fields() == set(schemas.PAYLOAD_FIELDS)


def test_index_name_uses_group_id(es_settings):
    assert index.index_name(15) == "test_biographic_15"
    assert index.index_name(16) != index.index_name(15)


def test_index_pattern_covers_every_group(es_settings):
    assert index.index_pattern() == "test_biographic_*"


def test_hope_index_name_is_the_program_lowercased(es_settings):
    assert index.hope_index_name("Afghanistan", "AB12") == "test_hope_biographic_afghanistan.ab12"


@pytest.mark.parametrize(("first", "second"), [(("a_b", "c"), ("a", "b_c")), (("a-b", "c"), ("a", "b-c"))])
def test_two_programs_never_share_a_hope_index(es_settings, first, second):
    """Slugs and codes cannot contain `.`, so the separator cannot be part of either."""
    assert index.hope_index_name(*first) != index.hope_index_name(*second)


def test_cleanup_by_pattern_never_matches_a_hope_index(es_settings):
    assert not fnmatch.fnmatchcase(index.hope_index_name("afg", "ab12"), index.index_pattern())


def test_the_hope_template_carries_this_versions_settings_and_mapping(es_settings):
    template = index.hope_template()

    assert template["index_patterns"] == ["test_hope_biographic_*"]
    assert fnmatch.fnmatchcase(index.hope_index_name("afg", "ab12"), template["index_patterns"][0])
    assert template["template"]["settings"] == index.index_settings()
    mappings = template["template"]["mappings"]
    assert mappings["properties"] == index.index_mapping()["properties"]
    assert mappings["dynamic"] == "strict"
    assert mappings["_meta"] == {"owner": "hope", "contract": index.HOPE_CONTRACT}


def test_similarity_script_is_hopes(es_settings):
    similarity = index.index_settings()["similarity"]["default"]

    assert similarity["type"] == "scripted"
    assert similarity["script"]["source"] == "return (1.0/doc.length)*query.boost"


def test_bundled_synonyms_are_used_when_unset(es_settings):
    synonyms = index.load_synonyms()

    assert any(line.startswith("johnathan,") for line in synonyms)


def test_synonyms_file_is_configurable(es_settings, tmp_path):
    path = tmp_path / "synonyms.txt"
    path.write_text("bill,william\n\n")
    es_settings.ELASTICSEARCH_SYNONYMS_FILE = str(path)

    assert index.load_synonyms() == ["bill,william"]


def test_document_carries_metadata_and_payload(es_settings):
    payload = make_payload("abc", given_name="Test", full_name="Test Testowski")

    document = index.to_document(payload, "afghanistan", "ab12", dataset_id="7")

    assert document["reference_pk"] == "abc"
    assert document["dataset_id"] == "7"
    assert document["business_area"] == "afghanistan"
    assert document["program_code"] == "ab12"
    assert document["status"] == "pending"
    assert document["given_name"] == "Test"
    assert set(document) == set(schemas.PAYLOAD_FIELDS) | index.METADATA_FIELDS


def test_dataset_id_is_a_keyword_so_it_holds_a_uuid():
    assert index.index_mapping()["properties"]["dataset_id"] == {"type": "keyword"}


def test_document_id_pairs_dataset_and_reference():
    assert index.document_id("7", "abc") == "7:abc"


@pytest.mark.elasticsearch
def test_ensure_index_is_idempotent(search, es_client, group):
    group_id, _, _ = group
    name = index.index_name(group_id)
    before = es_client.indices.get(index=name)[name]

    assert search.ensure_index(group_id) == name
    assert es_client.indices.get(index=name)[name] == before


@pytest.mark.elasticsearch
def test_settings_and_mapping_round_trip(es_client, group):
    group_id, _, _ = group
    name = index.index_name(group_id)

    created = es_client.indices.get(index=name)[name]

    settings_ = created["settings"]["index"]
    assert settings_["number_of_shards"] == "1"
    assert settings_["number_of_replicas"] == "0"
    assert settings_["similarity"]["default"]["script"]["source"] == index.SIMILARITY_SCRIPT
    assert settings_["analysis"]["analyzer"]["phonetic"] == {
        "tokenizer": "standard",
        "filter": ["lowercase", "my_metaphone"],
    }
    assert settings_["analysis"]["filter"]["my_metaphone"]["encoder"] == "double_metaphone"

    properties = created["mappings"]["properties"]
    assert properties["given_name"]["analyzer"] == "text_analyzer"
    assert properties["given_name"]["fields"]["phonetic"]["analyzer"] == "phonetic"
    assert properties["family_name"]["fields"]["phonetic"]["analyzer"] == "phonetic"
    assert properties["full_name"]["analyzer"] == "phonetic"
    assert properties["phone_no"]["similarity"] == "boolean"


def test_missing_phonetic_plugin_is_reported_clearly(mocker):
    es_client = mocker.Mock()
    es_client.cat.plugins.return_value = mocker.Mock(body=[{"component": "analysis-icu"}])

    with pytest.raises(client.PhoneticPluginMissingError, match="analysis-phonetic"):
        client.verify_phonetic_plugin(es_client)
