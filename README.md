# BFG Framework — Workspace Server

Django backend for the BFG open-source e-commerce and SaaS framework. Ships the full BFG module suite (common, shop, web, delivery, marketing, finance, support, inbox) and supports local extension apps via `apps/`.

## Features

- **Multi-workspace** — one database, multiple isolated tenants via `X-Workspace-Id` header
- **JWT auth** — access + refresh tokens, token blacklist
- **Social login** — Google, Apple, Facebook via django-allauth
- **API key auth** — per-workspace or per-integration keys
- **Celery** — background task queue backed by Redis
- **Platform extension** — optional multi-tenant SaaS management layer (embedded or standalone)
- **OpenAPI docs** — Swagger UI at `/api/docs/`, ReDoc at `/api/redoc/`

---

## Quick Start

### Option A: Interactive bootstrap installer (recommended)

If you want a guided setup that asks questions and configures a single BFG instance for you, use:

```bash
bash <(curl -fsSL "https://raw.githubusercontent.com/yinxiangming/bfg-server-django/main/bootstrap/install.sh")
```

This installer configures the **current BFG server repo** and will guide you through:

- setup mode (`single workspace` or `embedded platform`)
- site / instance name
- database choice (SQLite / MySQL / PostgreSQL)
- optional Docker-backed Redis / Mailpit services
- dependency installation
- migrations and initial setup

> Do **not** use `curl ... | bash` for this installer. It is interactive and expects terminal input.

### Option B: Manual setup

- Python 3.11+
- MySQL 8+ (or PostgreSQL)
- Redis (for Celery)

### Prerequisites

### Setup
git clone https://github.com/yinxiangming/bfg-framework.git
cd bfg-framework/src/server

# 2. Create virtualenv
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure environment
cp .env.example .env
# Edit .env: set DATABASE_URL, SECRET_KEY at minimum

# 5. Create database
mysql -u root -p -e "CREATE DATABASE IF NOT EXISTS mydb CHARACTER SET utf8mb4;"

# 6. Migrate
python manage.py migrate

# 7. Create superuser
python manage.py createsuperuser

