"""An uncertainty resolution request cites a ledger observation, and only that (schema only).

``b8c9d0e1f2a4`` let a request cite a ledger observation instead of a reconcile event;
``e4f5a6b7c8d9`` closed the reconcile side: ``observation_id`` is NOT NULL, no role may write
``reconcile_event_seq`` or ``resolved_event_seq``, and the epoch trigger is gone;
``f5a6b7c8d9e0`` dropped the two columns, their CHECK branches and the guard's mention of
them. Each contract step's round trip is compared, catalog object by catalog object, with a
database built only to the revision before it.

Mutation checks (one at a time; revert after each):

* Skip ``e4f5a6b7c8d9``'s ``SET NOT NULL``. The observation-less row inserts (and ``alembic
  check`` reports the model's NOT NULL).
* Let ``ck_..._outcome_shape`` accept an applied request without ``processed_at_ms``.
* Drop ``observation_id`` from the guard's immutable list. The UPDATE succeeds.
* Keep ``reconcile_event_seq`` in ``f5a6b7c8d9e0``'s guard list. Every worker UPDATE fails
  (``record "new" has no field``).
* Drop the applied-requires-journal rule from the guard. The journal-less apply succeeds.
* Drop ``uq_execution_resolution_operator_request``. Two journal rows share a request.
* Skip ``e4f5a6b7c8d9``'s precondition. ``test_contract_refuses_a_request_with_pre_switch_
  evidence`` fails (the upgrade then fails on the NOT NULL instead, with another message).
* Skip one grant, or the trigger, in ``e4f5a6b7c8d9``'s downgrade: the round trip differs.
* Skip ``f5a6b7c8d9e0``'s precondition. ``test_drop_refuses_a_request_with_pre_switch_
  evidence`` fails (the columns are dropped with the row's evidence).
* Skip the evidence CHECK, or the guard, in ``f5a6b7c8d9e0``'s downgrade: the round trip differs.
* Make b8c9d0e1f2a4's downgrade skip its refusal. The populated downgrade succeeds.
"""

from __future__ import annotations

import asyncio
from functools import partial
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from bfx_funding_bot.modules.execution.operator_requests import insert_request
from bfx_funding_bot.modules.execution.uncertainty_tables import UncertaintyResolutionRequestRow
from tests.pg_templates import LAST_REVERSIBLE_REVISION, alembic, stamp_realm, upgrade_head_after_w3

from .test_ledger_schema_roles import (
    _A,
    _O,
    _build,
    _build_reversible,
    _has_realm_column,
    _realm,
    _seed,
    pre_switch,
    reversible_ledger_db,  # noqa: F401 - fixture re-export
)
from .test_trading_state_migration import _reset

pytestmark = pytest.mark.integration

_PREVIOUS = "a7b8c9d0e1f3"
_BEFORE_CONTRACT = "d3e4f5a6b7c8"
_CLOSED = "e4f5a6b7c8d9"
_TABLE = "uncertainty_resolution_requests"


@pytest.fixture
def seeded(pg_templates, pg_clone):
    yield from _seeded(pg_clone(pg_templates.template("ledger_s1_roles", _build)))


@pytest.fixture
def reversible_seeded(pg_templates, pg_clone):
    """``seeded`` at LAST_REVERSIBLE_REVISION, for the test that downgrades from it."""
    yield from _seeded(
        pg_clone(pg_templates.template("ledger_s1_roles_reversible", _build_reversible)))


def _seeded(url: str):
    engine = create_engine(url)
    with engine.begin() as conn:
        pre_switch(conn)  # the request evidence rule is tested across the switch
        _seed(conn)
    try:
        yield engine
    finally:
        engine.dispose()


def _request(
    *, seq: int | None = 7, observation: str | None = None, request_id=None, uncertainty=None,
    extra: str = "", extra_values: str = "", realm_column: bool = False,
) -> str:
    """``realm_column`` for a revision before 545b2877e9bd dropped the column."""
    column, value = _realm(realm_column)
    # The closed column is named only when it is set: naming it at all needs a grant.
    seq_column = "" if seq is None else " reconcile_event_seq,"
    seq_sql = "" if seq is None else f" {seq},"
    obs_sql = "NULL" if observation is None else f"'{observation}'"
    return f"""INSERT INTO {_TABLE}(request_id, exchange_account_id, {column}
      uncertainty_id, action,{seq_column} observation_id, requested_by, created_at_ms{extra})
      VALUES ('{request_id or uuid4()}', '{_A}', {value}'{uncertainty or uuid4()}',
      'mark_not_accepted',{seq_sql} {obs_sql}, 'op', 1000{extra_values})"""


