# HOPE's Existing Population

When a business area moves from HOPE to Country Workspace, its people registered in HOPE must stay part of the population that new registrations are checked against. They were never sent to the engine as sets, so HOPE exports them straight into Elasticsearch, into an index of its own for each program. The engine searches that index alongside the program's own, and applies [HOPE's changes](hope-changes.md) to it, but never creates, rebuilds or deletes it.

| | The program's index | The program's HOPE index |
|---|---|---|
| Name | `{prefix}biographic_{group_id}` | `{prefix}hope_biographic_{business_area}.{program_code}` |
| Created by | the engine | HOPE, from the engine's index template |
| Holds | sets sent through the API | people HOPE exported |
| Restored by | **Rebuild index**, from Postgres | HOPE exporting again |
| Deleted by | the engine | HOPE only |

`{prefix}` is the engine's `ELASTICSEARCH_PREFIX`; HOPE must use the same one. `business_area` is the business area slug and `program_code` the program code, both lowercased, as in the [REST API](index.md#addressing-a-program). A slug or a code cannot contain `.`, so two programs never share a name.

## The index template

The scores are only comparable if HOPE's index has exactly the engine's similarity script, analyzers, synonyms and mapping. HOPE does not copy them: the engine installs an index template, `{prefix}hope_biographic`, for the pattern `{prefix}hope_biographic_*`, and Elasticsearch applies it to any index HOPE creates with that name. The engine's `upgrade` installs it on every deploy (see [Deployment](../admin/deployment.md#the-hope-population-template)).

The template also sets:

- **`dynamic: strict`**: a document with a field the mapping lacks is refused, so a field renamed on one side fails HOPE's write instead of being added and never read;
- **`_meta: {"owner": "hope", "contract": 1}`**: proof that the index was built from the template, and from which version of it. The engine raises `contract` whenever its settings or mapping change; an index built from an older template is then refused until HOPE exports again.

## Exporting

For each program:

1. Read the template, `GET _index_template/{prefix}hope_biographic`. Stop if it is missing, or if its `_meta.contract` is not the one the export writes for: nothing has been created yet.
2. Create the index with no body: `PUT {prefix}hope_biographic_{business_area}.{program_code}`.
3. Read the new index's mapping and check its `_meta`. Another template with a higher priority could have won. If `_meta` is wrong, delete the index, which is still empty, and stop: without the template Elasticsearch gives it default scoring and analyzers, every search would run without an error and score wrongly, and analyzers cannot be changed on an existing index.
4. Bulk-write one document per person, then refresh the index.

### Documents

`_id` is the person's `reference_pk`, so exporting again overwrites a person instead of adding a second document.

| Field | Value |
|-------|-------|
| `reference_pk` | the individual's `country_workspace_id`, see below |
| `dataset_id` | `"hope"` |
| `status` | `"approved"` |
| `business_area`, `program_code` | the program, lowercased |
| `given_name`, `family_name`, `full_name`, `middle_name` | as HOPE stores them |
| `birth_date` | ISO date, `1990-05-15` |
| `phone_no`, `phone_no_alternative` | `str()` of HOPE's phone field: E164 when valid, otherwise as typed; empty as `""` |
| `sex`, `relationship` | HOPE's values, such as `FEMALE` and `HEAD` |

```json
{
  "reference_pk": "6a1f0e2c-3b9d-4c4e-8f57-2b1d9a0c7e15",
  "dataset_id": "hope",
  "status": "approved",
  "business_area": "afghanistan",
  "program_code": "abc1",
  "given_name": "Maria",
  "family_name": "Gonzales",
  "full_name": "Maria Gonzales",
  "middle_name": "",
  "birth_date": "1990-05-15",
  "phone_no": "+93701234567",
  "phone_no_alternative": "",
  "sex": "FEMALE",
  "relationship": "HEAD"
}
```

### `reference_pk`

A finding names the matched person by `reference_pk`, and HOPE resolves it through `country_workspace_id`, as it does for people Country Workspace registered. So every exported person carries one:

- an individual registered in HOPE has none, and HOPE gives them a generated one, a random UUID, before the export. Country Workspace ids are integers, so a UUID can never equal one;
- withdrawn individuals are exported too, and get one like anyone else;
- the id never changes once given: findings and [HOPE's changes](hope-changes.md) refer to the person by it;
- a population copied into a new program loses its `country_workspace_id` in HOPE, so it needs new ones, and an export for the new program.

### Phones

Phones are compared character for character. The engine writes every phone it receives the way HOPE's phone field writes it, so `+93 70 123 4567` from Country Workspace and `+93701234567` exported by HOPE are the same string. The export writes HOPE's own value; nothing needs converting.

## What the engine does with it

- **Searching.** Before each run the engine looks the HOPE index up. When there is one, every search of the run covers it too, and its people come back as `population` findings, the same as approved sets. Both indexes score with the same similarity script, which ignores how rare a term is, so a score means the same in either.
- **Checking.** An index whose `_meta` or key fields are wrong fails the run before anything changes: *"HOPE population index … has _meta …. HOPE has to export the population again."*
- **Logging.** Each run's log records `hope_population`: the number of people in the HOPE index, or `null` when there is none. `null` is also what a lost index looks like; only HOPE can restore it, by exporting again.
- **Changes.** [HOPE's changes](hope-changes.md) to exported people are applied to the documents already there, whether or not the program has been registered in the engine yet.

## Exporting again

Overwriting by `_id` updates everyone exported before, but never removes a person dropped from HOPE since. For a full refresh without a gap, export into a new index, such as `{name}-20261211`, then move an alias with the program's index name to it in one request and delete the old index. The engine reads the index through the alias.

## Cutover

For each business area:

1. The engine is deployed, with its template installed.
2. HOPE gives generated `country_workspace_id`s to the individuals without one.
3. The business area switches to Country Workspace only, and HOPE starts publishing [changes](hope-changes.md) for it.
4. HOPE exports.
5. HOPE exports again the individuals changed since step 4 started: a change made while a person's chunk was being copied may have been overwritten by the older copy.
6. Only then does Country Workspace send sets for the business area. A set processed earlier is processed again.

## Access

HOPE needs network access to the engine's Elasticsearch, with a user allowed to create, write and delete indexes matching `{prefix}hope_biographic_*`, and nothing else. The engine's user needs read and write on them, and `manage_index_templates` to install the template.
