import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Self

from constance import config as constance_cfg

from hope_dedup_engine.apps.biographic.limits import (
    MAX_DUPLICATE_SCORE,
    MAX_MAX_HITS,
    MIN_DUPLICATE_SCORE,
    MIN_MAX_HITS,
)
from hope_dedup_engine.apps.biographic.models import BiographicSet

CONSTANCE_PREFIX = "DEFAULT_BIOGRAPHIC_"


def _meta(*, kind: type, help_text: str, min_value: float, max_value: float) -> dict[str, Any]:
    return {"kind": kind, "help_text": help_text, "min_value": min_value, "max_value": max_value}


def _default(name: str) -> Any:
    return lambda: getattr(constance_cfg, f"{CONSTANCE_PREFIX}{name.upper()}")


@dataclass
class BiographicConfig:
    """Thresholds for one biographic run.

    Resolved per run as request override, then the group's settings, then the
    Constance default. The group's settings are a snapshot of Constance taken when
    the group was created, so Constance is only reached for a setting added since.

    HOPE also aborts a run when too many records have duplicates. That rule is
    deliberately not here: a run always ends deduplicated, and the client decides
    what the counts mean.
    """

    dataset_id: str | None = None

    duplicate_score: float = field(
        default_factory=_default("duplicate_score"),
        metadata=_meta(
            kind=float,
            min_value=MIN_DUPLICATE_SCORE,
            max_value=MAX_DUPLICATE_SCORE,
            help_text="Pairs scoring at or above this are duplicates. Also the Elasticsearch min_score.",
        ),
    )
    max_hits: int = field(
        default_factory=_default("max_hits"),
        metadata=_meta(
            kind=int,
            min_value=MIN_MAX_HITS,
            max_value=MAX_MAX_HITS,
            help_text="Maximum matches Elasticsearch returns per record.",
        ),
    )

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def setting_fields(cls) -> list[dataclasses.Field]:
        return [f for f in dataclasses.fields(cls) if f.metadata]

    @classmethod
    def for_set(cls, dataset: BiographicSet, overrides: Mapping[str, Any] | None = None) -> Self:
        group_settings = dataset.group.settings or {}
        overrides = overrides or {}
        kwargs: dict[str, Any] = {"dataset_id": str(dataset.pk)}
        for f in cls.setting_fields():
            if f.name in overrides:
                kwargs[f.name] = overrides[f.name]
            elif f.name in group_settings:
                kwargs[f.name] = group_settings[f.name]
        return cls(**kwargs)


def resolve_config(dataset: BiographicSet, overrides: Mapping[str, Any] | None = None) -> BiographicConfig:
    return BiographicConfig.for_set(dataset, overrides)


def get_default_group_settings() -> dict[str, Any]:
    """Return the current Constance defaults, to snapshot into a new `BiographicGroup.settings`."""
    return {f.name: _default(f.name)() for f in BiographicConfig.setting_fields()}
