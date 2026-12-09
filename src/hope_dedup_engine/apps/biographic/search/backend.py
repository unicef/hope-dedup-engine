"""Implementation of the `BiographicSearch` protocol.

The whole public surface of this library. It indexes records, searches them with
HOPE's scoring, and maintains their lifecycle status. It has no opinion on what a
duplicate is: it returns scored hits, and the service classifies them.
"""

from collections.abc import Collection
from typing import Any

from elasticsearch import BadRequestError, Elasticsearch
from elasticsearch.helpers import bulk

from hope_dedup_engine.apps.biographic import schemas
from hope_dedup_engine.apps.biographic.search import client, index, query

INDEX_EXISTS_ERROR = "resource_already_exists_exception"

SET_STATUS_SCRIPT = "ctx._source.status = params.status"

# Overwrites the scoreable fields of each matched document with the person's new
# values, keyed by reference_pk. Every field is sent, missing ones as null, so a
# field HOPE cleared is cleared here too. Metadata is never touched.
REPLACE_FIELDS_SCRIPT = (
    "def person = params.people[ctx._source.reference_pk];"
    "if (person == null) { ctx.op = 'noop'; return; }"
    "for (entry in person.entrySet()) { ctx._source[entry.getKey()] = entry.getValue(); }"
)

APPROVED_STATUS = "approved"

# Searches per msearch request. Each one is a full HOPE query, so the body is
# large; 200 keeps a request well under a megabyte while cutting the round trips
# for a 10k set from 10k to 50.
MSEARCH_CHUNK_SIZE = 200

# Consistent scoring across shards. We use one shard, so this is belt and braces,
# but HOPE sets it and parity is the goal.
SEARCH_TYPE = "dfs_query_then_fetch"


class SearchItemError(RuntimeError):
    """One search inside an msearch request failed.

    Elasticsearch answers an msearch with HTTP 200 even when individual searches
    fail, reporting each failure in its slot. Left unchecked, that slot would
    read as "no duplicates", so it is raised instead.
    """

    def __init__(self, position: int, error: dict[str, Any]) -> None:
        super().__init__(f"Search {position} failed: {error.get('type')}: {error.get('reason')}")
        self.position = position
        self.error = error


class IndexMappingError(RuntimeError):
    """An index exists but was created with a mapping this library can no longer use.

    Elasticsearch cannot change a field's type in place, so the index has to be
    deleted and created again. Left to the queries, it would fail with an opaque
    parsing error on the first document or search.
    """

    def __init__(self, name: str, field: str, found: str | None, expected: str) -> None:
        # Short enough for `BiographicSet.error`, where the failed run reports it.
        super().__init__(
            f"Index {name} maps `{field}` as {found or 'nothing'}, not {expected}. Delete it and rebuild it "
            "from the admin; HOPE has to send again the documents it put there."
        )
        self.name = name


