"""The interface the biographic service calls, and the search library implements.

A `Protocol` rather than a base class: `ElasticsearchBiographicSearch` satisfies it
structurally, without inheriting, and so does any in-memory fake the service wants
to test against. It lives here, above both, so that annotating a service attribute
does not drag the Elasticsearch adapter into the import graph.

Stable: changing anything here needs the agreement of every assignee on the
biographic deduplication issues, because both sides of the split depend on it.
`index_exists` was added after the first version, so the service can tell a
program that was never indexed from one whose index was lost. It raises when the
index is there but its mapping cannot be used, rather than answering either way.
`update_approved` and `delete_approved` were added for the changes HOPE sends
about approved people (`services.changes`); they address a person by
`reference_pk` across sets.

HOPE's existing population was added last, all of it optional for an
implementation that has none: `hope_population` finds a program's HOPE index and
checks it, `search` and `search_many` take `hope_program` to search it too, and
`update_hope_population` and `delete_hope_population` apply HOPE's changes there.
That index is HOPE's: it is addressed by program, not group, and nothing here
creates, rebuilds or deletes it.

Settled with the interface:

* a ``BiographicGroup`` is one business area plus one program. It owns the config,
  the processing lock, and maps 1:1 onto an Elasticsearch index
* ``BiographicRecord`` stores the scoreable fields as a single JSON ``payload``;
  ``PAYLOAD_FIELDS`` is the only place that list exists
* index name: ``biographic_{group_id}``; a deleted group and its replacement have separate indices.
  HOPE's population of a program: ``hope_biographic_{business_area}.{program_code}``
* Elasticsearch document id: ``{dataset_id}:{reference_pk}``; ``dataset_id`` is the set's
  UUID as a string, mapped as a keyword
* status values: ``pending`` / ``approved`` / ``rejected``. ``index_records`` writes
  ``pending`` unless told otherwise; a rebuild passes ``approved`` for approved sets
* one search covers both sides at once: the rest of the caller's dataset, still
  pending, plus the approved population. Each hit says which it was, so
  within-batch duplicates are a filter on the result, not a second search
* classification lives in the service, not in the search library. The library
  returns scored hits and has no opinion on what a duplicate is
* ``search_many`` is ``search`` over a list, with identical hits per payload. It
  exists because one round trip per record dominated the run time of a large
  set; the service always uses it, ``search`` stays for single lookups and tests
"""

from collections.abc import Collection
from typing import Protocol

from hope_dedup_engine.apps.biographic.schemas import BiographicPayload, Hit, ProgramKey


class BiographicSearch(Protocol):
    def index_exists(self, group_id: int) -> bool: ...

    def ensure_index(self, group_id: int) -> str: ...

    def index_records(  # noqa: PLR0913, PLR0917 - group identity and document metadata
        self,
        group_id: int,
        business_area: str,
        program_code: str,
        dataset_id: str,
        records: list[BiographicPayload],
        status: str = "pending",
    ) -> int: ...

    def refresh(self, group_id: int) -> None: ...

    def search(  # noqa: PLR0913, PLR0917 - the search, plus the HOPE population
        self,
        group_id: int,
        payload: BiographicPayload,
        min_score: float,
        dataset_id: str,
        size: int = 100,
        hope_program: ProgramKey | None = None,
    ) -> list[Hit]: ...

    def search_many(  # noqa: PLR0913, PLR0917 - the search, plus the HOPE population
        self,
        group_id: int,
        payloads: list[BiographicPayload],
        min_score: float,
        dataset_id: str,
        size: int = 100,
        hope_program: ProgramKey | None = None,
    ) -> list[list[Hit]]: ...

    def set_status(self, group_id: int, dataset_id: str, status: str) -> int: ...

    def update_approved(self, group_id: int, payloads: list[BiographicPayload]) -> int: ...

    def delete_approved(self, group_id: int, reference_pks: list[str], dataset_ids: Collection[str] = ()) -> int: ...

    def delete_by_status(self, status: str) -> dict[str, int]: ...

    def hope_population(self, program: ProgramKey) -> int | None: ...

    def update_hope_population(self, program: ProgramKey, payloads: list[BiographicPayload]) -> int: ...

    def delete_hope_population(self, program: ProgramKey, reference_pks: list[str]) -> int: ...
