import os
import pytest
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError

from hope_dedup_engine.apps.biographic.search.backend import ElasticsearchBiographicSearch
from hope_dedup_engine.apps.core.management.commands import upgrade as upgrade_cmd
from testutils.factories import SuperUserFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def install_hope_template(mocker):
    """`upgrade` installs the HOPE population template; these tests must not reach a real cluster."""
    return mocker.patch.object(ElasticsearchBiographicSearch, "install_hope_template")


@pytest.fixture
def environment():
    return {
        "ADMIN_EMAIL": "",
        "ADMIN_PASSWORD": "",
        "ALLOWED_HOSTS": "",
        "CACHE_URL": "test",
        "CSRF_COOKIE_SECURE": "1",
        "CELERY_BROKER_URL": "",
        "DATABASE_URL": "",
        "SECRET_KEY": "",
        "DEFAULT_ROOT": "/tmp/default",
        "MEDIA_ROOT": "/tmp/media",
        "STATIC_ROOT": "/tmp/static",
        "IMAGES_ROOT": "/tmp/hde",
        "SECURE_SSL_REDIRECT": "1",
        "SESSION_COOKIE_SECURE": "1",
        "DJANGO_SETTINGS_MODULE": "hope_dedup_engine.config.settings",
        "DEEPFACE_HOME": "/tmp/deepface",
    }


@pytest.fixture
def mock_settings():
    with mock.patch("django.conf.settings") as mock_settings:
        mock_settings.AZURE_CONTAINER_HOPE = "hope-container"
        mock_settings.AZURE_CONTAINER_HDE = "hde-container"
        yield mock_settings


@pytest.mark.parametrize("static_root", ["static", ""], ids=["static_missing", "static_existing"])
@pytest.mark.parametrize("static", [True, False], ids=["static", "no-static"])
@pytest.mark.parametrize("verbosity", [1, 0], ids=["verbose", ""])
@pytest.mark.parametrize("migrate", [True, False], ids=["migrate", ""])
def test_upgrade_init(verbosity, migrate, monkeypatch, environment, static, static_root, tmp_path):
    static_root_path = tmp_path / static_root
    out = StringIO()
    with mock.patch.dict(
        os.environ,
        {**environment, "STATIC_ROOT": str(static_root_path.absolute())},
        clear=True,
    ):
        call_command(
            "upgrade",
            static=static,
            admin_email="user@test.com",
            admin_password="123",
            migrate=migrate,
            stdout=out,
            check=False,
            sync_models=False,
            verbosity=verbosity,
        )
    assert "error" not in str(out.getvalue())


@pytest.mark.parametrize("verbosity", [1, 0], ids=["verbose", ""])
@pytest.mark.parametrize("migrate", [1, 0], ids=["migrate", ""])
def test_upgrade(verbosity, migrate, monkeypatch, environment):
    out = StringIO()
    SuperUserFactory()
    with mock.patch.dict(os.environ, environment, clear=True):
        call_command(
            "upgrade",
            stdout=out,
            check=False,
            sync_models=False,
            verbosity=verbosity,
        )
    assert "error" not in str(out.getvalue())


def upgrade_quietly(environment, **options):
    out = StringIO()
    with mock.patch.dict(os.environ, environment, clear=True):
        call_command("upgrade", stdout=out, check=False, sync_models=False, static=False, migrate=False, **options)
    return out.getvalue()


@pytest.fixture
def admin():
    return SuperUserFactory()


def test_upgrade_installs_the_hope_population_template(admin, environment, install_hope_template, settings):
    settings.ELASTICSEARCH_HOST = "http://es.example.org:9200"

    output = upgrade_quietly(environment)

    install_hope_template.assert_called_once_with()
    assert "Install the HOPE population index template" in output


def test_upgrade_can_leave_the_hope_population_template_out(admin, environment, install_hope_template, settings):
    settings.ELASTICSEARCH_HOST = "http://es.example.org:9200"

    upgrade_quietly(environment, hope_template=False)

    install_hope_template.assert_not_called()


def test_upgrade_without_a_cluster_skips_the_hope_population_template(
    admin, environment, install_hope_template, settings
):
    settings.ELASTICSEARCH_HOST = ""

    output = upgrade_quietly(environment)

    install_hope_template.assert_not_called()
    assert "HOPE population template not installed" in output


def test_a_cluster_that_refuses_the_template_stops_the_upgrade(admin, environment, install_hope_template, settings):
    settings.ELASTICSEARCH_HOST = "http://es.example.org:9200"
    install_hope_template.side_effect = ConnectionError("refused")

    with pytest.raises(SystemExit):
        upgrade_quietly(environment)


def test_upgrade_noadmin(db, mocked_responses, environment):
    out = StringIO()
    with mock.patch.dict(os.environ, environment, clear=True):
        with pytest.raises(SystemExit):
            call_command("upgrade", stdout=out, check=True, admin_email="")


@pytest.mark.parametrize("admin", [True, False], ids=["existing_admin", "new_admin"])
def test_upgrade_admin(db, mocked_responses, environment, admin):
    if admin:
        email = SuperUserFactory().email
    else:
        email = "new-@example.com"

    out = StringIO()
    with mock.patch.dict(os.environ, environment, clear=True):
        call_command(
            "upgrade",
            stdout=out,
            check=False,
            sync_models=False,
            static=False,
            admin_email=email,
        )


def test_upgrade_exception(mocked_responses, environment):
    with (
        mock.patch.dict(
            os.environ,
            {"ADMIN_EMAIL": "2222", "ADMIN_USER": "admin", **environment},
            clear=True,
        ),
        mock.patch("hope_dedup_engine.apps.core.management.commands.upgrade.call_command") as m,
    ):
        m.side_effect = Exception
        with pytest.raises(SystemExit):
            call_command("upgrade")

        out = StringIO()
        with pytest.raises(SystemExit):
            call_command("upgrade", stdout=out, check=True, admin_email="")


def test_upgrade_raises_when_no_admin_user_exists() -> None:
    cmd = upgrade_cmd.Command()
    cmd.admin_email = ""

    with pytest.raises(CommandError, match=r"Failure: Error when creating an admin user!"):
        cmd._create_superuser(lambda *_a, **_k: None)


def test_upgrade_syncs_pre_trained_models(environment) -> None:
    """`--no-sync-models` is off by default: the syncmodels command is executed."""
    out = StringIO()
    SuperUserFactory()
    with (
        mock.patch.dict(os.environ, environment, clear=True),
        mock.patch("hope_dedup_engine.apps.core.management.commands.upgrade.call_command") as m,
    ):
        call_command(
            "upgrade",
            stdout=out,
            check=False,
            sync_models=True,
            static=False,
            migrate=False,
            admin_email="",
        )

    assert "Run sync pre-trained models" in out.getvalue()
    assert mock.call("syncmodels", verbosity=0) in m.call_args_list


def test_upgrade_halts_on_invalid_admin_email(environment) -> None:
    """An invalid admin email is reported as a wrong argument and halts the command."""
    out = StringIO()
    with (
        mock.patch.dict(os.environ, environment, clear=True),
        pytest.raises(SystemExit),
    ):
        call_command(
            "upgrade",
            stdout=out,
            check=False,
            sync_models=False,
            static=False,
            migrate=False,
            admin_email="not-an-email",
        )

    assert "Wrong argument(s)" in out.getvalue()
    assert "SYSTEM HALTED" in out.getvalue()