def _ledger_request(conn, request_id=None) -> str:
    request_id = str(request_id or uuid4())
    conn.exec_driver_sql(_request(seq=None, observation=_O, request_id=request_id,
                                  realm_column=_has_realm_column(conn)))
    return request_id


def _quarantine(conn, quarantine: str | None = None) -> str:
    quarantine = quarantine or str(uuid4())
    column, value = _realm(_has_realm_column(conn))
    conn.exec_driver_sql(
        f"""INSERT INTO quarantine_opening(quarantine_id, exchange_account_id,
      {column}symbol, intended_amount, opened_at_ms, opened_revision, evidence)
      VALUES ('{quarantine}', '{_A}', {value}'fUST', 1, 4, 1, '{{}}')"""
    )
    return quarantine


def _journal(conn, request_id: str | None, *, quarantine: str | None = None) -> None:
    """A journal row resolving ``quarantine``; by default the one ``request_id`` names (the
    journal's foreign key to its request includes the subject, 5e820d6dc7da)."""
    if quarantine is None and request_id is not None:
        named = str(conn.scalar(text(
            "SELECT uncertainty_id FROM uncertainty_resolution_requests WHERE request_id = :r"),
            {"r": request_id}))
        exists = conn.scalar(text("SELECT count(*) FROM quarantine_opening WHERE quarantine_id = :q"),
                             {"q": named})
        quarantine = named if exists else _quarantine(conn, named)
    quarantine = quarantine or _quarantine(conn)
    request_sql = "NULL" if request_id is None else f"'{request_id}'"
    column, value = _realm(_has_realm_column(conn))
    conn.exec_driver_sql(
        f"""INSERT INTO execution_resolution_journal(id, quarantine_id, exchange_account_id,
      {column}symbol, action, observation_id, actor_kind, actor_id,
      operator_request_id, resolved_at_ms, reason, evidence)
      VALUES ('{uuid4()}', '{quarantine}', '{_A}', {value}'fUST', 'not_accepted', '{_O}',
      'operator', 'test', {request_sql}, 6, 'test', '{{}}')"""
    )


def _apply_as_bot(conn, request_id: str) -> None:
    conn.exec_driver_sql("SET LOCAL ROLE bfx_bot")
    conn.exec_driver_sql(
        f"UPDATE {_TABLE} SET state='applied', processed_at_ms=2000 WHERE request_id='{request_id}'"
    )


def test_a_request_cites_an_observation_and_never_a_reconcile_event(seeded) -> None:
    with seeded.begin() as conn:
        conn.exec_driver_sql(_request(seq=None, observation=_O))
    # Even the owner, whom no grant limits.
    for sql, refusal in (
        (_request(seq=None), "observation_id"),
        (_request(seq=7, observation=_O), 'column "reconcile_event_seq" .* does not exist'),
    ):
        with seeded.begin() as conn, pytest.raises(Exception, match=refusal):
            conn.exec_driver_sql(sql)


def test_insert_request_raises_an_evidence_violation(seeded) -> None:
    url = seeded.url.render_as_string(hide_password=False)
    values = {
        "request_id": uuid4(), "exchange_account_id": _A,
        "uncertainty_id": uuid4(), "action": "mark_not_accepted",
        "observation_id": None, "venue_offer_id": None, "decision": None, "reason": None,
        "requested_by": "op", "created_at_ms": 1,
    }

    async def run(values: dict[str, object]) -> bool:
        engine = create_async_engine(url)
        try:
            async with engine.connect() as conn, AsyncSession(bind=conn) as session:
                return await insert_request(session, UncertaintyResolutionRequestRow, values)
        finally:
            await engine.dispose()

    values["exchange_account_id"] = UUID(str(_A))
    # No observation (the request columns no longer name the reconcile event): an error, not
    # a taken pending slot (only that slot's ON CONFLICT answers False).
    with pytest.raises(IntegrityError, match="observation_id"):
        asyncio.run(run(values))
    assert asyncio.run(run({**values, "observation_id": UUID(str(_O))})) is True


def test_an_applied_request_meets_the_outcome_shape(seeded) -> None:
    with seeded.begin() as conn:
        ledger = _ledger_request(conn)
        _journal(conn, ledger)
    # The owner (no grant stops it) still meets the outcome-shape CHECK.
    for assignments in ("processed_at_ms=NULL", "processed_at_ms=2000, outcome_reason='x'"):
        with seeded.begin() as conn, pytest.raises(Exception, match="outcome_shape"):
            conn.exec_driver_sql(
                f"UPDATE {_TABLE} SET state='applied', {assignments} WHERE request_id='{ledger}'")
    with seeded.begin() as conn:
        _apply_as_bot(conn, ledger)
    with seeded.begin() as conn:
        assert conn.scalar(text(f"SELECT state FROM {_TABLE} WHERE request_id=:r"), {"r": ledger}) == (
            "applied"
        )


