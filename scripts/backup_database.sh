#!/usr/bin/env bash
# Day 6 [CRITICAL]: automated Postgres backup.
#
# Runs pg_dump inside the live `postgres` docker-compose service --
# its image already ships the matching client tools, so the host
# running this script doesn't need pg_dump installed itself (verified:
# it isn't, on this dev machine). Writes a timestamped custom-format
# dump to BACKUP_DIR (default ./backups), then prunes dumps older than
# BACKUP_RETENTION_DAYS (default 14).
#
# Custom format (-Fc), not plain SQL: supports pg_restore's parallel
# restore and selective table/schema restore, and is significantly
# smaller than plain SQL for a database this size.
#
# Production note: this specific `docker compose exec` invocation is
# how Postgres is reachable in *this* local-dev setup. Against a real
# managed Postgres instance (RDS, Cloud SQL, etc.) once one exists,
# either point pg_dump directly at that instance's connection string,
# or use the managed provider's own native automated-backup feature --
# either way, this script's restore half (restore_database.sh) still
# serves as the actual tested-restore verification, regardless of which
# mechanism produced the dump.
set -euo pipefail

cd "$(dirname "$0")/.."

BACKUP_DIR="${BACKUP_DIR:-./backups}"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"
POSTGRES_DB="${POSTGRES_DB:-shopify_automation}"
POSTGRES_USER="${POSTGRES_USER:-postgres}"

mkdir -p "$BACKUP_DIR"

timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
dump_file="${BACKUP_DIR}/shopify_automation_${timestamp}.dump"

echo "Backing up ${POSTGRES_DB} to ${dump_file} ..."
docker compose exec -T postgres pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom > "$dump_file"

size=$(du -h "$dump_file" | cut -f1)
echo "Backup complete: ${dump_file} (${size})"

echo "Pruning backups older than ${RETENTION_DAYS} days ..."
find "$BACKUP_DIR" -name "shopify_automation_*.dump" -mtime "+${RETENTION_DAYS}" -print -delete

echo "Done."
