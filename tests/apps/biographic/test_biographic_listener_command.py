"""`django-admin listen_biographic_changes`."""

from unittest.mock import MagicMock

import pytest
from django.core.management import CommandError, call_command
from streaming.backends import RabbitMQBackend

from hope_dedup_engine.apps.biographic.management.commands import listen_biographic_changes as command
from hope_dedup_engine.apps.biographic.stream import QUEUE, handle_event


@pytest.fixture
def backend(mocker) -> MagicMock:
    fake = MagicMock(spec=RabbitMQBackend)
    fake.channel = MagicMock()
    fake.host, fake.port = "rabbitmq", 5672
    fake.get_real_queue_name.return_value = f"hope-dedup-engine:{QUEUE}"
    mocker.patch.object(command, "get_backend", return_value=fake)
    return fake


def test_listens_one_message_at_a_time(backend):
    call_command("listen_biographic_changes")

    backend.connect.assert_called_once_with(raise_if_error=True)
    backend.channel.basic_qos.assert_called_once_with(prefetch_count=1)
    backend.listen.assert_called_once_with(handle_event, queues=[QUEUE])
    backend.disconnect.assert_called_once()


def test_disconnects_when_stopped(backend):
    backend.listen.side_effect = KeyboardInterrupt

    call_command("listen_biographic_changes")

    backend.disconnect.assert_called_once()


def test_refuses_a_broker_that_is_not_rabbitmq(mocker):
    mocker.patch.object(command, "get_backend", return_value=MagicMock())

    with pytest.raises(CommandError, match="rabbit://"):
        call_command("listen_biographic_changes")


def test_refuses_to_listen_without_a_channel(backend):
    backend.channel = None

    with pytest.raises(CommandError, match="channel"):
        call_command("listen_biographic_changes")