def test_guard_pins_observation_and_requires_a_journal_row(seeded) -> None:
    with seeded.begin() as conn:
        ledger = _ledger_request(conn)
    # The owner's only UPDATE is the transition out of ``requested``; the bot has no grant on
    # what the operator asked.
    with seeded.begin() as conn, pytest.raises(Exception, match="invalid uncertainty resolution transition"):
        conn.exec_driver_sql(f"UPDATE {_TABLE} SET requested_by='someone else'")
    with seeded.begin() as conn, pytest.raises(Exception, match="permission denied"):
        conn.exec_driver_sql("SET LOCAL ROLE bfx_bot")
        conn.exec_driver_sql(f"UPDATE {_TABLE} SET observation_id='{uuid4()}', state='rejected', "
                             "processed_at_ms=2, outcome_reason='x'")
    with seeded.begin() as conn, pytest.raises(Exception, match="without a journal row"):
        _apply_as_bot(conn, ledger)
    # A journal row citing a different request does not count.
    with seeded.begin() as conn:
        other = _ledger_request(conn)
        _journal(conn, other)
    with seeded.begin() as conn, pytest.raises(Exception, match="without a journal row"):
        _apply_as_bot(conn, ledger)
    with seeded.begin() as conn:
        _journal(conn, ledger)
    with seeded.begin() as conn:
        _apply_as_bot(conn, ledger)
    # A rejection never needs a journal row.
    with seeded.begin() as conn:
        third = _ledger_request(conn)
        conn.exec_driver_sql("SET LOCAL ROLE bfx_bot")
        conn.exec_driver_sql(
            f"UPDATE {_TABLE} SET state='rejected', processed_at_ms=2, outcome_reason='x' "
            f"WHERE request_id='{third}'"
        )


def test_journal_operator_request_is_unique_but_nullable(seeded) -> None:
    with seeded.begin() as conn:
        first, second = _ledger_request(conn), _ledger_request(conn)
        _journal(conn, first)
        _journal(conn, None)
        _journal(conn, None)  # NULLs never collide
        _journal(conn, second)
    with seeded.begin() as conn, pytest.raises(Exception, match="uq_execution_resolution_operator_request"):
        _journal(conn, first, quarantine=_quarantine(conn))


def test_no_runtime_role_writes_the_observation_and_no_epoch_gates_it(seeded) -> None:
    """The operator CLI's role inserts it (test_operator_privilege_allowlist); since
    36e59526f8cf the web API no longer does, and neither role may update it."""
    with seeded.connect() as conn:
        for role in ("bfx_webapi", "bfx_bot"):
            assert not conn.scalar(text(
                f"SELECT has_column_privilege('{role}','{_TABLE}','observation_id','INSERT, UPDATE')"
            )), role
    # No epoch gates the observation any more: the epoch row is irrelevant (this clone's latest
    # is ``legacy``, which the evidence epoch trigger would have refused).
    with seeded.begin() as conn:
        conn.exec_driver_sql(_request(seq=None, observation=_O))


# -- the contract steps, each against a database built only to the revision before it ----------

_CATALOG = {
    "column": f"""SELECT att.attname, format_type(att.atttypid, att.atttypmod), att.attnotnull,
        COALESCE((SELECT array_agg(CASE a.grantee WHEN 0 THEN 'PUBLIC'
                    ELSE pg_get_userbyid(a.grantee) END || ':' || a.privilege_type
                    || ':' || a.is_grantable ORDER BY 1)
                  FROM aclexplode(att.attacl) a), '{{}}')::text
        FROM pg_attribute att WHERE att.attrelid = 'public.{_TABLE}'::regclass
        AND att.attnum > 0 AND NOT att.attisdropped""",
    "table_acl": f"""SELECT CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END,
        a.privilege_type, a.is_grantable
        FROM pg_class c, aclexplode(c.relacl) a WHERE c.oid = 'public.{_TABLE}'::regclass""",
    "constraint": f"""SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint
        WHERE conrelid = 'public.{_TABLE}'::regclass""",
    "index": f"""SELECT indexrelid::regclass::text, pg_get_indexdef(indexrelid) FROM pg_index
        WHERE indrelid = 'public.{_TABLE}'::regclass""",
    "trigger": f"""SELECT tgname, pg_get_triggerdef(oid), tgenabled FROM pg_trigger
        WHERE tgrelid = 'public.{_TABLE}'::regclass AND NOT tgisinternal""",
    "function": """SELECT p.oid::regprocedure::text, pg_get_functiondef(p.oid),
        COALESCE((SELECT array_agg(CASE a.grantee WHEN 0 THEN 'PUBLIC'
                    ELSE pg_get_userbyid(a.grantee) END || ':' || a.privilege_type ORDER BY 1)
                  FROM aclexplode(p.proacl) a), '{}')::text
        FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace
        AND strpos(p.proname, 'uncertainty') > 0""",
}