# 8. Start server
python manage.py runserver 0.0.0.0:8000
```

See [bootstrap/docs/README.md](./bootstrap/docs/README.md) for more details on:

- interactive bootstrap of the current server repo
- app scaffolding based on BFG templates

API docs: http://localhost:8000/api/docs/

### Interrupted migration retries

Selected historical finance and Platform migrations use fail-closed retry
operations from `bfg.core.migration_operations`. They support deployments where
the database created an object but the migration recorder was not updated. An
existing column, table, index, or constraint is skipped only when the physical
schema features supported by that database can be proven to match the migration
state; an incomplete, incompatible, or unverifiable schema stops the migration
for manual investigation. Django's MySQL backend does not create partial unique
indexes, so the conditional active-placement rule remains enforced by the
Platform service on MySQL, matching Django's native migration behaviour.

These retry operations are intentionally irreversible. Do not use `migrate`
backwards across them: the migration cannot determine whether an existing
object was created by the interrupted deployment. Back up the database and use
an explicit, reviewed repair migration when rollback is required.

---

## Environment Variables

Copy `.env.example` to `.env`. Key variables:

| Variable | Required | Description |
|----------|----------|-------------|
| `SECRET_KEY` | ✅ | Django secret key (generate with `django-admin generate-secret-key`) |
| `DATABASE_URL` | ✅ | MySQL/PostgreSQL connection string |
| `CELERY_BROKER_URL` | ✅ | Redis URL for Celery |
| `CELERY_RESULT_BACKEND` | ✅ | Redis URL for task results |
| `DEBUG` | — | `True` in dev, `False` in production (default: `True`) |
| `FRONTEND_URL` | — | Your frontend origin (used for CORS/redirects) |
| `LOCAL_APPS` | — | Comma-separated app names under `apps/` to load |
| `BFG_INSTANCE_TYPE` | — | `workspace` (default) or `platform` |
| `PLATFORM_WORKSPACE_SLUG` | — | Enables embedded Platform mode (see below) |

See `.env.example` for the full reference including email, social login, Stripe, AI keys, etc.

## Repository skills

- [`bfg-cluster-setup`](./.agents/skills/bfg-cluster-setup/SKILL.md) — plan,
  configure, migrate, and validate logical brand-routing clusters or independent
  BFG infrastructure clusters.

---

## Local Extension Apps

Place business-specific code under `apps/`:

```
apps/
├── myshop/          ← your custom app
│   ├── apps.py
│   ├── models.py
│   ├── urls.py
│   └── views.py
└── platform/        ← optional Platform extension
```

Then in `.env`:

```env
LOCAL_APPS=myshop,platform
```

Apps are auto-discovered and added to `INSTALLED_APPS`. Their URLs are mounted at `/api/v1/<app_name>/` automatically.

---

## Platform Extension

The Platform extension adds multi-tenant SaaS management: workspace lifecycle, subscriptions, billing, feature flags, SSO, and token exchange.

It runs in two modes:

### Embedded Mode (recommended for self-hosted / small deployments)

One server handles both workspace API and platform admin. One workspace (e.g. `slug=admin`) acts as the management workspace.

```env
LOCAL_APPS=myapp,platform
BFG_INSTANCE_TYPE=workspace
PLATFORM_WORKSPACE_SLUG=admin      # slug of your management workspace
PLATFORM_API_KEY=shared-secret     # for inbound internal calls
```

### Standalone Mode (for large-scale / multi-region)

Platform runs as a separate BFG instance with its own database.

**Workspace server:**
```env
BFG_INSTANCE_TYPE=workspace
PLATFORM_API_KEY=shared-secret
PLATFORM_API_URL=http://platform-server:8011
```

**Platform server (separate deployment):**
```env
BFG_INSTANCE_TYPE=platform
LOCAL_APPS=platform
PLATFORM_API_KEY=shared-secret
WORKSPACE_API_URL=http://workspace-server:8000
```

See the [Platform E2E docs](../../bfg-server-test-e2e/PLATFORM_E2E.md) for full setup and test instructions.

---

## Running Celery

```bash
# Worker
celery -A config.celery worker -l info

# Beat scheduler (periodic tasks)
celery -A config.celery beat -l info

