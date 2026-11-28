# BFG2 - Business Foundation Generator 2

BFG2 is a comprehensive Django library for building modern websites and e-commerce platforms with built-in multi-tenancy, multi-language support, and modular architecture.

## Features

- 🌐 **Multi-site & Multi-workspace** - Host multiple websites with isolated data
- 🛍️ **E-commerce** - Complete online store with products, orders, subscriptions
- 📦 **Logistics** - Delivery management and tracking
- 💰 **Finance** - Payment processing, invoicing, wallet system
- 🎯 **Marketing** - Campaigns, coupons, referrals, affiliates
- 💬 **Support** - Ticketing system and knowledge base
- 🌍 **Multi-language** - Full i18n support with translations
- 🔐 **Authentication** - django-allauth integration with social login

## Modules

- **bfg.common** - Shared infrastructure (Workspace, User, Customer, Address)
- **bfg.web** - Website CMS with multi-site support
- **bfg.shop** - E-commerce and subscriptions
- **bfg.delivery** - Logistics and shipment tracking
- **bfg.marketing** - Marketing campaigns and promotions
- **bfg.finance** - Payment and financial management
- **bfg.support** - Customer support and ticketing

## Installation

```bash
pip install bfg2
```

## Quick Start

1. Add BFG2 apps to your `INSTALLED_APPS`:

```python
INSTALLED_APPS = [
    # Django apps
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    
    # Third-party
    'rest_framework',
    'allauth',
    'allauth.account',
    'allauth.socialaccount',
    'corsheaders',
    
    # BFG2
    'bfg.common',
    'bfg.web',
    'bfg.shop',
    'bfg.delivery',
    'bfg.marketing',
    'bfg.finance',
    'bfg.support',
]
```

2. Run migrations:

```bash
python manage.py migrate
```

3. Create a workspace and start building!

## Testing

The API Key E2E suite exercises key creation, authentication, rotation,
deactivation, deletion, and workspace isolation through Django's test client.
It runs on SQLite without a running server.

From the Django server repository:

```bash
python -m pip install -r requirements-dev.txt
make test-bfg2-e2e
```

From the BFG2 directory:

```bash
./test_e2e.sh
./test_e2e.sh -q -x
# Equivalent with an active test environment:
python -m pytest tests/test_api_key_e2e.py -v --tb=short
```

The script uses the active Python environment, then the server's `.venv` or
BFG2's `venv`. Set `PYTHON` to an absolute interpreter path to override it.
For the full BFG2 suite, run `python -m pytest tests/ -v --tb=short`.

## Documentation

Full documentation available at `docs/`

## Requirements

- Python >= 3.11
- Django >= 5.0
- MySQL or PostgreSQL

## License

MIT License