def _catalog(url: str) -> dict[str, set[tuple[object, ...]]]:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return {kind: {tuple(row) for row in conn.exec_driver_sql(sql)}
                    for kind, sql in _CATALOG.items()}
    finally:
        engine.dispose()


def _build_at(revision: str, url: str) -> None:
    """``test_ledger_schema_roles._build``, stopped at ``revision``."""
    engine = create_engine(url)
    _reset(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='bfx_webauth') "
            "THEN CREATE ROLE bfx_webauth; END IF; END $$")
        conn.exec_driver_sql("GRANT USAGE ON SCHEMA public TO bfx_webauth")
        conn.exec_driver_sql(
            "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO bfx_webauth")
    engine.dispose()
    alembic(url, "upgrade", revision)
    stamp_realm(url, "ci")


def _at(pg_templates, pg_clone, revision: str) -> str:
    return pg_clone(pg_templates.template(f"request_evidence_{revision}", partial(_build_at, revision)))


@pytest.fixture
def before_contract(pg_templates, pg_clone) -> str:
    return _at(pg_templates, pg_clone, _BEFORE_CONTRACT)


@pytest.fixture
def closed(pg_templates, pg_clone) -> str:
    return _at(pg_templates, pg_clone, _CLOSED)


def test_contract_round_trip_restores_the_previous_catalog(before_contract, closed) -> None:
    before = _catalog(before_contract)
    head = _catalog(closed)
    # What the upgrade changes, and nothing else.
    epoch = "guard_uncertainty_request_evidence_epoch()"
    assert head["function"] < before["function"]
    assert {row[0] for row in before["function"] - head["function"]} == {epoch}
    assert head["trigger"] < before["trigger"]
    assert {row[0] for row in before["trigger"] - head["trigger"]} == {
        "uncertainty_request_evidence_epoch"}
    # PostgreSQL (18+) records a NOT NULL as a constraint too.
    assert head["constraint"] - before["constraint"] == {
        ("uncertainty_resolution_requests_observation_id_not_null", "NOT NULL observation_id")}
    assert before["constraint"] <= head["constraint"]
    assert (head["table_acl"], head["index"]) == (before["table_acl"], before["index"])
    columns_before = {row[0]: row[1:] for row in before["column"]}
    columns_head = {row[0]: row[1:] for row in head["column"]}
    changed = {name for name in columns_before if columns_before[name] != columns_head[name]}
    assert changed == {"observation_id", "reconcile_event_seq", "resolved_event_seq"}
    assert columns_head["observation_id"][1] is True  # NOT NULL
    assert columns_head["reconcile_event_seq"][2] == columns_head["resolved_event_seq"][2] == "{}"
    assert columns_before["reconcile_event_seq"][2] == "{bfx_webapi:INSERT:false}"
    assert columns_before["resolved_event_seq"][2] == "{bfx_bot:UPDATE:false}"
    # The downgrade restores the previous revision exactly; upgrading again restores it.
    alembic(closed, "downgrade", _BEFORE_CONTRACT)
    assert _catalog(closed) == before
    alembic(closed, "upgrade", _CLOSED)
    assert _catalog(closed) == head


def test_contract_refuses_a_request_with_pre_switch_evidence(before_contract) -> None:
    """A pre-switch applied request (both columns set; the CHECKs allow no other shape)."""
    engine = create_engine(before_contract)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                f"INSERT INTO exchange_accounts(id,venue,label) VALUES ('{_A}','bitfinex','x')")
            # The owner: the evidence epoch trigger exempts it.
            conn.exec_driver_sql(_request(seq=7, realm_column=True))
            conn.exec_driver_sql(
                f"UPDATE {_TABLE} SET state='applied', processed_at_ms=2, resolved_event_seq=8")
        with pytest.raises(Exception, match="refuse to close the pre-switch evidence columns: 1"):
            upgrade_head_after_w3(before_contract)
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == _BEFORE_CONTRACT
            assert conn.scalar(text(
                "SELECT count(*) FROM pg_trigger WHERE tgname = 'uncertainty_request_evidence_epoch'"
            )) == 1
    finally:
        engine.dispose()