# Or combined (dev only)
celery -A config.celery worker --beat -l info
```

---

## Email in Development

Use [Mailpit](https://mailpit.axllent.org/) (recommended) or MailHog to catch all outgoing emails:

```bash
# Mailpit
brew install mailpit
mailpit
# Web UI: http://localhost:8025, SMTP: localhost:1025
```

`.env`:
```env
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST=127.0.0.1
EMAIL_PORT=1025
EMAIL_USE_TLS=False
```

---

## API Reference

| Endpoint | Description |
|----------|-------------|
| `GET /api/docs/` | Swagger UI |
| `GET /api/redoc/` | ReDoc |
| `POST /api/v1/auth/token/` | Get JWT (`email` + `password`) |
| `POST /api/v1/auth/token/refresh/` | Refresh JWT |
| `POST /api/v1/auth/register/` | Register new user |
| `GET /api/v1/workspaces/` | List workspaces for current user |
| `POST /api/v1/workspaces/` | Create workspace |
| `GET /api/v1/customers/` | Customer list (workspace-scoped) |

All workspace-scoped endpoints require `X-Workspace-Id: <id>` header.

Authentication:
```
Authorization: Bearer <access_token>
```

---

## E2E Testing

The BFG2 API Key E2E suite uses Django's test client with an isolated SQLite
test database. It covers key management, authentication, and workspace isolation.

```bash
python -m pip install -r requirements-dev.txt
make test-bfg2-e2e
```

To use a specific virtual environment, set `PYTHON` to its absolute interpreter
path. To invoke pytest directly from `bfg2/`, run
`python -m pytest tests/test_api_key_e2e.py -v --tb=short`.

---

## Project Structure

```
src/server/
├── config/                 # Django settings, URLs, auth, WSGI
│   ├── settings.py         # Main settings (reads from .env)
│   ├── dev.py              # Development settings override
│   ├── urls.py             # Root URL config
│   ├── authentication.py   # Custom JWT + API key authentication
│   ├── local_apps.py       # Auto-discovery of apps/ directory
│   └── views.py            # Internal endpoints (provision-user, etc.)
├── apps/                   # Local extension apps (git-ignored or custom)
│   ├── nexus/              # Example app
│   └── platform/           # Platform extension (optional)
├── bfg2/                   # BFG2 core modules (bfg/ package)
│   └── bfg/
│       ├── common/         # Users, Workspaces, StaffMembers, API keys
│       ├── shop/           # Products, Orders, Cart, Subscriptions
│       ├── delivery/       # Warehouses, Carriers, Consignments
│       ├── finance/        # Payments, Invoices, Wallets
│       ├── marketing/      # Campaigns, Coupons, Gift cards
│       ├── support/        # Tickets
│       ├── inbox/          # Notifications, Message templates
│       └── web/            # Website/CMS, Bookings
├── media/                  # Uploaded files (local dev)
├── templates/              # Django HTML templates
├── manage.py
├── requirements.txt
├── requirements-dev.txt
├── .env.example
└── Makefile
```

---

## Production Deployment

1. Set `DEBUG=False`, `SECRET_KEY` to a strong random value
2. Set `ALLOWED_HOSTS` in settings or use a reverse proxy (nginx)
3. Use `gunicorn` or `uvicorn`:
   ```bash
   gunicorn config.wsgi:application --bind 0.0.0.0:8000 --workers 4
   # or
   uvicorn config.asgi:application --host 0.0.0.0 --port 8000 --workers 4
   ```
4. Serve static files via WhiteNoise (already configured) or nginx
5. Use `MEDIA_PUBLIC_BASE_URL` to point media URLs at a CDN
6. Run Celery worker and beat as separate processes/services

---

## License

MIT

### Local app host settings

An installed `apps.<name>` may provide a model-free `host_settings.py` with a
`SETTINGS` dict of new uppercase keys, optional `PUBLIC_PATHS` tuple, and an
optional `MIDDLEWARE` tuple. Middleware entries must name classes inside that
app's Python namespace and are inserted after workspace resolution. Public
paths must stay under `/api/v1/<name>/`; host keys and duplicate extension keys
cannot be replaced. Only discovered/configured local apps are loaded, after
host settings have been defined. Do not import Django models in this module.
Deployment credentials and business seed files belong to the extension/project.

Extensions can coordinate transactional finance and delivery policies through
the synchronous signals in `bfg.finance.operation_contexts` and
`bfg.delivery.extension_signals`. Finance receivers return lazy synchronous
context managers; delivery receivers return only candidate consignment IDs to
exclude. Receiver errors abort the host operation.
Configuration exports use `bfg-workspace-v1`; legacy `idlevo-workspace-v1`
imports remain supported. External site seed JSON remains accepted via
`manage.py init --site-config /absolute/path/to/site-config.json`.

## Bundled reusable extensions

`extensions/branding` and `extensions/geo` are maintained in this repository.
Each source root owns its server, optional client, tests, and documentation.
The stable Django entrypoints are `apps.brand_portal` and `apps.geo`; the relative
links in `apps/` work in an independent checkout. Automatic local-app discovery
loads them when `LOCAL_APPS` is unset; an explicit list must select them.
Workspace activation and authorization still apply.

Branding's administrative frontend plugin is at
`extensions/branding/client/plugins/brand_portal`. Frontend hosts link or
materialize that source and supply their own dependencies. Generated frontend
output, infrastructure addresses, customer assets, and business plugin defaults
are host-owned and must not be added to this repository.
