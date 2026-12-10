from hope_dedup_engine.config import env

STREAMING_BROKER_URL = env("STREAMING_BROKER_URL")

# django-streaming only knows `rabbit://`; an `amqp://` URL means the same broker.
if STREAMING_BROKER_URL.startswith("amqp://"):
    STREAMING_BROKER_URL = STREAMING_BROKER_URL.replace("amqp://", "rabbit://", 1)

STREAMING = {
    "BROKER_URL": STREAMING_BROKER_URL,
    # Part of every queue name (`hope-dedup-engine:biographic_changes`), so it must not
    # change between deployments, or the queue HOPE fills is left behind.
    "CLIENT_NAME": "hope-dedup-engine",
    "MANAGER_CLASS": "streaming.manager.ChangeManager",
    "LISTEN_CALLBACK": "hope_dedup_engine.apps.biographic.stream.handle_event",
    "QUEUES": {
        "biographic_changes": {
            "binding_keys": ["hde.biographic.individuals"],
        },
    },
}
