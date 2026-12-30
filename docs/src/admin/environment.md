# Environment Variables

All runtime configuration is provided through environment variables, managed with [django-smart-env](https://pypi.org/project/django-smart-env/). The image itself can report its configuration:

```console
$ docker run -it -t unicef/hope-dedup-engine:<tag> django-admin env          # current values
$ docker run -it -t unicef/hope-dedup-engine:<tag> django-admin env --check  # verify required ones
```

An auto-generated reference of every known variable is on the [Settings](settings.md) page; below are the ones that matter operationally, grouped by purpose.

!!! note "Local development"
    When running via the repository's `compose.yml`, all of these variables are read from a gitignored `.env` file (template: `env.sample`) — see [Getting Started](../development/getting-started.md#configuration) for a working development configuration.

## Required

### Core

| Variable | Example | Description |
|----------|---------|-------------|
| `SECRET_KEY` | *(long random string)* | Django secret key. |
| `DATABASE_URL` | `postgres://user:pass@db:5432/hope_dedup_engine` | PostgreSQL connection URL. |
| `CACHE_URL` | `redis://redis:6379/1` | Redis cache URL. |
| `CELERY_BROKER_URL` | `redis://redis:6379/9` | Celery broker URL. |
| `ALLOWED_HOSTS` | `dedupe.example.org` | Comma-separated host names Django will serve. |
| `ADMIN_EMAIL` | `adm@example.org` | Initial superuser created at first deploy. |
| `ADMIN_PASSWORD` | *(secret)* | Password for the initial superuser. |
| `CSRF_COOKIE_SECURE` | `True` | Secure flag on the CSRF cookie (set `False` only for local HTTP). |

### File storage

Storage backends use the smart-env URL syntax: `<backend.class>?option=value&...`.

| Variable | Description |
|----------|-------------|
| `FILE_STORAGE_HOPE` | Read-only storage for the shared HOPE dataset images the deduplication API reads by filename. Defaults to `storages.backends.azure_storage.AzureStorage`; typically points at the same object store as production HOPE. |
| `FILE_STORAGE_STATIC` | Storage for static files (CSS/JS). |
| `FILE_STORAGE_MEDIA` | Storage for media files. |
| `FILE_STORAGE_DEFAULT` | Default Django storage; typically `django.core.files.storage.FileSystemStorage`. |

### Local directories

| Variable | Example | Description |
|----------|---------|-------------|
| `DEEPFACE_HOME` | `/var/run/app/deepface` | Where DeepFace model weights live (auto-downloaded on first use). Shared volume: writable for the backend, read-only for workers. |
| `DEFAULT_ROOT` | `/var/hope_dedupe_engine/default` | Root for locally stored files. |
| `MEDIA_ROOT` | `/var/hope_dedupe_engine/media` | Media files root. |
| `STATIC_ROOT` | `/var/hope_dedupe_engine/static` | Static files root. |

## Optional but recommended

| Variable | Default | Description |
|----------|---------|-------------|
| `ADMIN_PANEL_URL` | `admin` | Path the admin panel is served under, without slashes. Set it to something hard to guess in production. |
| `SESSION_CACHE_LOCATION` | `redis://redis:6379/2` | Redis URL sessions are cached in (Postgres keeps them). Set it when Redis is not at `redis:6379`: admin login fails if it cannot be reached. |
| `SENTRY_DSN` | *(empty — disabled)* | Sentry error reporting DSN. |
| `SENTRY_ENVIRONMENT` | `production` | Environment tag for Sentry events. |
| `OFIQ_DATA_DIR` | `/root/.ofiq/data` | OFIQ model data directory. |
| `OMP_NUM_THREADS`, `TF_NUM_INTRA_OP_THREADS`, `TF_NUM_INTER_OP_THREADS` | *(unset)* | Thread-pool limits for OpenMP/TensorFlow — tune to avoid oversubscription when running multiple worker processes on one host. |
| `LOG_LEVEL` | `CRITICAL` | Root logging level. |
| `DEBUG` | `False` | Never enable in production. |
| `SUPERUSERS` | *(empty)* | Emails/usernames auto-granted superuser at first creation (CI/dev environments). |
| `CSP_ASSET_HOSTS` | `https://*.blob.core.windows.net` | Comma-separated origins allowed to serve static CSS, JS, images, and fonts. Add `http://localhost:10000` when static files come from a local Azurite. |

## Biographic deduplication

`ELASTICSEARCH_HOST`, `ELASTICSEARCH_PREFIX` and `ELASTICSEARCH_SYNONYMS_FILE` configure the Elasticsearch cluster used by biographic deduplication, and `STREAMING_BROKER_URL` the RabbitMQ its `stream-listener` reads HOPE's changes from. See [Biographic environment](../biographic/admin/environment.md).

## Azure AD login (admin panel SSO)

| Variable | Description |
|----------|-------------|
| `AZURE_TENANT_ID` | Azure AD tenant for social login. |
| `AZURE_CLIENT_ID` | OAuth application (client) ID. |
| `AZURE_CLIENT_SECRET` | OAuth client secret. |
| `AUTHENTICATION_BACKENDS` | Comma-separated backends added to Azure AD (default: none, so there is no password login). Use `unicef_security.backends.SuperuserModelBackend` for password login by superusers only, or `django.contrib.auth.backends.ModelBackend` for everyone (local development). The login form appears when either is set. |

!!! warning "Without Azure AD, set `AUTHENTICATION_BACKENDS`"
    `ADMIN_EMAIL` / `ADMIN_PASSWORD` only work when a password backend is enabled. `LOGIN_ENABLED` no longer exists.

## Email

Standard Django email settings are available as `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS`/`EMAIL_USE_SSL`, `EMAIL_BACKEND`, plus `CATCH_ALL_EMAIL` to redirect all outgoing mail to one address in non-production environments.
