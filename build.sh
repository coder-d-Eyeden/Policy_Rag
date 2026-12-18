#!/usr/bin/env bash
set -o errexit

pip install -r requirements.txt
python manage.py collectstatic --no-input
python manage.py migrate
python manage.py backfill_gos
# Vector stores are pre-built and tracked in the repository
# python manage.py build_vectorstores --force