class ElasticsearchBiographicSearch:
    def __init__(self, es_client: Elasticsearch | None = None) -> None:
        self._client = es_client

    @property
    def client(self) -> Elasticsearch:
        if self._client is None:
            self._client = client.get_client()
        return self._client

    def index_exists(self, group_id: int) -> bool:
        """Whether the index for one biographic group is there.

        An index that is there but cannot be used raises `IndexMappingError`, so
        every run fails up front with what to do, before anything is written.
        """
        name = index.index_name(group_id)
        if not self.client.indices.exists(index=name):
            return False
        self._check_mapping(name)
        return True

    def _check_mapping(self, name: str) -> None:
        response = self.client.indices.get_mapping(index=name)
        properties = next(iter(response.values()))["mappings"].get("properties", {})
        for field in index.KEY_FIELDS:
            expected = index.index_mapping()["properties"][field]["type"]
            found = properties.get(field, {}).get("type")
            if found != expected:
                raise IndexMappingError(name, field, found, expected)

    def ensure_index(self, group_id: int) -> str:
        """Create the index for one biographic group if it is not there yet."""
        name = index.index_name(group_id)
        if self.index_exists(group_id):
            return name

        client.verify_phonetic_plugin(self.client)
        try:
            self.client.indices.create(
                index=name,
                settings=index.index_settings(),
                mappings=index.index_mapping(),
            )
        except BadRequestError as error:
            # Another worker won the race. The index is there, which is all the
            # caller asked for.
            if error.error != INDEX_EXISTS_ERROR:
                raise
        return name

    def index_records(  # noqa: PLR0913, PLR0917 - group identity and document metadata
        self,
        group_id: int,
        business_area: str,
        program_code: str,
        dataset_id: str,
        records: list[schemas.BiographicPayload],
        status: str = "pending",
    ) -> int:
        """Bulk index a dataset's records with `status`. Returns the number indexed.

        Document ids are `{dataset_id}:{reference_pk}`, so indexing a record again
        overwrites its document instead of adding a second one.
        """
        if not records:
            return 0

        name = index.index_name(group_id)
        actions = [
            {
                "_index": name,
                "_id": index.document_id(dataset_id, record.reference_pk),
                "_source": index.to_document(record, business_area, program_code, dataset_id, status),
            }
            for record in records
        ]
        indexed, _ = bulk(self.client, actions, chunk_size=client.BULK_CHUNK_SIZE)
        return indexed

    def refresh(self, group_id: int) -> None:
        """Make newly indexed documents searchable. HOPE's `ensure_index_ready`."""
        self.client.indices.refresh(index=index.index_name(group_id))

    def search(
        self,
        group_id: int,
        payload: schemas.BiographicPayload,
        min_score: float,
        dataset_id: str,
        size: int = 100,
    ) -> list[schemas.Hit]:
        """Return scored matches for one record, best first.

        One search spans the caller's pending dataset and the approved
        population; each hit says which side it came from.
        """
        body = query.build_query(payload, min_score=min_score, dataset_id=dataset_id, size=size)
        response = self.client.search(
            index=index.index_name(group_id),
            query=body["query"],
            size=body["size"],
            min_score=body["min_score"],
            search_type=SEARCH_TYPE,
        )
        return [self._to_hit(hit) for hit in response["hits"]["hits"]]

    def search_many(
        self,
        group_id: int,
        payloads: list[schemas.BiographicPayload],
        min_score: float,
        dataset_id: str,
        size: int = 100,
    ) -> list[list[schemas.Hit]]:
        """Return `search` results for every payload, in input order.

        Batched through `_msearch` in chunks of `MSEARCH_CHUNK_SIZE`. Each search
        is built exactly as `search` builds it, so the hits are identical; only
        the number of round trips changes.
        """
        name = index.index_name(group_id)
        results: list[list[schemas.Hit]] = []
        for start in range(0, len(payloads), MSEARCH_CHUNK_SIZE):
            searches: list[dict[str, Any]] = []
            for payload in payloads[start : start + MSEARCH_CHUNK_SIZE]:
                body = query.build_query(payload, min_score=min_score, dataset_id=dataset_id, size=size)
                searches.append({"index": name, "search_type": SEARCH_TYPE})
                searches.append(body)
            response = self.client.msearch(searches=searches)
            for offset, item in enumerate(response["responses"]):
                if "error" in item:
                    raise SearchItemError(start + offset, item["error"])
                results.append([self._to_hit(hit) for hit in item["hits"]["hits"]])
        return results

    def set_status(self, group_id: int, dataset_id: str, status: str) -> int:
        """Move one dataset's documents to `status`. Returns the number updated."""
        response = self.client.update_by_query(
            index=index.index_name(group_id),
            query={"term": {"dataset_id": dataset_id}},
            script={
                "source": SET_STATUS_SCRIPT,
                "lang": "painless",
                "params": {"status": status},
            },
            conflicts="proceed",
            refresh=True,
        )
        return int(response["updated"])

    def update_approved(self, group_id: int, payloads: list[schemas.BiographicPayload]) -> int:
        """Replace the scoreable fields of the approved documents of these people. Returns the number updated.

        A person is found by `reference_pk`, whichever set put them in the index,
        so people migrated from HOPE, who have no set here, are updated too. A
        version conflict is raised, not skipped: the caller retries, and the
        newer write is never lost.
        """
        if not payloads:
            return 0
        people = {
            payload.reference_pk: {field: getattr(payload, field) for field in schemas.PAYLOAD_FIELDS}
            for payload in payloads
        }
        response = self.client.update_by_query(
            index=index.index_name(group_id),
            query=self._approved_people(list(people)),
            script={"source": REPLACE_FIELDS_SCRIPT, "lang": "painless", "params": {"people": people}},
            refresh=True,
        )
        return int(response["updated"])

    def delete_approved(self, group_id: int, reference_pks: list[str], dataset_ids: Collection[str] = ()) -> int:
        """Delete these people from the population. Returns the number deleted.

        Their approved documents go, and so do their documents in `dataset_ids`:
        sets already approved in Postgres whose documents may still say pending,
        because the task that mirrors the decision has not run yet. Left there,
        that task would mark them approved and bring the people back. Pending
        documents of a set still in review are left alone: they belong to that
        review, not to the population.
        """
        if not reference_pks:
            return 0
        response = self.client.delete_by_query(
            index=index.index_name(group_id),
            query=self._approved_people(reference_pks, dataset_ids),
            refresh=True,
        )
        return int(response["deleted"])

    @staticmethod
    def _approved_people(reference_pks: list[str], dataset_ids: Collection[str] = ()) -> dict[str, Any]:
        population: list[dict[str, Any]] = [{"term": {"status": APPROVED_STATUS}}]
        if dataset_ids:
            population.append({"terms": {"dataset_id": sorted(dataset_ids)}})
        return {
            "bool": {
                "filter": [
                    {"terms": {"reference_pk": reference_pks}},
                    {"bool": {"should": population, "minimum_should_match": 1}},
                ]
            }
        }

    def delete_by_status(self, status: str) -> dict[str, int]:
        """Delete documents with `status` from every biographic index.

        Returns the deleted count per index. Documents in any other status are
        never touched. Cleanup runs across a wildcard because an explicit index
        list would mean enumerating groups, and this library does not import
        models.
        """
        deleted: dict[str, int] = {}
        for name in client.find_indices(self.client, index.index_pattern()):
            response = self.client.delete_by_query(
                index=name,
                query={"term": {"status": status}},
                conflicts="proceed",
                refresh=True,
            )
            deleted[name] = int(response["deleted"])
        return deleted

    @staticmethod
    def _to_hit(hit: dict[str, Any]) -> schemas.Hit:
        source = hit["_source"]
        return schemas.Hit(
            reference_pk=source["reference_pk"],
            score=hit["_score"],
            dataset_id=str(source["dataset_id"]),
            status=source["status"],
            full_name=source.get("full_name"),
            birth_date=source.get("birth_date"),
        )
