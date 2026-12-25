import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]


def test_postgres_image_has_the_resolved_digest_and_pgbackrest_checksum() -> None:
    dockerfile = (ROOT / "deploy/vm/postgres/Dockerfile").read_text()
    base = "postgres:19-alpine@sha256:6b82e2d3451fb17269ec8993e3aaad8e02f8d729c8c207a0a3cb83a3e938b6b8"
    assert dockerfile.count(f"FROM {base}") == 2
    assert 'LABEL org.bfx.postgresql.base-digest="sha256:6b82e2d3451fb17269ec8993e3aaad8e02f8d729c8c207a0a3cb83a3e938b6b8"' in dockerfile
    assert "ENV PGBACKREST_PG1_PATH=${PGDATA}" in dockerfile
    assert "PG_BACKREST_VERSION=2.60.1" in dockerfile
    assert "c6d8190fee982f0febdd2ca5ca112f83b4b0905ef9949e9cf64a46a6cc138026" in dockerfile
    assert "sha256sum -c" in dockerfile
    assert "meson setup" in dockerfile
    assert "ninja -C" in dockerfile
    assert re.search(r"^RUN .*pgbackrest.* version", dockerfile, re.MULTILINE)


def test_postgres_image_excludes_the_base_musl_loader_from_runtime_apk_packages() -> None:
    dockerfile = (ROOT / "deploy/vm/postgres/Dockerfile").read_text()
    assert r"name !~ /^ld-musl-.*\.so\.1$/" in dockerfile


def test_tracked_pgbackrest_config_contains_no_secret_options() -> None:
    config = (ROOT / "deploy/vm/pgbackrest/pgbackrest.conf").read_text()
    for option in ("repo1-s3-key=", "repo1-s3-key-secret=", "repo1-cipher-pass="):
        assert option not in config
    for option in (
        "repo1-type=s3", "repo1-path=/pgbackrest", "repo1-s3-region=auto",
        "repo1-s3-uri-style=path", "repo1-block=y", "repo1-bundle=y",
        "archive-async=y", "start-fast=y", "repo1-cipher-type=aes-256-cbc",
        "repo1-retention-full=4", "repo1-retention-diff=6",
        "log-level-file=off", "log-level-console=off", "log-level-stderr=off",
    ):
        assert option in config
    assert "pg1-path" not in config  # the image names its own cluster


def test_production_postgres_service_uses_archive_image_and_keeps_autoheal_separate() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.bot.yml").read_text())
    # The data services only: the application is deployed as bfx-app, never from here.
    assert set(compose["services"]) == {"postgres"}
    assert set(compose["volumes"]) == {"bfx_pgdata"}
    postgres = compose["services"]["postgres"]
    assert postgres["image"] == "bfx-postgres:19"
    assert compose["volumes"]["bfx_pgdata"]["external"] is True
    assert compose["volumes"]["bfx_pgdata"]["name"] == "bfx_pgdata_19"
    assert postgres["build"]["dockerfile"] == "deploy/vm/postgres/Dockerfile"
    # archive-async's orphaned archive-push must not be the postmaster's child.
    assert postgres["init"] is True
    # Only the database's own variables, never the application's runtime env.
    assert postgres["env_file"] == ".env.postgres.runtime"
    assert "archive_mode=on" in " ".join(postgres["command"])
    assert "archive_timeout=60s" in postgres["command"]
    assert "archive_command=pgbackrest --stanza=bfx archive-push %p" in " ".join(postgres["command"])
    # Slow-query detection: both libraries load at start, and auto_explain has a threshold
    # (without one it logs nothing).
    assert "shared_preload_libraries=pg_stat_statements,auto_explain" in postgres["command"]
    assert "auto_explain.log_min_duration=1s" in postgres["command"]
    assert any("/etc/pgbackrest/pgbackrest.conf" in item for item in postgres["volumes"])
    assert any("/etc/pgbackrest/conf.d" in item for item in postgres["volumes"])
    assert any("/var/spool/pgbackrest" in item for item in postgres["volumes"])
    assert "labels" not in postgres or postgres["labels"].get("autoheal") != "true"
