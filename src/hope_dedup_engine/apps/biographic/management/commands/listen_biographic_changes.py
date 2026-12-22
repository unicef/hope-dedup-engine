from typing import Any, Final

from django.core.management import BaseCommand, CommandError
from streaming.backends import RabbitMQBackend, get_backend

from hope_dedup_engine.apps.biographic.stream import QUEUE, handle_event

# One unacknowledged message at a time. django-streaming's own `stream listen`
# sets no limit, so after an outage the broker would push the whole backlog into
# this process's memory while it works through the first message.
PREFETCH_COUNT: Final[int] = 1


class Command(BaseCommand):
    help = (
        "Apply the changes HOPE publishes about approved people to the biographic index. "
        "Run exactly one, after `stream configure --queues`: a second one could apply "
        "two changes to the same person out of order."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        backend = get_backend()
        if not isinstance(backend, RabbitMQBackend):
            raise CommandError("STREAMING_BROKER_URL is not a rabbit:// URL.")
        backend.connect(raise_if_error=True)
        if backend.channel is None:
            raise CommandError("Could not open a channel to RabbitMQ.")
        backend.channel.basic_qos(prefetch_count=PREFETCH_COUNT)
        self.stdout.write(f"Listening on {backend.get_real_queue_name(QUEUE)} at {backend.host}:{backend.port}")
        try:
            backend.listen(handle_event, queues=[QUEUE])
        except KeyboardInterrupt:
            self.stdout.write("Stopped.")
        finally:
            backend.disconnect()
