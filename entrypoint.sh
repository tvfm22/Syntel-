#!/bin/bash
set -e

echo "Starting Syntel application..."

# All writable data lives under DATA_PATH (default /app/data).
DATA_PATH="${DATA_PATH:-/app/data}"
mkdir -p "$DATA_PATH"/{logs,db,uploads,cache,tmp,sessions,backups}

# Static files live in a writable location at runtime (e.g. /tmp/staticfiles).
export STATIC_ROOT="${STATIC_ROOT:-/tmp/staticfiles}"
mkdir -p "$STATIC_ROOT"

# Seed the database from /app/seed_data/db on first boot OR once per seed_version.txt bump.
SEED_DB="/app/seed_data/db/db.sqlite3"
SEED_VER_FILE="/app/seed_data/db/seed_version.txt"
TARGET_DB="$DATA_PATH/db/db.sqlite3"
STAMP_FILE="$DATA_PATH/db/.seed_version"

DESIRED_VER=""
if [ -f "$SEED_VER_FILE" ]; then
    DESIRED_VER="$(tr -d ' \t\r\n' < "$SEED_VER_FILE")"
fi
APPLIED_VER=""
if [ -f "$STAMP_FILE" ]; then
    APPLIED_VER="$(tr -d ' \t\r\n' < "$STAMP_FILE")"
fi

if [ -f "$SEED_DB" ]; then
    if [ ! -f "$TARGET_DB" ] || { [ -n "$DESIRED_VER" ] && [ "$APPLIED_VER" != "$DESIRED_VER" ]; }; then
        if [ -f "$TARGET_DB" ] && [ -n "$DESIRED_VER" ]; then
            BACKUP_PATH="$DATA_PATH/backups/pre-seed-${DESIRED_VER}.sqlite3"
            if [ ! -f "$BACKUP_PATH" ]; then
                echo "Backing up existing database to $BACKUP_PATH..."
                cp "$TARGET_DB" "$BACKUP_PATH"
            fi
        fi
        echo "Seeding database from /app/seed_data/db (version: ${DESIRED_VER:-initial})..."
        rm -f "${TARGET_DB}-wal" "${TARGET_DB}-shm" "${TARGET_DB}-journal"
        cp "$SEED_DB" "${TARGET_DB}.tmp"
        mv -f "${TARGET_DB}.tmp" "$TARGET_DB"
        if [ -n "$DESIRED_VER" ]; then
            printf '%s\n' "$DESIRED_VER" > "$STAMP_FILE"
        fi
    fi
elif [ ! -f "$TARGET_DB" ]; then
    echo "No seed database found. A fresh database will be initialized via migrations."
fi

# Always run migrations to ensure the schema is up to date (fail-fast).
echo "Running migrations..."
python manage.py migrate --noinput

# Collect static files into the writable STATIC_ROOT (fail-fast).
echo "Collecting static files into $STATIC_ROOT..."
python manage.py collectstatic --noinput --clear

# Start gunicorn (reads PORT env var, defaults to 8000).
echo "Starting gunicorn..."
exec gunicorn --config syntel/gunicorn_config.py syntel.wsgi:application
