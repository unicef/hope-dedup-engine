"""The RabbitMQ side of HOPE's changes to approved people.

django-streaming delivers each message to `handle_event` and acknowledges it once
the callback returns. The callback returns only when the message is applied, or
when it can never be: an outage of Postgres or Elasticsearch holds the message,
unacknowledged, until they are back.

django-streaming's own retry (`CallbackRetry`) is not used. It acknowledges the
message and publishes it again later, so a newer change to the same person could
be applied first, and after a few attempts it gives up on the message.
"""

import logging
from typing import Final

import sentry_sdk
from django.db import close_old_connections
from pika.adapters.blocking_connection import BlockingChannel  # noqa: TC002 - django-streaming reads the hints
from pika.spec import Basic, BasicProperties  # noqa: TC002 - django-streaming reads the hints
from streaming.event import Event

from hope_dedup_engine.apps.biographic.protocols import BiographicSearch
from hope_dedup_engine.apps.biographic.search.backend import ElasticsearchBiographicSearch
from hope_dedup_engine.apps.biographic.services import changes

logger = logging.getLogger(__name__)

ROUTING_KEY: Final[str] = "hde.biographic.individuals"
QUEUE: Final[str] = "biographic_changes"

# Seconds between attempts: doubled from the first, up to the last.
FIRST_RETRY_DELAY: Final[float] = 2.0
MAX_RETRY_DELAY: Final[float] = 60.0
# A failure goes to Sentry on the first attempt and then every this many, not on every retry.
REPORT_EVERY: Final[int] = 10


def get_search() -> BiographicSearch:
    """Return the search backend. Patched by tests."""
    return ElasticsearchBiographicSearch()


def retry_delay(attempt: int) -> float:
    return min(FIRST_RETRY_DELAY * 2 ** (attempt - 1), MAX_RETRY_DELAY)


def handle_event(
    queue_name: str,
    ch: BlockingChannel,
    method: Basic.Deliver,
    properties: BasicProperties,
    body: bytes,
) -> bool:
    """Apply one message of changes, retrying until it is applied. Returns True to have it acknowledged.

    A message that can never be applied (not JSON, no program) is reported and
    acknowledged, so it does not hold up the queue. Any other failure is retried
    with a growing delay. The wait, and the pause after every chunk of a large
    message, go through the connection, which keeps answering the broker's
    heartbeats; if the connection is lost anyway, the listener stops, and the
    broker delivers the message again to the next one.
    """
    if method.routing_key != ROUTING_KEY:
        logger.warning("Ignoring a message routed by %r on queue %s", method.routing_key, queue_name)
        return True

    try:
        event = Event.unmarshal(body)
        message = changes.parse(event.payload)
    # Not JSON, not an event, or not a valid envelope (`InvalidMessageError` is a `ValueError` too).
    except (ValueError, KeyError, TypeError):
        # The body holds names and birth dates: its size is logged, not its content.
        logger.exception("Dropping a biographic changes message that cannot be applied (%s bytes)", len(body))
        sentry_sdk.capture_exception()
        return True

    if message.rejected:
        logger.error(
            "Message %s: %s of its items are invalid and were skipped: %s",
            event.id,
            len(message.rejected),
            message.rejected,
        )

    attempt = 0
    while True:
        attempt += 1
        close_old_connections()
        try:
            result = changes.apply(message, get_search(), keep_alive=lambda: ch.connection.sleep(0))
        except Exception as error:  # noqa: BLE001 - any failure is retried; the message must not be lost
            delay = retry_delay(attempt)
            logger.warning(
                "Message %s could not be applied (attempt %s), retrying in %ss: %s", event.id, attempt, delay, error
            )
            if attempt == 1 or attempt % REPORT_EVERY == 0:
                sentry_sdk.capture_exception(error)
            ch.connection.sleep(delay)
        else:
            if not result.group_found and not result.hope_population_found:
                logger.warning(
                    "Message %s is for %s/%s, a program biographic dedup does not know: nothing to change.",
                    event.id,
                    message.business_area,
                    message.program_code,
                )
            logger.info("Message %s applied: %s", event.id, result.as_dict())
            return True
        finally:
            close_old_connections()
