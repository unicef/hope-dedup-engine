# Changes to People in HOPE (RabbitMQ)

Once a set is approved, its people are the program's **population**: every later set is checked against them. When HOPE changes one of these people, the population has to follow. HOPE does not write to the biographic index. It publishes the change to RabbitMQ, and the engine applies it:

```
change in HOPE → message to RabbitMQ → stream-listener → Postgres, then Elasticsearch → acknowledged
```

This concerns everyone HOPE has merged, and the people it [exported](hope-population.md) for business areas that moved to Country Workspace. HOPE does not need to know whether a person's set is approved here yet: Country Workspace approves it in a separate task, which can run after HOPE's first change. The engine changes the person in the waiting set, and the approval then takes them as changed.

## What to send

Send a message when, for a merged or exported individual:

- one of the biographic fields changes: `given_name`, `family_name`, `full_name`, `middle_name`, `birth_date`, `phone_no`, `phone_no_alternative`, `sex`, `relationship`;
- the individual is deleted.

Changes to any other field need no message. Bulk edits and bulk deletions go in the same messages as single ones.

## Transport

It uses the same [django-streaming](https://pypi.org/project/django-streaming/) setup as Country Workspace:

| | |
|---|---|
| Exchange | `django-streaming-broadcast` (topic, durable), or the one named by `exchange=` in the broker URL |
| Routing key | `hde.biographic.individuals` |
| Queue | `hope-dedup-engine:biographic_changes`, durable, created by the engine's `stream-listener` on start |

Publish with persistent delivery, which django-streaming does. A message published before the queue exists goes to the exchange's unrouted queue, not to the engine, so the engine's `stream-listener` must have run once in an environment before HOPE starts publishing there.

django-streaming's `publish()` does not raise when it fails: it logs and returns `False`, and the message is gone. Check the result, and keep the change to send again until it returns `True`. Add `timeout=10` to the broker URL: the default, half a second, covers connecting too, and a connection that takes longer fails the publish.

!!! warning "Message expiry"
    django-streaming gives every published message an expiry, `MESSAGE_TTL` in the publisher's `STREAMING` settings, two days by default. A message still queued when it expires is dropped, and the change is lost. Set it on HOPE's side to longer than the longest outage the engine could have, for example 14 days.

## Message

The django-streaming event's `payload` is one program's changes:

```json
{
  "business_area": "afghanistan",
  "program_code": "abc1",
  "items": [
    {
      "op": "upsert",
      "reference_pk": "4fd5c3a2-…",
      "version": 1733740123456789,
      "payload": {
        "full_name": "Maria Gonzales",
        "given_name": "Maria",
        "family_name": "Gonzales",
        "birth_date": "1990-05-15",
        "sex": "FEMALE"
      }
    },
    {"op": "delete", "reference_pk": "9a1e…", "version": 1733740123999999}
  ]
}
```

| Field | Required | Meaning |
|-------|----------|---------|
| `business_area`, `program_code` | yes | The program, as in the [REST API](index.md#addressing-a-program); case does not matter. |
| `items` | yes, not empty | The changes. Up to 1,000 per message is recommended; a larger one is applied 1,000 at a time. |
| `items[].op` | yes | `upsert` for a changed person, `delete` for a deleted one. |
| `items[].reference_pk` | yes | The `reference_pk` the person was sent or [exported](hope-population.md#reference_pk) with: their `country_workspace_id`. |
| `items[].version` | recommended | A number that grows with every change to the person, such as HOPE's `Individual.version`. See [Ordering](#ordering). |
| `items[].payload` | for `upsert` | The person's **complete** biographic fields, as in [a record upload](workflow.md): `full_name` is required, other fields are optional, and keys outside the list are ignored. A field left out is cleared. The same length limits apply, and phones are written the same way. |

Send the whole payload, not the fields that changed: applying a change twice, or after an older one, then gives the right result.

## What the engine does

For each person, in one message:

- **upsert**: the person's record is updated in Postgres, then the document is updated in the index. A person HOPE exported is updated in the program's [HOPE index](hope-population.md), whether or not the program has been registered in the engine yet. A person with a record who was deleted earlier is restored; an exported person who was deleted is not, since nothing here holds them any more: HOPE's next export brings them back.
- **delete**: the person's document is removed from the index, and the record is kept, for its findings, marked **removed**. A rebuild of the index leaves removed people out. An exported person is removed from the HOPE index.

Both apply to a person's record in any set that is approved or can still be: `indexing`, `indexed`, `deduplicating`, `deduplicated`, `failed` and `approved`. `pending` sets were never scored, so HOPE cannot have merged their people, and `rejected` and `canceled` ones are discarded: their records are left alone.

Postgres is changed first, so a rebuild of the index never restores what HOPE changed. Findings that sets already have are not recomputed.

The message is acknowledged only once all of it is applied. Until then it stays in the queue: if the listener stops, the broker hands the message over again, and applying it a second time does no harm.

Some cases are acknowledged without changing anything:

| Case | Result |
|------|--------|
| A program with neither a live group in the engine nor a HOPE index | Nothing to change. Logged as a warning. |
| A `reference_pk` with no record in those sets and not in the HOPE index | Nothing to change for that person. |
| An item that fails validation | Skipped and logged as an error, with the reason; the rest of the message is applied. |
| A message that is not JSON, or has no program or items | Dropped and reported to Sentry. |
| The program has no index, or one whose mapping is outdated | Postgres is changed; the index takes the change at its next rebuild. |
| The program's HOPE index was not built from this version's template | It is left alone and an error is logged; HOPE has to export again, which brings the change too. |

## Ordering

The engine applies one message at a time, in the order the queue holds them. HOPE may still publish from several workers, so an older change can arrive after a newer one. With `version`, the engine keeps the highest version applied per person and program and skips any change with a lower one; an equal version is applied again. Without `version`, the change that arrives last wins. The versions are kept per program, not per registration of it, so they survive a program deleted in the engine and registered again.

Within one message, the item with the highest version wins for each person, or the last one when there are no versions.

## Failures

If Postgres or Elasticsearch is unavailable, the listener keeps the message and tries again after 2 s, then 4 s, doubling up to once a minute, for as long as it takes. Messages behind it wait: changes are never applied out of order. The failure is reported to Sentry on the first attempt and every tenth one after.

RabbitMQ takes a delivery back if it is not acknowledged within its `consumer_timeout`, 30 minutes by default. In a longer outage the listener then stops, the message returns to the head of the queue, and the restarted listener goes on trying. Nothing is lost or reordered.
