from django.urls import include, path, register_converter
from django.urls.converters import UUIDConverter
from rest_framework import routers

from hope_dedup_engine.apps.biographic.views import (
    BiographicDatasetCreateViewSet,
    BiographicDatasetViewSet,
    BiographicFindingsViewSet,
    BiographicGroupView,
    UUID_REGEX,
)


class AnyCaseUUIDConverter(UUIDConverter):
    regex = UUID_REGEX


register_converter(AnyCaseUUIDConverter, "anycase_uuid")

# A set's UUID is unique across programs, so every call about one set names it alone.
# Only the calls that act on the program itself (create a set in it, delete it) carry
# the business area and program code.
datasets_router = routers.SimpleRouter()
datasets_router.register("datasets", BiographicDatasetViewSet, basename="biographic-datasets")

findings_router = routers.SimpleRouter()
findings_router.register("findings", BiographicFindingsViewSet, basename="biographic-findings")

create_router = routers.SimpleRouter()
create_router.register("datasets", BiographicDatasetCreateViewSet, basename="biographic-dataset-create")

ROOT = "api/biographic/"
PROGRAM_PREFIX = f"{ROOT}<slug:business_area_slug>/<slug:program_code>/"

# The set routes come first: `datasets/<uuid>/` would otherwise also match the
# program route, with `datasets` read as a business area and the UUID as a program code.
urlpatterns = [
    path(ROOT, include(datasets_router.urls)),
    path(f"{ROOT}datasets/<anycase_uuid:dataset_id>/", include(findings_router.urls)),
    path(PROGRAM_PREFIX, BiographicGroupView.as_view(), name="biographic-group"),
    path(PROGRAM_PREFIX, include(create_router.urls)),
]
