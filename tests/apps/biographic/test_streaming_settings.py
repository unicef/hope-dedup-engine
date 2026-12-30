"""The `STREAMING` settings built from `STREAMING_BROKER_URL`."""

import runpy
from pathlib import Path
from typing import Any

import pytest

from hope_dedup_engine import config

FRAGMENT = Path(config.__file__).parent / "fragments" / "streaming.py"


@pytest.fixture
def streaming(broker_url, monkeypatch) -> dict[str, Any]:
    """Run the fragment on its own: the loaded settings were built from this environment's URL."""
    monkeypatch.setenv("STREAMING_BROKER_URL", broker_url)
    return runpy.run_path(str(FRAGMENT))["STREAMING"]


@pytest.mark.parametrize(
    ("broker_url", "expected"),
    [
        ("amqp://user:pw@rabbitmq:5672/?vhost=/&timeout=10", "rabbit://user:pw@rabbitmq:5672/?vhost=/&timeout=10"),
        ("rabbit://user:pw@rabbitmq:5672/?vhost=/", "rabbit://user:pw@rabbitmq:5672/?vhost=/"),
        ("console://", "console://"),
    ],
    ids=["amqp", "rabbit", "console"],
)
def test_an_amqp_url_is_rewritten_for_django_streaming(streaming, expected):
    assert streaming["BROKER_URL"] == expected
