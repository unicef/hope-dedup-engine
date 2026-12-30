"""Who can log in to the admin panel, where it is served, and where sessions live."""

import importlib
import runpy
from http import HTTPStatus

import pytest
from django.conf import settings as django_settings
from django.contrib.auth import authenticate
from django.core.cache import caches
from django.urls import Resolver404, clear_url_caches, resolve, reverse

from hope_dedup_engine.config import urls
from testutils.factories.user import SuperUserFactory, UserFactory
from testutils.perms import user_grant_permissions

pytestmark = pytest.mark.django_db

MODEL_BACKEND = "django.contrib.auth.backends.ModelBackend"
SUPERUSER_BACKEND = "unicef_security.backends.SuperuserModelBackend"
PASSWORD = "a-password"  # noqa: S105


@pytest.fixture
def extra_backends():
    """Value of the AUTHENTICATION_BACKENDS environment variable."""
    return ""


@pytest.fixture
def backends(extra_backends, monkeypatch, settings):
    """AUTHENTICATION_BACKENDS as settings.py builds it from the environment."""
    monkeypatch.setenv("AUTHENTICATION_BACKENDS", extra_backends)
    settings.AUTHENTICATION_BACKENDS = runpy.run_module("hope_dedup_engine.config.settings")["AUTHENTICATION_BACKENDS"]
    return settings.AUTHENTICATION_BACKENDS


@pytest.fixture
def staff_user():
    user = UserFactory(is_staff=True, is_superuser=False)
    user.set_password(PASSWORD)
    user.save()
    return user


@pytest.fixture
def superuser():
    user = SuperUserFactory()
    user.set_password(PASSWORD)
    user.save()
    return user


@pytest.fixture
def permitted_staff_user(staff_user):
    with user_grant_permissions(staff_user, ["api.view_finding"]):
        yield staff_user


@pytest.fixture
def admin_panel_url():
    return "admin"


@pytest.fixture
def served_admin(admin_panel_url, settings):
    """Rebuild the URLs, which read ADMIN_PANEL_URL at import."""
    original = settings.ADMIN_PANEL_URL
    settings.ADMIN_PANEL_URL = admin_panel_url
    importlib.reload(urls)
    clear_url_caches()
    yield admin_panel_url
    settings.ADMIN_PANEL_URL = original
    importlib.reload(urls)
    clear_url_caches()


@pytest.mark.parametrize(
    ("extra_backends", "staff_logs_in", "superuser_logs_in"),
    [("", False, False), (SUPERUSER_BACKEND, False, True), (MODEL_BACKEND, True, True)],
    ids=["azure_only", "superusers", "everyone"],
)
def test_password_login_follows_the_environment(backends, staff_user, superuser, staff_logs_in, superuser_logs_in):
    assert (authenticate(username=staff_user.username, password=PASSWORD) is not None) is staff_logs_in
    assert (authenticate(username=superuser.username, password=PASSWORD) is not None) is superuser_logs_in


@pytest.mark.parametrize(
    ("extra_backends", "form_shown"),
    [("", False), (SUPERUSER_BACKEND, True), (MODEL_BACKEND, True)],
    ids=["azure_only", "superusers", "everyone"],
)
def test_login_page_shows_the_password_form_only_when_it_works(backends, client, form_shown):
    page = client.get(reverse("admin:login")).content.decode()

    assert "Login with Azure" in page
    assert ('name="password"' in page) is form_shown


def test_azure_only_login_keeps_permissions(backends, permitted_staff_user):
    assert MODEL_BACKEND not in backends
    assert permitted_staff_user.has_perm("api.view_finding")
    assert not permitted_staff_user.has_perm("api.delete_finding")


@pytest.mark.parametrize("admin_panel_url", ["admin", "unicorn"])
def test_admin_is_served_under_admin_panel_url(served_admin):
    assert reverse("admin:index") == f"/{served_admin}/"
    assert reverse("adminactions.format_date") == f"/{served_admin}/adminactions/s/format/date/"
    assert resolve(f"/{served_admin}/adminactions/s/format/date/", urls).url_name == "adminactions.format_date"


@pytest.mark.parametrize("admin_panel_url", ["unicorn"])
@pytest.mark.parametrize("path", ["/admin/", "/adminactions/s/format/date/"])
def test_default_admin_path_is_gone_once_moved(served_admin, path):
    with pytest.raises(Resolver404):
        resolve(path, urls)


def test_sessions_are_cached_and_survive_a_cache_flush(client, superuser):
    client.force_login(superuser)
    key = f"django.contrib.sessions.cached_db{client.session.session_key}"
    assert django_settings.SESSION_CACHE_ALIAS == "sessions"
    assert caches["sessions"].get(key)["_auth_user_id"] == str(superuser.pk)

    caches["sessions"].delete(key)

    assert client.get(reverse("admin:index")).status_code == HTTPStatus.OK