def test_drop_round_trip_restores_the_closed_catalog(closed, reversible_ledger_db) -> None:  # noqa: F811
    before = _catalog(closed)
    head_url = reversible_ledger_db.url.render_as_string(hide_password=False)
    reversible_ledger_db.dispose()
    head = _catalog(head_url)
    dropped = {"reconcile_event_seq", "resolved_event_seq"}
    shape = "ck_uncertainty_resolution_requests_outcome_shape"
    # What the upgrade changes, and nothing else.
    assert {row[0] for row in before["column"]} - {row[0] for row in head["column"]} == dropped
    assert head["column"] < before["column"]
    assert {row[0] for row in before["constraint"] - head["constraint"]} == {
        shape, "ck_uncertainty_resolution_requests_evidence"}
    assert {row[0] for row in head["constraint"] - before["constraint"]} == {shape}
    assert {row[0] for row in before["function"] ^ head["function"]} == {
        "guard_uncertainty_resolution_request()"}
    assert not any(column in row[1] for row in head["function"] for column in dropped)
    assert (head["table_acl"], head["index"], head["trigger"]) == (
        before["table_acl"], before["index"], before["trigger"])
    # The downgrade restores the previous revision exactly; upgrading again restores where it
    # started (the last reversible revision; tests/pg_templates.py). The drift check runs at head.
    alembic(head_url, "downgrade", _CLOSED)
    assert _catalog(head_url) == before
    alembic(head_url, "upgrade", LAST_REVERSIBLE_REVISION)
    assert _catalog(head_url) == head
    upgrade_head_after_w3(head_url)
    alembic(head_url, "check")


def test_drop_refuses_a_request_with_pre_switch_evidence(closed) -> None:
    """Only a hand-changed schema lets a row carry the evidence; the drop still refuses it."""
    engine = create_engine(closed)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                f"INSERT INTO exchange_accounts(id,venue,label) VALUES ('{_A}','bitfinex','x')")
            conn.exec_driver_sql(f"ALTER TABLE {_TABLE} ALTER COLUMN observation_id DROP NOT NULL")
            conn.exec_driver_sql(_request(seq=7, realm_column=True))
        with pytest.raises(Exception, match="refuse to drop the pre-switch evidence columns: 1"):
            upgrade_head_after_w3(closed)
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == _CLOSED
            assert conn.scalar(text(f"SELECT count(reconcile_event_seq) FROM {_TABLE}")) == 1
    finally:
        engine.dispose()


def test_migration_round_trip_and_populated_downgrade(reversible_seeded) -> None:
    url = reversible_seeded.url.render_as_string(hide_password=False)
    with reversible_seeded.begin() as conn:
        _ledger_request(conn)
    reversible_seeded.dispose()
    with pytest.raises(Exception, match="refuse downgrade with ledger-evidence rows"):
        alembic(url, "downgrade", _PREVIOUS)
    with reversible_seeded.begin() as conn:
        conn.exec_driver_sql(f"ALTER TABLE {_TABLE} DISABLE TRIGGER uncertainty_resolution_request_no_delete")
        conn.exec_driver_sql(f"DELETE FROM {_TABLE}")
        conn.exec_driver_sql(f"ALTER TABLE {_TABLE} ENABLE TRIGGER uncertainty_resolution_request_no_delete")
    reversible_seeded.dispose()
    alembic(url, "downgrade", _PREVIOUS)
    with reversible_seeded.connect() as conn:
        columns = {c["name"]: c for c in inspect(conn).get_columns(_TABLE)}
        assert "observation_id" not in columns
        assert not columns["reconcile_event_seq"]["nullable"]
        assert "guard_uncertainty_request_evidence_epoch" not in set(
            conn.scalars(text("SELECT proname FROM pg_proc WHERE pronamespace='public'::regnamespace"))
        )
        assert "operator_request" not in " ".join(
            i["name"] for i in inspect(conn).get_indexes("execution_resolution_journal")
        )
        conn.rollback()
    reversible_seeded.dispose()
    upgrade_head_after_w3(url)
    alembic(url, "check")
    with reversible_seeded.connect() as conn:
        assert "observation_id" in {c["name"] for c in inspect(conn).get_columns(_TABLE)}
