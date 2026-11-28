#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "$0")"

if [[ -n "${PYTHON:-}" ]]; then
    python_bin="$PYTHON"
elif [[ -n "${VIRTUAL_ENV:-}" ]]; then
    python_bin=python
elif [[ -x ../.venv/bin/python ]]; then
    python_bin=../.venv/bin/python
elif [[ -x venv/bin/python ]]; then
    python_bin=venv/bin/python
else
    python_bin=python3
fi

export DJANGO_SETTINGS_MODULE=tests.settings
exec "$python_bin" -m pytest tests/test_api_key_e2e.py -v --tb=short "$@"

