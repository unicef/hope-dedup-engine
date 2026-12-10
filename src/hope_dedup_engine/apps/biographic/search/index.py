"""Index naming, settings and mapping for biographic deduplication.

Ported from HOPE, which is the calibration reference for every score this library
produces:

* ``hope/apps/household/documents.py`` - index settings and ``IndividualDocument``
* ``hope/apps/core/es_analyzers.py`` - phonetic and synonym analyzers
* ``hope/apps/utils/elasticsearch_utils.py`` - the similarity script

Fidelity matters more than elegance here. The duplicate thresholds downstream are
calibrated against these exact settings, so a change to the similarity script, an
analyzer or a field type silently invalidates them.
"""

from pathlib import Path
from typing import Any

from django.conf import settings

from hope_dedup_engine.apps.biographic import schemas

# HOPE replaces Elasticsearch's default BM25 relevance with this script, as an
# index-level default. A matching text field then scores roughly
# `boost / token_count`, and term rarity stops mattering: "Smith" and
# "Abdulrahman" are worth the same. Without it every score, and therefore every
# threshold downstream, is wrong.
SIMILARITY_SCRIPT = "return (1.0/doc.length)*query.boost"

PHONETIC_PLUGIN = "analysis-phonetic"

BUNDLED_SYNONYMS_FILE = Path(__file__).parent / "synonyms.txt"

# Written by the library, not supplied by the caller, so they are not part of
# `schemas.PAYLOAD_FIELDS`.
METADATA_FIELDS = frozenset(
    {
        "reference_pk",
        "dataset_id",
        "business_area",
        "program_code",
        "status",
    }
)


# Fields whose type an existing index must match. The queries filter on them, and
# a wrong type fails every query that does.
KEY_FIELDS = ("dataset_id", "status")


def index_name(group_id: int) -> str:
    """Return the Elasticsearch index name for one `BiographicGroup`.

    The group's database PK identifies its index, not the business area and
    program code. Soft-deleting a group and registering the same program again
    creates a new group with a different PK, so the new population starts empty
    and cannot match documents belonging to the deleted group.

    The old index remains until physical cleanup. The group PK is internal to
    DedupEngine; API clients still identify programs by business area and code.
    """
    return f"{settings.ELASTICSEARCH_PREFIX}biographic_{group_id}"


def index_pattern() -> str:
    """Match every biographic index this deployment owns.

    Never a HOPE population index: those start with `hope_biographic_`, so a
    cleanup across this pattern cannot touch them.
    """
    return f"{settings.ELASTICSEARCH_PREFIX}biographic_*"


# HOPE's existing population: people registered in HOPE before their business
# area moved to Country Workspace. HOPE exports them into an index of its own per
# program, created from the template below. There is no set or record behind
# them here, so this deployment never creates, rebuilds or deletes that index;
# it searches it, and applies HOPE's changes to the documents already there.
HOPE_DATASET_ID = "hope"
HOPE_OWNER = "hope"
# Bump on any change to `index_settings()` or `index_mapping()`. HOPE indexes built
# from the old template keep the old settings, so their scores would no longer be
# comparable; they are refused until HOPE exports them again.
HOPE_CONTRACT = 1
# Above any catch-all template, so ours decides the settings of a HOPE index.
HOPE_TEMPLATE_PRIORITY = 500


def hope_index_name(business_area: str, program_code: str) -> str:
    """Return the name of a program's HOPE population index.

    Built from the program, not the group, so HOPE can name it without asking,
    and it outlives a deleted group. The `.` cannot appear in a business area
    slug or a program code, so two programs never share a name.
    """
    return f"{settings.ELASTICSEARCH_PREFIX}hope_biographic_{business_area.lower()}.{program_code.lower()}"


def hope_template_name() -> str:
    return f"{settings.ELASTICSEARCH_PREFIX}hope_biographic"


def hope_meta() -> dict[str, Any]:
    """Return what a HOPE population index must carry in its mapping's `_meta` to be searched."""
    return {"owner": HOPE_OWNER, "contract": HOPE_CONTRACT}


