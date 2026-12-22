from collections.abc import Callable
from urllib.parse import urlencode
from datetime import timedelta

import pytest
from rest_framework import status
from rest_framework.reverse import reverse
from rest_framework.test import APIClient

from api.api_const import FINDINGS_VIEW, LEGACY_FINDINGS_VIEW
from hope_dedup_engine.apps.api.models import DeduplicationSet
from hope_dedup_engine.apps.api.models.deduplication import Finding

UPDATED_AFTER = "updated_after"
UPDATED_BEFORE = "updated_before"


@pytest.fixture
def deduplicated_set(
    request: pytest.FixtureRequest,
    deduplication_set: DeduplicationSet,
) -> DeduplicationSet:
    deduplication_set.state = getattr(
        request,
        "param",
        DeduplicationSet.State.DEDUPLICATED,
    )
    deduplication_set.save(update_fields=["state"])
    return deduplication_set


@pytest.fixture(params=[FINDINGS_VIEW, LEGACY_FINDINGS_VIEW])
def findings_url(request: pytest.FixtureRequest) -> Callable[[str], str]:
    """Both paths serve the findings: HOPE moves to `biometric_findings/`, deployed HOPE calls `findings/`."""

    def url(deduplication_set_pk: str) -> str:
        return reverse(request.param, kwargs={"deduplication_set_pk": deduplication_set_pk})

    return url


@pytest.mark.parametrize(
    "deduplicated_set",
    [
        DeduplicationSet.State.DEDUPLICATED,
        DeduplicationSet.State.APPROVED,
    ],
    indirect=True,
)
def test_can_list_duplicates(
    api_client: APIClient, findings_url: Callable[[str], str], deduplicated_set: DeduplicationSet, finding: Finding
) -> None:
    response = api_client.get(findings_url(deduplicated_set.pk))
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert len(data.get("results")) == 1
    assert "config" in data["results"][0]


def test_findings_only_visible_when_deduplicated_or_approved(
    api_client: APIClient, findings_url: Callable[[str], str], deduplication_set: DeduplicationSet, finding: Finding
) -> None:
    response = api_client.get(findings_url(deduplication_set.pk))
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert len(data.get("results")) == 0


@pytest.fixture
def datetime_filter(request: pytest.FixtureRequest, finding: Finding) -> dict[str, str]:
    """`updated_after` or `updated_before`, some hours from when the finding was last updated."""
    filter_param, delta_hours = request.param
    return {filter_param: (finding.updated_at + timedelta(hours=delta_hours)).isoformat()}


@pytest.mark.parametrize(
    ("datetime_filter", "expected"),
    [
        ((UPDATED_AFTER, -1), 1),
        ((UPDATED_AFTER, 1), 0),
        ((UPDATED_BEFORE, 1), 1),
        ((UPDATED_BEFORE, -1), 0),
    ],
    indirect=["datetime_filter"],
)
def test_filter_by_datetime(
    api_client: APIClient,
    findings_url: Callable[[str], str],
    deduplicated_set: DeduplicationSet,
    datetime_filter: dict[str, str],
    expected: int,
) -> None:
    url = f"{findings_url(deduplicated_set.pk)}?" + urlencode(datetime_filter)
    response = api_client.get(url)
    assert response.status_code == status.HTTP_200_OK
    assert len(response.json().get("results")) == expected


def test_filter_by_date_range(
    api_client: APIClient,
    findings_url: Callable[[str], str],
    deduplicated_set: DeduplicationSet,
    finding: Finding,
) -> None:
    params = {
        UPDATED_AFTER: (finding.updated_at - timedelta(hours=1)).isoformat(),
        UPDATED_BEFORE: (finding.updated_at + timedelta(hours=1)).isoformat(),
    }
    url = f"{findings_url(deduplicated_set.pk)}?" + urlencode(params)
    response = api_client.get(url)
    assert response.status_code == status.HTTP_200_OK
    assert len(response.json().get("results")) == 1


def test_invalid_datetime_returns_400(
    api_client: APIClient, findings_url: Callable[[str], str], deduplicated_set: DeduplicationSet
) -> None:
    query = urlencode({UPDATED_AFTER: "invalid"})
    url = f"{findings_url(deduplicated_set.pk)}?{query}"
    response = api_client.get(url)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert UPDATED_AFTER in response.json()


def test_findings_from_deleted_group_are_not_visible(
    api_client: APIClient,
    findings_url: Callable[[str], str],
    deduplicated_set: DeduplicationSet,
    finding: Finding,
) -> None:
    deduplicated_set.group.deleted = True
    deduplicated_set.group.save(update_fields=["deleted"])

    response = api_client.get(findings_url(deduplicated_set.pk))

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["results"] == []
