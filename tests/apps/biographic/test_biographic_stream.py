"""The RabbitMQ listener's callback: `biographic.stream`."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from django.db import OperationalError
from elasticsearch import ConnectionError as SearchConnectionError
from pika.exceptions import StreamLostError
from streaming.utils import make_event
from testutils.biographic import FakeBiographicSearch
from testutils.factories.biographic import BiographicGroupFactory, BiographicRecordFactory, BiographicSetFactory

from hope_dedup_engine.apps.biographic import stream
from hope_dedup_engine.apps.biographic.models import BiographicRecord, BiographicSet
from hope_dedup_engine.apps.biographic.services import changes

pytestmark = pytest.mark.django_db

NEW_PAYLOAD = {"full_name": "Maria Gonzales", "family_name": "Gonzales"}


def body(payload: Any) -> bytes:
    return make_event(payload).marshall()


@pytest.fixture
def message() -> dict[str, Any]:
    return {
        "business_area": "afg",
        "program_code": "prog1",
        "items": [{"op": "upsert", "reference_pk": "p1", "version": 1, "payload": NEW_PAYLOAD}],
    }


@pytest.fixture
def record() -> BiographicRecord:
    group = BiographicGroupFactory(business_area="afg", program_code="prog1")
    return BiographicRecordFactory(
        dataset=BiographicSetFactory(group=group, state=BiographicSet.State.APPROVED), reference_pk="p1"
    )


@pytest.fixture
def search(mocker) -> FakeBiographicSearch:
    fake = FakeBiographicSearch()
    mocker.patch.object(stream, "get_search", return_value=fake)
    return fake


# Waits a test allows before failing it, rather than retrying forever.
MAX_WAITS = 20


@pytest.fixture(autouse=True)
def keep_test_connection(mocker) -> None:
    """The callback closes stale connections; in a test that would end the test's transaction."""
    mocker.patch.object(stream, "close_old_connections")


@pytest.fixture
def channel() -> MagicMock:
    channel = MagicMock()
    channel.connection.sleep.side_effect = [None] * MAX_WAITS + [AssertionError("still retrying")]
    return channel


@pytest.fixture
def sentry(mocker) -> MagicMock:
    return mocker.patch.object(stream.sentry_sdk, "capture_exception")


@pytest.fixture
def deliver(channel):
    """Hand a body to the callback the way django-streaming does."""

    def _deliver(payload: bytes, routing_key: str = stream.ROUTING_KEY) -> bool:
        method = SimpleNamespace(routing_key=routing_key, delivery_tag=1)
        return stream.handle_event(stream.QUEUE, channel, method, MagicMock(), payload)

    return _deliver


@pytest.fixture
def apply_mock(mocker) -> MagicMock:
    return mocker.patch.object(stream.changes, "apply", return_value=changes.ApplyResult(received=1))


def test_a_message_is_applied_then_acknowledged(deliver, message, record, search):
    assert deliver(body(message)) is True

    record.refresh_from_db()
    assert record.payload == NEW_PAYLOAD


def test_a_message_routed_elsewhere_is_acknowledged_untouched(deliver, message, apply_mock):
    assert deliver(body(message), routing_key="hcw.ocr.result") is True

    apply_mock.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [b"not json", b'{"payload": {}}', body({"program_code": "prog1"})],
    ids=["not-json", "not-an-event", "no-business-area"],
)
def test_a_message_that_can_never_be_applied_is_reported_and_acknowledged(deliver, payload, apply_mock, sentry):
    assert deliver(payload) is True

    apply_mock.assert_not_called()
    sentry.assert_called_once()


def test_invalid_items_are_logged_and_the_rest_applied(deliver, message, record, search, mocker):
    logger = mocker.patch.object(stream, "logger")
    message["items"].append({"op": "upsert", "reference_pk": "p2"})

    assert deliver(body(message)) is True

    record.refresh_from_db()
    assert record.payload == NEW_PAYLOAD
    logger.error.assert_called_once()


def test_an_unknown_program_is_logged(deliver, message, search, mocker):
    logger = mocker.patch.object(stream, "logger")

    assert deliver(body(message)) is True

    logger.warning.assert_called_once()


def test_heartbeats_are_answered_while_a_message_is_applied(deliver, message, record, channel):
    deliver(body(message))

    channel.connection.sleep.assert_called_with(0)


def test_a_failure_is_retried_until_the_message_is_applied(deliver, message, apply_mock, channel, sentry):
    apply_mock.side_effect = [
        SearchConnectionError("es down"),
        OperationalError("db down"),
        changes.ApplyResult(received=1),
    ]

    assert deliver(body(message)) is True

    assert apply_mock.call_count == 3
    assert [call.args[0] for call in channel.connection.sleep.call_args_list] == [2.0, 4.0]


def test_a_failure_goes_to_sentry_on_the_first_attempt_and_then_every_few(
    deliver, message, apply_mock, sentry, monkeypatch
):
    monkeypatch.setattr(stream, "REPORT_EVERY", 3)
    apply_mock.side_effect = [RuntimeError("bug")] * 6 + [changes.ApplyResult(received=1)]

    deliver(body(message))

    assert sentry.call_count == 3  # attempts 1, 3 and 6


@pytest.mark.parametrize(("attempt", "delay"), [(1, 2.0), (2, 4.0), (5, 32.0), (6, 60.0), (50, 60.0)])
def test_the_retry_delay_doubles_up_to_a_minute(attempt, delay):
    assert stream.retry_delay(attempt) == delay


def test_a_lost_connection_stops_the_listener_without_acknowledging(deliver, message, apply_mock, channel):
    """The broker delivers the unacknowledged message again once the listener is back."""
    apply_mock.side_effect = SearchConnectionError("es down")
    channel.connection.sleep.side_effect = StreamLostError("gone")

    with pytest.raises(StreamLostError):
        deliver(body(message))