def hope_template() -> dict[str, Any]:
    """Return the index template that gives every HOPE population index this deployment's settings.

    HOPE creates the index with no body, and Elasticsearch applies the template:
    the similarity script, analyzers and mapping exist only here. `dynamic:
    strict` makes a write of a field the mapping lacks fail, instead of adding a
    field nobody reads.
    """
    return {
        "index_patterns": [f"{settings.ELASTICSEARCH_PREFIX}hope_biographic_*"],
        "priority": HOPE_TEMPLATE_PRIORITY,
        "template": {
            "settings": index_settings(),
            "mappings": {**index_mapping(), "dynamic": "strict", "_meta": hope_meta()},
        },
    }


def load_synonyms() -> list[str]:
    """Read the synonyms driving nickname equivalence (Bill/William) on `given_name`."""
    configured = settings.ELASTICSEARCH_SYNONYMS_FILE
    path = Path(configured) if configured else BUNDLED_SYNONYMS_FILE
    return [line.strip() for line in path.read_text().splitlines() if line.strip()]


def index_settings() -> dict[str, Any]:
    return {
        "number_of_shards": 1,
        "number_of_replicas": 0,
        "similarity": {
            "default": {
                "type": "scripted",
                "script": {"source": SIMILARITY_SCRIPT},
            },
        },
        "analysis": {
            "filter": {
                # HOPE passes `langauge_set` here, a typo Elasticsearch ignores.
                # Dropped rather than copied; scores are unaffected.
                "my_metaphone": {
                    "type": "phonetic",
                    "encoder": "double_metaphone",
                    "replace": False,
                },
                # Applied at index time on `given_name` (see the mapping): a name
                # with synonyms is stored as every spelling in its group. A query
                # spelling in the group scores normally (about 1 for the given
                # name). A spelling outside it is fuzzy-matched against each
                # stored spelling and the scripted similarity sums them: "Muhammad"
                # against a stored "Mohammed" scores about 7.8 on the given name
                # alone, so it clears the 6.0 default threshold by itself and
                # outscores an exact match. HOPE has the same behaviour and its
                # thresholds are calibrated against it, so it is kept, not fixed.
                "synonym_tokenfilter": {
                    "type": "synonym",
                    "synonyms": load_synonyms(),
                },
            },
            "analyzer": {
                "phonetic": {
                    "tokenizer": "standard",
                    "filter": ["lowercase", "my_metaphone"],
                },
                "text_analyzer": {
                    "tokenizer": "standard",
                    "filter": ["lowercase", "synonym_tokenfilter"],
                },
            },
        },
    }


def index_mapping() -> dict[str, Any]:
    """Return the mapping.

    `similarity: boolean` fields are pure exact match: they score `1 * boost`, or
    nothing at all.
    """
    return {
        "properties": {
            "reference_pk": {"type": "keyword"},
            "dataset_id": {"type": "keyword"},
            "business_area": {"type": "keyword", "similarity": "boolean"},
            "program_code": {"type": "keyword"},
            "status": {"type": "keyword"},
            "given_name": {
                "type": "text",
                "analyzer": "text_analyzer",
                "fields": {"phonetic": {"type": "text", "analyzer": "phonetic"}},
            },
            "family_name": {
                "type": "text",
                "fields": {"phonetic": {"type": "text", "analyzer": "phonetic"}},
            },
            "full_name": {"type": "text", "analyzer": "phonetic"},
            "middle_name": {"type": "text", "analyzer": "phonetic"},
            "birth_date": {"type": "date"},
            "phone_no": {"type": "keyword", "similarity": "boolean"},
            "phone_no_alternative": {"type": "keyword", "similarity": "boolean"},
            "sex": {"type": "keyword"},
            "relationship": {"type": "keyword"},
        },
    }


def scoreable_fields() -> set[str]:
    """Return the properties a caller supplies, which must equal `schemas.PAYLOAD_FIELDS`."""
    return set(index_mapping()["properties"]) - set(METADATA_FIELDS)


def document_id(dataset_id: str, reference_pk: str) -> str:
    return f"{dataset_id}:{reference_pk}"


def to_document(
    payload: schemas.BiographicPayload,
    business_area: str,
    program_code: str,
    dataset_id: str,
    status: str = "pending",
) -> dict[str, Any]:
    document: dict[str, Any] = {
        "reference_pk": payload.reference_pk,
        "dataset_id": dataset_id,
        "business_area": business_area,
        "program_code": program_code,
        "status": status,
    }
    for field in schemas.PAYLOAD_FIELDS:
        document[field] = getattr(payload, field)
    return document
