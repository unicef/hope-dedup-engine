from pathlib import Path
from urllib.parse import urlparse

from . import env


SETTINGS_DIR = Path(__file__).parent
PACKAGE_DIR = SETTINGS_DIR.parent

DEBUG = env.bool("DEBUG")

DATABASES = {
    "default": env.db("DATABASE_URL"),
}

INSTALLED_APPS = (
    "hope_dedup_engine.web",
    "hope_dedup_engine.apps.core.apps.Config",
    "unicef_security",
    "csp",
    "hope_dedup_engine.apps.security.apps.Config",
    "hope_api_auth",
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "django.contrib.humanize",
    "django.contrib.messages",
    "django.contrib.sessions",
    "django.contrib.sites",
    "django.contrib.sitemaps",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    "django.contrib.admin",
    "flags",
    "social_django",
    "admin_extra_buttons",
    "adminactions",
    "adminfilters",
    "adminfilters.depot",
    "constance",
    "rest_framework",
    "django_filters",
    "django_celery_beat",
    "django_celery_results",
    "drf_spectacular",
    "drf_spectacular_sidecar",
    "streaming",
    "hope_dedup_engine.apps.api",
    "hope_dedup_engine.apps.biographic",
    "hope_dedup_engine.apps.faces",
    "storages",
    "smart_env",
    "django_celery_boost",
    "django_svelte_jsoneditor",
)

MIDDLEWARE = (
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.middleware.common.CommonMiddleware",
    "csp.middleware.CSPMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # "unicef_security.middleware.UNICEFSocialAuthExceptionMiddleware",
)

# Password login is off unless AUTHENTICATION_BACKENDS adds a backend for it.
AUTHENTICATION_BACKENDS = (
    "social_core.backends.azuread_tenant.AzureADTenantOAuth2",
    # Logs nobody in. The Azure backend knows nothing about permissions, so without
    # this one every user who is not a superuser would have none.
    "hope_dedup_engine.apps.security.backends.PermissionsBackend",
    *env("AUTHENTICATION_BACKENDS"),
)

# path
MEDIA_ROOT = env("MEDIA_ROOT")
MEDIA_URL = env("MEDIA_URL")
STATIC_ROOT = env("STATIC_ROOT")
STATIC_URL = env("STATIC_URL")
STATICFILES_FINDERS = [
    "django.contrib.staticfiles.finders.AppDirectoriesFinder",
]

STORAGES = {
    # Local filesystem
    # FILE_STORAGE_DEFAULT=django.core.files.storage.FileSystemStorage?location=/var/hope_dedupe_engine/default # noqa
    "default": env.storage("FILE_STORAGE_DEFAULT"),
    "staticfiles": env.storage("FILE_STORAGE_STATIC"),
    "media": env.storage("FILE_STORAGE_MEDIA"),
    "hope": env.storage("FILE_STORAGE_HOPE"),
    # Azure BLOB. Example in case use Azurite:
    # FILE_STORAGE_DNN=storages.backends.azure_storage.AzureStorage?azure_container=dnn&overwrite_files=True&connection_string=DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;BlobEndpoint=http://azurite:10000/devstoreaccount1; # noqa
    "dnn": env.storage("FILE_STORAGE_DNN"),
}
DEFAULT_ROOT = env("DEFAULT_ROOT")
STORAGES["default"].get("OPTIONS", {}).update({"location": DEFAULT_ROOT})

# Azure Files (SMB) mounts do not support chmod/chown syscalls.  Setting
# FILE_UPLOAD_PERMISSIONS to None tells Django's FileSystemStorage to skip
# the os.chmod() call after saving a file.  The other storage backends
# (Azure Blob) ignore this setting entirely.
FILE_UPLOAD_PERMISSIONS = None

SECRET_KEY = env("SECRET_KEY")
ALLOWED_HOSTS = env("ALLOWED_HOSTS")

LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_URL = "/accounts/logout"
LOGOUT_REDIRECT_URL = "/"

TIME_ZONE = env("TIME_ZONE")

