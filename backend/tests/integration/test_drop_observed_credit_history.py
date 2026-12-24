"""a7d3f1c94e28: the observed credit history goes; the credit mirror keeps its rows and guards.

On a disposable PostgreSQL built like production's host (web API with its exact allowlist), from
the previous revision with one row per ledger table.

Mutations (each in a copy of the migration; the named test fails):

* leave ``guard_ledger_mirror`` as it was: ``test_both_mirrors_still_update_and_keep_their_guards``
  (every credit mirror update fails on the missing column);
* leave ``guard_ledger_scope`` as it was: the migration's own function-body assertion;
* do not drop the credit mirror's ``ledger_seed_evidence`` trigger: the same mirror test;
* rebuild a CHECK without one of its clauses: ``test_the_checks_keep_every_other_clause``.
"""
from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError

from tests.pg_templates import alembic, stamp_realm

from .test_ledger_schema_roles import _A, _H, _O, _seed
from .test_webapi_privilege_allowlist import _build_prod_faithful

pytestmark = pytest.mark.integration

_REVISION = "a7d3f1c94e28"
_BEFORE = "dc9d9290c2c0"
_TABLE = "ledger_observation_credit_history"
_DROPPED = {
    "ledger_observation": {"credit_history_complete", "credit_history_pages"},
    "venue_credit_mirror": {"terminal_evidence_id", "terminal_kind"},
}


def _build_before(url: str) -> None:
    _build_prod_faithful(url, target=_BEFORE)
    stamp_realm(url, "ci")


@pytest.fixture
def before(pg_templates, pg_clone) -> Iterator[tuple[str, Engine]]:
    url = pg_clone(pg_templates.template("drop_credit_history_before", _build_before))
    engine = create_engine(url)
    with engine.begin() as conn:
        _seed(conn)
    try:
        yield url, engine
    finally:
        engine.dispose()


@pytest.fixture
def upgraded(before: tuple[str, Engine]) -> Engine:
    url, engine = before
    alembic(url, "upgrade", _REVISION)
    return engine


def _rows(conn, table: str) -> list[dict[str, object]]:
    return [{k: v for k, v in row.items() if k not in _DROPPED[table]}
            for row in conn.execute(text(f"SELECT * FROM {table}")).mappings()]


def _names(conn, table: str) -> set[str]:
    return set(conn.execute(text(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = :t"), {"t": table}).scalars())


def test_the_upgrade_keeps_the_rows_and_drops_the_history(before: tuple[str, Engine]) -> None:
    url, engine = before
    with engine.connect() as conn:
        assert all(columns <= _names(conn, table) for table, columns in _DROPPED.items())
        kept = {table: _rows(conn, table) for table in _DROPPED}
        assert all(len(rows) == 1 for rows in kept.values())

    alembic(url, "upgrade", _REVISION)

    with engine.connect() as conn:
        assert conn.scalar(text("SELECT to_regclass(:t)"), {"t": f"public.{_TABLE}"}) is None
        for table, columns in _DROPPED.items():
            assert not columns & _names(conn, table)
            assert _rows(conn, table) == kept[table]
    # ``check`` compares against head, whatever revision comes after this one.
    alembic(url, "upgrade", "head")
    alembic(url, "check")


def test_both_mirrors_still_update_and_keep_their_guards(upgraded: Engine) -> None:
    with upgraded.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE venue_credit_mirror SET present_in_latest_accepted_snapshot = false")
        conn.exec_driver_sql(
            "UPDATE venue_credit_mirror SET present_in_latest_accepted_snapshot = true")
        conn.exec_driver_sql(
            "INSERT INTO venue_credit_mirror (exchange_account_id, venue_credit_id, source_kind, "
            "symbol, amount, status, last_accepted_observation_id, "
            f"present_in_latest_accepted_snapshot) VALUES ('{_A}', 'c-new', 'credit', 'fUST', 1, "
            f"'active', '{_O}', true)")
        conn.exec_driver_sql(
            "UPDATE venue_offer_mirror SET present_in_latest_accepted_snapshot = false, "
            f"terminal_evidence_id = '{_H}', terminal_kind = 'cancelled'")
    for statement, message in (
        ("DELETE FROM venue_credit_mirror", "immutable ledger mirror deletion"),
        ("UPDATE venue_credit_mirror SET last_accepted_observation_id = gen_random_uuid()",
         "ledger credit mirror scope mismatch"),
        ("UPDATE venue_offer_mirror SET present_in_latest_accepted_snapshot = true",
         "immutable ledger terminal evidence"),
    ):
        with pytest.raises(DBAPIError, match=message), upgraded.begin() as conn:
            conn.exec_driver_sql(statement)


def test_the_checks_keep_every_other_clause(upgraded: Engine) -> None:
    with upgraded.connect() as conn:
        found = dict(conn.execute(text(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'public.ledger_observation'::regclass AND conname IN "
            "('ck_ledger_observation_acceptance', 'ck_ledger_observation_seed', "
            "'ck_ledger_observation_history_pages')")).tuples().all())
    assert len(found) == 3
    for column in ("wallets", "offers", "credits", "loans", "offer_history", "trades"):
        assert f"{column}_complete" in found["ck_ledger_observation_acceptance"]
    for column in ("accepted", "wallets_complete", "offer_history_complete", "trades_complete",
                   "trades_requested_start_ms", "history_requested_start_ms",
                   "history_oldest_mts_created", "offer_history_pages"):
        assert column in found["ck_ledger_observation_seed"]
    assert ">= 0" in found["ck_ledger_observation_history_pages"]


def test_a_function_that_reads_the_table_refuses_the_upgrade(before: tuple[str, Engine]) -> None:
    url, engine = before
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE FUNCTION public.reads_history() RETURNS bigint LANGUAGE plpgsql AS "
            f"$$ BEGIN RETURN (SELECT count(*) FROM {_TABLE}); END $$")
    with pytest.raises(RuntimeError, match=r"functions still read what is dropped: "
                                           r"public\.reads_history"):
        alembic(url, "upgrade", _REVISION)
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == _BEFORE
