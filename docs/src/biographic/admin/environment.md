# Environment Variables

Biographic deduplication adds four variables to the [main environment reference](../../admin/environment.md). All are optional at startup; `ELASTICSEARCH_HOST` is needed as soon as a biographic run starts, `STREAMING_BROKER_URL` by the `stream-listener`.

| Variable | Default | Description |
|----------|---------|-------------|
| `ELASTICSEARCH_HOST` | *(empty)* | URL of the biographic Elasticsearch cluster, e.g. `http://elasticsearch:9200`. Empty means biographic runs fail with "ELASTICSEARCH_HOST is not set". The development default is `http://localhost:9200`. |
| `ELASTICSEARCH_PREFIX` | *(empty)* | Prepended to every biographic index name so several environments can share one cluster, e.g. `staging_` gives `staging_biographic_17`, and `staging_hope_biographic_afg.prog1` for [HOPE's population](../integration/hope-population.md). HOPE's export must use the same prefix. The daily cleanup only touches indices with this deployment's prefix, and never HOPE's. |
| `ELASTICSEARCH_SYNONYMS_FILE` | *(empty)* | Path to the nickname synonyms file (one comma-separated group per line, e.g. `william,bill,billy`). Empty uses the copy bundled in the `biographic` app. |
| `STREAMING_BROKER_URL` | `console://` | RabbitMQ the `stream-listener` takes [HOPE's changes](../integration/hope-changes.md) from, e.g. `rabbit://user:password@rabbitmq:5672/?vhost=/&timeout=10`; without `timeout`, connecting and every wait on the broker are limited to half a second. Add `&exchange=<name>` if HOPE publishes to an exchange other than `django-streaming-broadcast`. `amqp://` is accepted. The development default is `rabbit://guest:guest@localhost:5672/?vhost=/&timeout=10`. |

!!! note "Synonyms are fixed per index"
    The synonyms are written into an index's settings when it is created. Changing the file affects only programs whose index is created afterwards, and it changes their scores: keep it identical to HOPE's to stay comparable.

Requests to the cluster time out after 30 seconds.

The variables also appear in the auto-generated [Settings reference](../../settings.md).
