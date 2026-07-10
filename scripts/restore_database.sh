#!/usr/bin/env bash
# Day 6 [CRITICAL]: restore a backup created by backup_database.sh.
#
# ALWAYS restores into an explicitly-named target database, never the
# live primary implicitly -- a restore drill or a real disaster
# recovery both want to verify into a fresh/scratch database first (or,
# in a genuine DR scenario, a deliberately-chosen replacement), not
# silently clobber whatever's currently running because a flag was
# forgotten. There is no "just restore over prod" default here on purpose.
#
# Usage: scripts/restore_database.sh <dump_file> <target_db_name>
set -euo pipefail

cd "$(dirname "$0")/.."

if [ $# -ne 2 ]; then
  echo "Usage: $0 <dump_file> <target_db_name>" >&2
  exit 1
fi

dump_file="$1"
target_db="$2"
POSTGRES_USER="${POSTGRES_USER:-postgres}"

if [ ! -f "$dump_file" ]; then
  echo "Error: dump file not found: ${dump_file}" >&2
  exit 1
fi

echo "Creating target database '${target_db}' if it doesn't already exist ..."
docker compose exec -T postgres psql -U "$POSTGRES_USER" -d postgres -c "CREATE DATABASE \"${target_db}\";" 2>/dev/null || true

echo "Restoring ${dump_file} into ${target_db} ..."
docker compose exec -T postgres pg_restore -U "$POSTGRES_USER" -d "$target_db" --clean --if-exists --no-owner < "$dump_file"

echo "Restore complete into '${target_db}'."
