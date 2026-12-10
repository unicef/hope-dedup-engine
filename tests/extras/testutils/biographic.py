from collections import defaultdict
from dataclasses import dataclass, field

from elasticsearch import NotFoundError

from hope_dedup_engine.apps.biographic.schemas import PAYLOAD_FIELDS, BiographicPayload, Hit, ProgramKey
from hope_dedup_engine.apps.biographic.search.backend import HopeIndexError
from hope_dedup_engine.apps.biographic.search.index import HOPE_DATASET_ID


def make_payload(reference_pk: str, **fields) -> BiographicPayload:
    """Build a payload, defaulting every scoreable field the caller does not set."""
    values: dict = dict.fromkeys(PAYLOAD_FIELDS)
    values.update(fields)
    return BiographicPayload(reference_pk=reference_pk, **values)


@dataclass
class FakeDocument:
    payload: BiographicPayload
    dataset_id: str
    status: str = "pending"


@dataclass
class FakeBiographicSearch:
    """In-memory `BiographicSearch` with HOPE's candidate rules and a trivial score.

    Two documents match when their `full_name` is equal, case-insensitively;
    the score is `match_score`. Exactly the filter `query.candidate_filter`
    applies: the caller's own pending dataset plus the approved population,
    never the record itself. Enough to test everything around the search
    without a cluster; the scoring itself is covered against a real one.
    """

    match_score: float = 10.0
    indexes: dict[str, dict[str, FakeDocument]] = field(default_factory=lambda: defaultdict(dict))
    # HOPE's population per program, as HOPE's export would leave it: approved, keyed by `reference_pk`.
    hope_indexes: dict[ProgramKey, dict[str, FakeDocument]] = field(default_factory=dict)
    # Programs whose HOPE index was not built from this version's template.
    unusable_hope_indexes: set[ProgramKey] = field(default_factory=set)
    calls: list[tuple] = field(default_factory=list)
    fail_on: str | None = None

    @staticmethod
    def index_name(group_id: int) -> str:
        return f"biographic_{group_id}"

    def _check(self, method: str) -> None:
        if self.fail_on == method:
            raise RuntimeError(f"{method} failed")

    def index_exists(self, group_id: int) -> bool:
        return self.index_name(group_id) in self.indexes

    def ensure_index(self, group_id: int) -> str:
        self._check("ensure_index")
        self.calls.append(("ensure_index", group_id))
        name = self.index_name(group_id)
        self.indexes[name]  # noqa: B018 - creates the index
        return name

    def index_records(self, group_id, business_area, program_code, dataset_id, records, status="pending"):  # noqa: PLR0913, PLR0917
        self._check("index_records")
        self.calls.append(("index_records", dataset_id, len(records)))
        dataset_id = str(dataset_id)  # a keyword in the real index: ids are compared as text
        docs = self.indexes[self.index_name(group_id)]
        for record in records:
            docs[f"{dataset_id}:{record.reference_pk}"] = FakeDocument(record, dataset_id, status)
        return len(records)

    def refresh(self, group_id):
        self.calls.append(("refresh",))

    def export_hope_population(self, program: ProgramKey, *payloads: BiographicPayload) -> None:
        """Do what HOPE's export does: put people in the program's HOPE index."""
        docs = self.hope_indexes.setdefault(ProgramKey(*program), {})
        for payload in payloads:
            docs[payload.reference_pk] = FakeDocument(payload, HOPE_DATASET_ID, "approved")

    def search(self, group_id, payload, min_score, dataset_id, size=100, hope_program=None):  # noqa: PLR0913, PLR0917
        docs = list(self.indexes[self.index_name(group_id)].values())
        if hope_program is not None:
            # A real search fails on a missing index it was told to search.
            docs.extend(self.hope_indexes[ProgramKey(*hope_program)].values())
        hits = []
        dataset_id = str(dataset_id)
        for doc in docs:
            if doc.payload.reference_pk == payload.reference_pk:
                continue
            own_pending = doc.dataset_id == dataset_id and doc.status == "pending"
            if not (own_pending or doc.status == "approved"):
                continue
            if (doc.payload.full_name or "").lower() != (payload.full_name or "").lower():
                continue
            if self.match_score < min_score:
                continue
            hits.append(
                Hit(
                    reference_pk=doc.payload.reference_pk,
                    score=self.match_score,
                    dataset_id=doc.dataset_id,
                    status=doc.status,
                    full_name=doc.payload.full_name,
                    birth_date=doc.payload.birth_date,
                )
            )
        return hits[:size]

    def search_many(self, group_id, payloads, min_score, dataset_id, size=100, hope_program=None):  # noqa: PLR0913, PLR0917
        self._check("search_many")
        self.calls.append(("search_many", dataset_id, len(payloads)))
        return [self.search(group_id, p, min_score, dataset_id, size, hope_program) for p in payloads]

    def set_status(self, group_id, dataset_id, status):
        self._check("set_status")
        self.calls.append(("set_status", dataset_id, status))
        name = self.index_name(group_id)
        if name not in self.indexes:
            raise NotFoundError("index_not_found_exception", None, None)  # type: ignore[arg-type]
        updated = 0
        for doc in self.indexes[name].values():
            if doc.dataset_id == str(dataset_id):
                doc.status = status
                updated += 1
        return updated

    def update_approved(self, group_id, payloads):
        self._check("update_approved")
        self.calls.append(("update_approved", len(payloads)))
        people = {payload.reference_pk: payload for payload in payloads}
        updated = 0
        for doc in self.indexes[self.index_name(group_id)].values():
            if doc.status == "approved" and doc.payload.reference_pk in people:
                doc.payload = people[doc.payload.reference_pk]
                updated += 1
        return updated

    def delete_approved(self, group_id, reference_pks, dataset_ids=()):
        self._check("delete_approved")
        self.calls.append(("delete_approved", len(reference_pks)))
        docs = self.indexes[self.index_name(group_id)]
        doomed = [
            key
            for key, doc in docs.items()
            if (doc.status == "approved" or doc.dataset_id in set(dataset_ids))
            and doc.payload.reference_pk in set(reference_pks)
        ]
        for key in doomed:
            del docs[key]
        return len(doomed)

    def delete_by_status(self, status):
        self.calls.append(("delete_by_status", status))
        deleted = {}
        for name, docs in self.indexes.items():
            doomed = [key for key, doc in docs.items() if doc.status == status]
            for key in doomed:
                del docs[key]
            deleted[name] = len(doomed)
        return deleted

    def hope_population(self, program):
        self._check("hope_population")
        program = ProgramKey(*program)
        if program not in self.hope_indexes:
            return None
        if program in self.unusable_hope_indexes:
            raise HopeIndexError(f"hope_biographic_{program.business_area}.{program.program_code}", "is unusable")
        return len(self.hope_indexes[program])

    def update_hope_population(self, program, payloads):
        self._check("update_hope_population")
        self.calls.append(("update_hope_population", len(payloads)))
        docs = self.hope_indexes[ProgramKey(*program)]
        updated = 0
        for payload in payloads:
            if payload.reference_pk in docs:
                docs[payload.reference_pk].payload = payload
                updated += 1
        return updated

    def delete_hope_population(self, program, reference_pks):
        self._check("delete_hope_population")
        self.calls.append(("delete_hope_population", len(reference_pks)))
        docs = self.hope_indexes[ProgramKey(*program)]
        doomed = [pk for pk in reference_pks if pk in docs]
        for pk in doomed:
            del docs[pk]
        return len(doomed)

    def documents(self, group_id: int) -> dict[str, FakeDocument]:
        return self.indexes[self.index_name(group_id)]

    def hope_documents(self, program: ProgramKey) -> dict[str, BiographicPayload]:
        return {pk: doc.payload for pk, doc in self.hope_indexes[ProgramKey(*program)].items()}