LANGUAGE_CODE = "en-us"
ugettext: callable = lambda s: s  # noqa
LANGUAGES = (
    ("es", ugettext("Spanish")),
    ("fr", ugettext("French")),
    ("en", ugettext("English")),
    ("ar", ugettext("Arabic")),
)

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
SITE_ID = 1
INTERNAL_IPS = ["127.0.0.1", "localhost"]

USE_I18N = True
USE_TZ = True


CACHE_URL = env("CACHE_URL")
REDIS_URL = urlparse(CACHE_URL).hostname
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": CACHE_URL,
    },
    "sessions": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": env("SESSION_CACHE_LOCATION"),
    },
}
X_FRAME_OPTIONS = "SAMEORIGIN"

# Postgres keeps the sessions and Redis speeds up reading them, so flushing Redis logs nobody out.
SESSION_ENGINE = "django.contrib.sessions.backends.cached_db"
SESSION_CACHE_ALIAS = "sessions"
SESSION_COOKIE_AGE = env("SESSION_COOKIE_AGE")
SESSION_EXPIRE_AT_BROWSER_CLOSE = env("SESSION_EXPIRE_AT_BROWSER_CLOSE")
SECURE_PROXY_SSL_HEADER = env("SECURE_PROXY_SSL_HEADER")
SECURE_SSL_REDIRECT = env("SECURE_SSL_REDIRECT")
SECURE_HSTS_SECONDS = env("SECURE_HSTS_SECONDS")
SECURE_HSTS_INCLUDE_SUBDOMAINS = env("SECURE_HSTS_INCLUDE_SUBDOMAINS")
SECURE_HSTS_PRELOAD = env("SECURE_HSTS_PRELOAD")
SECURE_CONTENT_TYPE_NOSNIFF = env("SECURE_CONTENT_TYPE_NOSNIFF")
SECURE_REFERRER_POLICY = env("SECURE_REFERRER_POLICY")
SESSION_COOKIE_SECURE = env("SESSION_COOKIE_SECURE")
# The obsolete X-XSS-Protection header is deliberately NOT set, see
# https://owasp.org/www-project-secure-headers/#x-xss-protection

ROOT_URLCONF = "hope_dedup_engine.config.urls"
ADMIN_PANEL_URL = env("ADMIN_PANEL_URL").strip("/")
WSGI_APPLICATION = "hope_dedup_engine.config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [str(PACKAGE_DIR / "web/templates")],
        "APP_DIRS": False,
        "OPTIONS": {
            "loaders": [
                "django.template.loaders.app_directories.Loader",
                "django.template.loaders.filesystem.Loader",
            ],
            "context_processors": [
                "constance.context_processors.config",
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "social_django.context_processors.backends",
                "social_django.context_processors.login_redirect",
                "unicef_security.context_processors.current_state",
            ],
            "libraries": {
                "staticfiles": "django.templatetags.static",
                "i18n": "django.templatetags.i18n",
            },
        },
    },
]

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {
            "level": "DEBUG",
            "class": "logging.StreamHandler",
        },
    },
    "loggers": {
        "environ": {
            "handlers": ["console"],
            "level": "CRITICAL",
            "propagate": True,
        },
        "": {
            "handlers": ["console"],
            "level": env("LOG_LEVEL"),
            "propagate": True,
        },
    },
}

AUTH_USER_MODEL = "security.User"
SUPERUSERS = env("SUPERUSERS")

from .fragments.auth import *  # noqa
from .fragments.celery import *  # noqa
from .fragments.constance import *  # noqa
from .fragments.csp import *  # noqa
from .fragments.email import *  # noqa
from .fragments.es_biographic import *  # noqa
from .fragments.flags import *  # noqa
from .fragments.models import *  # noqa
from .fragments.rest_framework import *  # noqa
from .fragments.root import *  # noqa
from .fragments.sentry import *  # noqa
from .fragments.social_auth import *  # noqa
from .fragments.spectacular import *  # noqa
from .fragments.streaming import *  # noqa
