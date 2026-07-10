"""
Day 6 [CRITICAL]: tests for scripts/backup_database.sh and
scripts/restore_database.sh. The live round-trip test actually runs
both scripts against the real docker-compose Postgres and verifies data
survives intact -- self-skips if docker compose / a live Postgres isn't
reachable (e.g. in a CI environment that provisions Postgres as a bare
service container, not via docker-compose, which these scripts are
specifically written against -- see RUNBOOK.md's Backup & Restore
section for why).
"""
from __future__ import annotations

import glob
import os
import shutil
import subprocess

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKUP_SCRIPT = os.path.join(PROJECT_ROOT, "scripts", "backup_database.sh")
RESTORE_SCRIPT = os.path.join(PROJECT_ROOT, "scripts", "restore_database.sh")


def test_backup_script_exists_and_is_executable():
    assert os.path.isfile(BACKUP_SCRIPT)
    assert os.access(BACKUP_SCRIPT, os.X_OK)


def test_restore_script_exists_and_is_executable():
    assert os.path.isfile(RESTORE_SCRIPT)
    assert os.access(RESTORE_SCRIPT, os.X_OK)


def test_backup_script_is_valid_bash_syntax():
    result = subprocess.run(["bash", "-n", BACKUP_SCRIPT], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_restore_script_is_valid_bash_syntax():
    result = subprocess.run(["bash", "-n", RESTORE_SCRIPT], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def _docker_compose_postgres_available() -> bool:
    if shutil.which("docker") is None:
        return False
    result = subprocess.run(
        ["docker", "compose", "exec", "-T", "postgres", "pg_isready", "-U", "postgres"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


@pytest.mark.skipif(not _docker_compose_postgres_available(), reason="docker compose Postgres not reachable")
def test_backup_then_restore_round_trip_preserves_data():
    """
    The actual rehearsed drill, made repeatable: back up the real dev
    database, restore into a scratch database, verify row counts match,
    clean up both the scratch database and the dump file this test
    creates (does not touch any dump a human may have created manually).
    """
    backup_dir = os.path.join(PROJECT_ROOT, "backups")
    pre_existing_dumps = set(glob.glob(os.path.join(backup_dir, "shopify_automation_*.dump")))

    backup_result = subprocess.run(
        ["bash", BACKUP_SCRIPT], cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=60
    )
    assert backup_result.returncode == 0, backup_result.stderr

    all_dumps = set(glob.glob(os.path.join(backup_dir, "shopify_automation_*.dump")))
    new_dumps = all_dumps - pre_existing_dumps
    assert len(new_dumps) == 1, f"expected exactly one new dump, found: {new_dumps}"
    dump_file = new_dumps.pop()

    target_db = "shopify_automation_test_restore_drill"
    try:
        restore_result = subprocess.run(
            ["bash", RESTORE_SCRIPT, dump_file, target_db],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert restore_result.returncode == 0, restore_result.stderr

        original_count = subprocess.run(
            [
                "docker", "compose", "exec", "-T", "postgres",
                "psql", "-U", "postgres", "-d", "shopify_automation",
                "-tAc", "SELECT COUNT(*) FROM products",
            ],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
        ).stdout.strip()

        restored_count = subprocess.run(
            [
                "docker", "compose", "exec", "-T", "postgres",
                "psql", "-U", "postgres", "-d", target_db,
                "-tAc", "SELECT COUNT(*) FROM products",
            ],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
        ).stdout.strip()

        assert original_count == restored_count
    finally:
        subprocess.run(
            [
                "docker", "compose", "exec", "-T", "postgres",
                "psql", "-U", "postgres", "-d", "postgres",
                "-c", f'DROP DATABASE IF EXISTS "{target_db}";',
            ],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
        )
        os.remove(dump_file)
