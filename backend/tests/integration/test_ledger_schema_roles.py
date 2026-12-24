"""Ledger S1-1 on clone PostgreSQL, including production-like default grants.

Mutation checks (one at a time; revert after each, then run this file on a new
clone):

* Skip ``_revoke_defaults('bfx_bot')`` in the migration role loop. The ACL
  assertion for immutable-table UPDATE fails under simulated default grants.
* Skip ``immutable_ledger_write`` creation when ``name == 'ledger_observation'``.
  The owner UPDATE and DELETE assertions fail.
* Remove ``uq_execution_resolution_quarantine`` from the frozen migration DDL
  after the autogenerate splice. The second quarantine resolution succeeds.
* Skip ``guard_ledger_scope_insert`` creation when
  ``name == 'submission_attempt_journal'``. The mismatched decision INSERT
  succeeds (its FK still points to a real decision).
* Drop ``guard_ledger_observation_accept_insert``. Stale and revision-mismatched
  accepted observations succeed.
* Drop the credit branch from ``guard_ledger_scope``. The credit member acceptance fails.
* Skip ``immutable_ledger_write`` on ``accepted_capital_basis_credit``. Its UPDATE succeeds.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, text

from bfx_funding_bot.modules.ledger.tables import LEDGER_TABLES
from tests.pg_templates import (
    LAST_REVERSIBLE_REVISION,
    alembic,
    stamp_realm,
    template_at,
)

from .test_trading_state_migration import _reset

pytestmark = pytest.mark.integration

_A = "00000000-0000-0000-0000-00000000a001"
_O = "00000000-0000-0000-0000-00000000a002"
_QID = "00000000-0000-0000-0000-00000000a011"
_B = "00000000-0000-0000-0000-00000000a003"
_P = "00000000-0000-0000-0000-00000000a004"
_D = "ledger-decision"
_D2 = "ledger-decision-unspent"
_T = "00000000-0000-0000-0000-00000000a005"
_Q = "00000000-0000-0000-0000-00000000a006"
_R = "00000000-0000-0000-0000-00000000a007"
_H = "00000000-0000-0000-0000-00000000a008"
_HC = "00000000-0000-0000-0000-00000000a009"
_C = "00000000-0000-0000-0000-00000000a010"


GENESIS_ACTOR = "migration b1c2d3e4f5a6 genesis"


def append_epoch(conn, authority: str, reason: str = "test") -> None:
    """The owner appends the next capital authority epoch (what the S1-7 switch did)."""
    conn.exec_driver_sql(
        "INSERT INTO capital_authority_epoch (epoch_seq, authority, set_at_ms, actor, reason) "
        f"SELECT max(epoch_seq) + 1, '{authority}', max(epoch_seq) + 1, 'test', '{reason}' "
        "FROM capital_authority_epoch")


def pre_switch(conn) -> None:
    """Make this clone the database the S1-7 switch had not yet happened on: the owner takes
    back the ``ledger`` row the genesis migration (``b1c2d3e4f5a6``) appends to an empty
    database, so the latest epoch is ``legacy`` again (the epoch table is insert-only to
    everyone but this explicit owner step). Tests of the pre-switch guards and of downgrades
    through ``f6a7b8c9d0e1`` (which refuses a switched database) start from it."""
    conn.exec_driver_sql("ALTER TABLE capital_authority_epoch DISABLE TRIGGER USER")
    conn.exec_driver_sql(
        f"DELETE FROM capital_authority_epoch WHERE actor = '{GENESIS_ACTOR}'")
    conn.exec_driver_sql("ALTER TABLE capital_authority_epoch ENABLE TRIGGER USER")
    assert conn.scalar(text(
        "SELECT authority FROM capital_authority_epoch ORDER BY epoch_seq DESC LIMIT 1"
    )) == "legacy"


def pre_switch_url(url: str) -> None:
    """``pre_switch`` on the database at ``url`` (before a downgrade through f6a7b8c9d0e1)."""
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            pre_switch(conn)
    finally:
        engine.dispose()


def _prepare(url: str) -> None:
    """Production-like default grants on the empty database, before any migration."""
    engine = create_engine(url)
    _reset(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "DO $$ BEGIN IF NOT EXISTS "
            "(SELECT FROM pg_roles WHERE rolname='bfx_webauth') "
            "THEN CREATE ROLE bfx_webauth; END IF; END $$"
        )
        conn.exec_driver_sql("GRANT USAGE ON SCHEMA public TO bfx_webauth")
        conn.exec_driver_sql(
            "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO bfx_webauth"
        )
    engine.dispose()


def _build(url: str) -> None:
    _prepare(url)
    alembic(url, "upgrade", "head")
    alembic(url, "check")
    stamp_realm(url, "ci")


# The tests that downgrade start from the last reversible revision, not head.
_build_reversible = template_at(LAST_REVERSIBLE_REVISION, _prepare)


def _realm(realm: bool) -> tuple[str, str]:
    """The realm column and its value, for a schema older than 545b2877e9bd (which dropped it)."""
    return ("deployment_environment, ", "'ci', ") if realm else ("", "")


def _has_realm_column(conn) -> bool:
    """Whether this database is older than 545b2877e9bd, so its rows still carry the realm."""
    return bool(conn.scalar(text(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = 'capital_command_clock' AND column_name = 'deployment_environment')"
    )))


def _has_attribution_columns(conn) -> bool:
    """Whether this database is older than dc9d9290c2c0, so a basis still records attribution."""
    return bool(conn.scalar(text(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = 'accepted_capital_basis_symbol' "
        "AND column_name = 'unattributed_credits')"
    )))


def _has_credit_history(conn) -> bool:
    """Whether this database is older than a7d3f1c94e28, so an observation still records the
    venue's credit history."""
    return bool(conn.scalar(text(
        "SELECT to_regclass('public.ledger_observation_credit_history') IS NOT NULL")))


def _other_account(conn) -> str:
    """A second exchange account, for the rows a scope guard must refuse."""
    other = str(uuid4())
    conn.exec_driver_sql(
        f"INSERT INTO exchange_accounts(id,venue,label) VALUES ('{other}','bitfinex','other')")
    return other


def _observation_sql(
    observation_id: str,
    query_id: str,
    *,
    accepted: bool,
    first: str = "digest",
    confirmation: str = "digest",
    accept_revision: int | None = None,
    complete: bool = True,
    finished_at_ms: int = 2,
    trades_complete: bool | None = None,
    legacy: bool = False,
    account: str = _A,
    realm: bool = False,
    credit_history: bool = False,
) -> str:
    state = str(accepted).lower()
    coverage = str(complete).lower()
    trades = coverage if trades_complete is None else str(trades_complete).lower()
    accepted_revision = 0 if accept_revision is None else accept_revision
    # ``legacy``: before d4e5f6a7b8c9 the header had no trade coverage.
    trade_column, trade_value = ("", "") if legacy else ("trades_complete, ", f"{trades}, ")
    realm_column, realm_value = _realm(realm)
    history_column, history_value = (
        ("credit_history_complete, ", f"{coverage}, ") if credit_history else ("", ""))
    return f"""INSERT INTO ledger_observation (
      id, query_id, exchange_account_id, {realm_column}schema_version,
      query_finished_at_ms, confirmation_finished_at_ms,
      accept_revision, wallets_complete, offers_complete,
      credits_complete, loans_complete, offer_history_complete,
      {history_column}{trade_column}first_digest, confirmation_digest, accepted, evidence)
      VALUES ('{observation_id}', '{query_id}', '{account}', {realm_value}1,
      {finished_at_ms}, {finished_at_ms + 1}, {accepted_revision}, {coverage}, {coverage},
      {coverage}, {coverage}, {coverage},
      {history_value}{trade_value}'{first}', '{confirmation}', {state}, '{{}}')"""


def _offer_sql(offer_id: str, venue_id: str, symbol: str) -> str:
    return f"""INSERT INTO ledger_observation_offer (
      id, observation_id, venue_offer_id, symbol, amount_original,
      amount_remaining, rate_observed, status, mts_created, raw)
      VALUES ('{offer_id}', '{_O}', '{venue_id}', '{symbol}',
      1, 1, true, 'ACTIVE', 1, '{{}}')"""


def _query_sql(
    query_id: str,
    query_revision: int,
    start_revision: int = 0,
    *,
    account: str = _A,
    started_at_ms: int = 1,
    realm: bool = False,
) -> str:
    realm_column, realm_value = _realm(realm)
    return f"""INSERT INTO ledger_observation_query (
      query_id, exchange_account_id, {realm_column}query_revision,
      started_at_ms, start_revision)
      VALUES ('{query_id}', '{account}', {realm_value}{query_revision},
              {started_at_ms}, {start_revision})"""


def _basis_sql(
    basis_id: str,
    observation_id: str,
    revision: int = 0,
    *,
    account: str = _A,
    high_water: int = 0,
    legacy: bool = False,
    realm: bool = False,
) -> str:
    # ``legacy``: the pre-d4e5f6a7b8c9 shape, which bound one policy revision.
    columns, values = (
        ("policy_revision_id, credit_cells_present", f"'{_P}', true")
        if legacy
        else ("attempt_seq_high_water", str(high_water))
    )
    realm_column, realm_value = _realm(realm)
    return f"""INSERT INTO accepted_capital_basis (
      id, exchange_account_id, {realm_column}observation_id,
      accepted, accept_revision, {columns},
      schema_version, digest, accepted_at_ms)
      VALUES ('{basis_id}', '{account}', {realm_value}'{observation_id}',
      true, {revision}, {values}, 1, 'basis-digest', 3)"""


def _member_sql(kind: str, venue_id: str, observation_id: str = _O) -> str:
    return f"""INSERT INTO quarantine_member
      (quarantine_id, source_kind, venue_object_id, observation_id, amount_at_join)
      VALUES ('{_Q}', '{kind}', '{venue_id}', '{observation_id}', 1)"""


@pytest.fixture
def ledger_db(pg_templates, pg_clone):
    url = pg_clone(pg_templates.template("ledger_s1_roles", _build))
    engine = create_engine(url)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def reversible_ledger_db(pg_templates, pg_clone):
    """``ledger_db`` at LAST_REVERSIBLE_REVISION, for the tests that downgrade from it."""
    url = pg_clone(pg_templates.template("ledger_s1_roles_reversible", _build_reversible))
    engine = create_engine(url)
    try:
        yield engine
    finally:
        engine.dispose()


def _seed(conn, *, old_member: bool = False, pre_verdict: bool = False) -> None:
    """Owner inserts one valid row per ledger table so row triggers are exercised."""
    # ``old_member``: the pre-d4e5f6a7b8c9 shape (no attempt cell, no trade evidence).
    cell_column = "" if old_member else "\n      cell_id,"
    cell_value = "" if old_member else "\n      'cell',"
    # The conservation columns arrived with a3b4c5d6e7f8; ``pre_verdict`` seeds before them.
    verdict = not (old_member or pre_verdict)
    verdict_column = ",\n      conservation,\n      lent_unexplained,\n      foreign_executed,\n      fill_conflicts" if verdict else ""
    verdict_value = ",\n      'baseline',\n      0,\n      0,\n      0" if verdict else ""
    # ``opened_revision`` arrived with e5f6a7b8c9d0 (after the old-member shape).
    revision_column = "" if old_member else "\n      opened_revision,"
    revision_value = "" if old_member else "\n      1,"
    # The realm column left with 545b2877e9bd; a database stopped before it still requires it.
    realm = _has_realm_column(conn)
    realm_column = "\n      deployment_environment," if realm else ""
    realm_value = "\n      'ci'," if realm else ""
    # The attribution columns left with dc9d9290c2c0; a database stopped before it requires them.
    attributed = _has_attribution_columns(conn)
    unattributed_column = "\n      unattributed_credits," if attributed else ""
    unattributed_value = "\n      0," if attributed else ""
    attribution_column = ", attribution_basis" if attributed else ""
    attribution_value = ", 'trade'" if attributed else ""
    has_history = _has_credit_history(conn)
    statements = (
        f"INSERT INTO exchange_accounts(id,venue,label) VALUES ('{_A}','bitfinex','ledger')",
        f"""INSERT INTO capital_policy_revisions(id,
      exchange_account_id,{realm_column}
      symbol,
      revision,
      schema_version,
      policy,
      digest,
      source)
      VALUES ('{_P}',
      '{_A}',{realm_value}
      'fUST',
      1,
      1,
      '{{}}',
      'p',
      '{{}}')""",
        f"""INSERT INTO capital_command_clock(exchange_account_id,{realm_column}
      revision)
      VALUES ('{_A}',{realm_value}
      0)""",
        _query_sql(_QID, 1, realm=realm),
        _observation_sql(_O, _QID, accepted=True, legacy=old_member, realm=realm,
                         credit_history=has_history),
        f"""INSERT INTO ledger_observation_wallet(observation_id,
      wallet_type,
      currency,
      available,
      balance)
      VALUES ('{_O}',
      'funding',
      'UST',
      10,
      10)""",
        _offer_sql(_H, "offer-1", "fUST"),
        f"""INSERT INTO ledger_observation_trade(observation_id, trade_id, symbol,
      venue_offer_id, amount, rate, period_days, mts_create)
      VALUES ('{_O}', 1, 'fUST', 'offer-1', 1, 0.0001, 2, 1)""",
        f"""INSERT INTO ledger_observation_credit(id,
      observation_id,
      venue_credit_id,
      source_kind,
      symbol,
      amount,
      status,
      raw)
      VALUES ('{_C}',
      '{_O}',
      'credit-1',
      'credit',
      'fUST',
      1,
      'ACTIVE',
      '{{}}')""",
        f"""INSERT INTO ledger_observation_offer_history(id,
      observation_id,
      venue_offer_id,
      symbol,
      amount_original,
      amount_remaining,
      rate_observed,
      status,
      mts_created,
      terminal_kind,
      occurred_at_ms,
      raw)
      VALUES ('{_H}',
      '{_O}',
      'offer-1',
      'fUST',
      1,
      0,
      true,
      'CANCELLED',
      1,
      'cancelled',
      3,
      '{{}}')""",
        *((f"""INSERT INTO ledger_observation_credit_history(id,
      observation_id,
      venue_credit_id,
      source_kind,
      symbol,
      amount,
      status,
      terminal_kind,
      occurred_at_ms,
      raw)
      VALUES ('{_HC}',
      '{_O}',
      'credit-1',
      'credit',
      'fUST',
      1,
      'CLOSED',
      'closed',
      3,
      '{{}}')""",) if has_history else ()),
        f"""INSERT INTO venue_offer_mirror(exchange_account_id,{realm_column}
      venue_offer_id,
      symbol,
      amount_original,
      amount_remaining,
      rate_observed,
      status,
      mts_created,
      last_accepted_observation_id,
      present_in_latest_accepted_snapshot)
      VALUES ('{_A}',{realm_value}
      'offer-1',
      'fUST',
      1,
      1,
      true,
      'ACTIVE',
      1,
      '{_O}',
      true)""",
        f"""INSERT INTO venue_credit_mirror(exchange_account_id,{realm_column}
      venue_credit_id,
      source_kind,
      symbol,
      amount,
      status,
      last_accepted_observation_id,
      present_in_latest_accepted_snapshot)
      VALUES ('{_A}',{realm_value}
      'credit-1',
      'credit',
      'fUST',
      1,
      'ACTIVE',
      '{_O}',
      true)""",
        _basis_sql(_B, _O, legacy=old_member, realm=realm),
        f"""INSERT INTO accepted_capital_basis_symbol(basis_id,
      symbol,
      available,
      offered,
      credits,{unattributed_column}
      foreign_offers{verdict_column})
      VALUES ('{_B}',
      'fUST',
      10,
      0,
      0,{unattributed_value}
      0{verdict_value})""",
        f"""INSERT INTO accepted_capital_basis_cell(basis_id,
      symbol,
      cell_id,
      amount)
      VALUES ('{_B}',
      'fUST',
      'cell',
      10)""",
        f"""INSERT INTO accepted_capital_basis_credit
      (basis_id, source_kind, venue_credit_id, symbol, amount{attribution_column})
      VALUES ('{_B}', 'credit', 'credit-1', 'fUST', 1{attribution_value})""",
        f"""INSERT INTO accepted_capital_basis_credit_cell
      (basis_id, source_kind, venue_credit_id, cell_id)
      VALUES ('{_B}', 'credit', 'credit-1', 'cell')""",
        f"""INSERT INTO execution_decisions(decision_id,
      account_id,
      exchange_account_id,{realm_column}
      reconcile_id,
      cell_id,
      symbol,
      signal_correlation_id,
      outcome,
      signal_rate,
      amount_usdt,
      duration_days,
      model_evidence,
      safety_result,
      execution_policy,
      service_version,
      config_hash,
      occurred_at_ms,
      recorded_at_ms)
      VALUES ('{_D}',
      'account',
      '{_A}',{realm_value}
      'r',
      'cell',
      'fUST',
      'signal',
      'submitted',
      0,
      1,
      2,
      '{{}}',
      '{{}}',
      'policy',
      'test',
      'hash',
      1,
      1)""",
        f"""INSERT INTO execution_decisions(decision_id,
      account_id,
      exchange_account_id,{realm_column}
      reconcile_id,
      cell_id,
      symbol,
      signal_correlation_id,
      outcome,
      signal_rate,
      amount_usdt,
      duration_days,
      model_evidence,
      safety_result,
      execution_policy,
      service_version,
      config_hash,
      occurred_at_ms,
      recorded_at_ms)
      VALUES ('{_D2}',
      'account',
      '{_A}',{realm_value}
      'r',
      'cell',
      'fUST',
      'signal-2',
      'submitted',
      0,
      1,
      2,
      '{{}}',
      '{{}}',
      'policy',
      'test',
      'hash',
      1,
      1)""",
        f"""INSERT INTO submission_attempt_journal(attempt_id,
      execution_decision_id,
      exchange_account_id,{realm_column}
      symbol,{cell_column}
      attempt_seq,
      normalized_payload,
      payload_sha256,
      basis_id,
      policy_revision_id,
      authorization_evidence,
      started_at_ms)
      VALUES ('{_T}',
      '{_D}',
      '{_A}',{realm_value}
      'fUST',{cell_value}
      1,
      '{{"amount": "1"}}',
      'hash',
      '{_B}',
      '{_P}',
      '{{}}',
      4)""",
        f"""INSERT INTO transport_outcome_journal(attempt_id,
      kind,
      venue_offer_id,
      completed_at_ms,
      evidence)
      VALUES ('{_T}',
      'ack',
      'offer-1',
      5,
      '{{}}')""",
        f"""INSERT INTO quarantine_opening(quarantine_id,
      exchange_account_id,{realm_column}
      symbol,
      intended_amount,
      opened_at_ms,{revision_column}
      evidence)
      VALUES ('{_Q}',
      '{_A}',{realm_value}
      'fUST',
      1,
      4,{revision_value}
      '{{}}')""",
        (
            f"""INSERT INTO quarantine_member(quarantine_id, venue_offer_id, observation_id,
      amount_at_join) VALUES ('{_Q}', 'offer-1', '{_O}', 1)"""
            if old_member
            else f"""INSERT INTO quarantine_member(quarantine_id,
      source_kind,
      venue_object_id,
      observation_id,
      amount_at_join)
      VALUES ('{_Q}',
      'offer',
      'offer-1',
      '{_O}',
      1)"""
        ),
        f"""INSERT INTO execution_resolution_journal(id,
      quarantine_id,
      exchange_account_id,{realm_column}
      symbol,
      action,
      venue_offer_id,
      observation_id,
      actor_kind,
      actor_id,
      resolved_at_ms,
      reason,
      evidence)
      VALUES ('{_R}',
      '{_Q}',
      '{_A}',{realm_value}
      'fUST',
      'bound_to_venue',
      'offer-1',
      '{_O}',
      'operator',
      'test',
      5,
      'test',
      '{{}}')""",
        f"""INSERT INTO accepted_capital_basis_attempt(basis_id,
      attempt_id,
      symbol,
      classification)
      VALUES ('{_B}',
      '{_T}',
      'fUST',
      'reflected')""",
        f"""INSERT INTO accepted_capital_basis_quarantine(basis_id,
      quarantine_id)
      VALUES ('{_B}',
      '{_Q}')""",
    )
    for statement in statements:
        if old_member and (
            "accepted_capital_basis_credit" in statement or "ledger_observation_trade" in statement
        ):
            continue
        conn.exec_driver_sql(statement)


@pytest.fixture
def seeded(ledger_db):
    with ledger_db.begin() as conn:
        _seed(conn)
    return ledger_db


@pytest.fixture
def reversible_seeded(reversible_ledger_db):
    with reversible_ledger_db.begin() as conn:
        _seed(conn)
    return reversible_ledger_db


def test_r6_source_attempt_unique_fk_and_nulls(seeded) -> None:
    statement = (
        "INSERT INTO quarantine_opening(quarantine_id, exchange_account_id, "
        "symbol, intended_amount, opened_at_ms, "
        "opened_revision, evidence, source_attempt_id) "
        "VALUES (:id, :a, 'fUST', 1, 5, 1, '{}', :source)"
    )
    with seeded.begin() as conn:
        conn.execute(text(statement), {"id": uuid4(), "a": _A, "source": _T})
        for _ in range(2):
            conn.execute(text(statement), {"id": uuid4(), "a": _A, "source": None})
    with (
        seeded.begin() as conn,
        pytest.raises(Exception, match="uq_quarantine_opening_source_attempt"),
    ):
        conn.execute(text(statement), {"id": uuid4(), "a": _A, "source": _T})
    with (
        seeded.begin() as conn,
        pytest.raises(Exception, match="fk_quarantine_opening_source_attempt"),
    ):
        conn.execute(text(statement), {"id": uuid4(), "a": _A, "source": uuid4()})
    with seeded.connect() as conn:
        for privilege in ("SELECT", "INSERT"):
            assert conn.scalar(
                text(
                    "SELECT has_column_privilege('bfx_bot','quarantine_opening',"
                    "'source_attempt_id',:p)"
                ),
                {"p": privilege},
            )


@pytest.mark.parametrize("field", ["account", "symbol"])
def test_r6_source_opening_cannot_cross_scope_or_symbol(seeded, field: str) -> None:
    other = str(uuid4())
    with seeded.begin() as conn:
        conn.execute(
            text("INSERT INTO exchange_accounts(id,venue,label) VALUES (:id,'bitfinex','other')"),
            {"id": other},
        )
    with (
        seeded.begin() as conn,
        pytest.raises(Exception, match="ledger quarantine source scope mismatch"),
    ):
        conn.execute(
            text(
                "INSERT INTO quarantine_opening(quarantine_id, exchange_account_id, "
                "symbol, intended_amount, opened_at_ms, "
                "opened_revision, evidence, source_attempt_id) "
                "VALUES (:id, :a, :symbol, 1, 5, 1, '{}', :source)"
            ),
            {
                "id": uuid4(),
                "a": other if field == "account" else _A,
                "symbol": "fUSD" if field == "symbol" else "fUST",
                "source": _T,
            },
        )


def test_r6_migration_round_trip(reversible_ledger_db) -> None:
    url = reversible_ledger_db.url.render_as_string(hide_password=False)
    alembic(url, "downgrade", "f6a7b8c9d0e1")
    with reversible_ledger_db.connect() as conn:
        assert "source_attempt_id" not in {
            column["name"] for column in inspect(conn).get_columns("quarantine_opening")
        }
        constraint = next(
            c
            for c in inspect(conn).get_check_constraints("accepted_capital_basis_attempt")
            if c["name"] == "ck_accepted_basis_attempt_classification"
        )
        assert "quarantined" not in constraint["sqltext"]
    alembic(url, "upgrade", "head")
    alembic(url, "check")
    with reversible_ledger_db.connect() as conn:
        assert "source_attempt_id" in {
            column["name"] for column in inspect(conn).get_columns("quarantine_opening")
        }
        index = next(
            i
            for i in inspect(conn).get_indexes("quarantine_opening")
            if i["name"] == "uq_quarantine_opening_source_attempt"
        )
        assert index["unique"]
        assert "IS NOT NULL" in str(index["dialect_options"]["postgresql_where"])


def test_r6_populated_downgrade_preserves_facts(reversible_seeded) -> None:
    with reversible_seeded.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO quarantine_opening(quarantine_id, exchange_account_id, "
                "deployment_environment, symbol, intended_amount, opened_at_ms, "
                "opened_revision, evidence, source_attempt_id) "
                "VALUES (:id, :a, 'ci', 'fUST', 1, 5, 1, '{}', :source)"
            ),
            {"id": uuid4(), "a": _A, "source": _T},
        )
    url = reversible_seeded.url.render_as_string(hide_password=False)
    pre_switch_url(url)  # the downgrade below the genesis starts pre-switch
    with pytest.raises(Exception, match="refuse downgrade with R6 quarantine facts"):
        alembic(url, "downgrade", "f6a7b8c9d0e1")


def test_immutable_rows_reject_update_delete_truncate(seeded) -> None:
    for table in LEDGER_TABLES:
        name = table.name
        if name in {"capital_command_clock", "venue_offer_mirror", "venue_credit_mirror"}:
            continue
        column = next(iter(table.primary_key.columns)).name
        for statement in (
            f"UPDATE {name} SET {column}={column}",
            f"DELETE FROM {name}",
            f"TRUNCATE {name} CASCADE",
        ):
            with (
                seeded.begin() as conn,
                pytest.raises(Exception, match="immutable ledger evidence"),
            ):
                conn.exec_driver_sql(statement)


def test_mirror_terminal_cannot_clear_or_reappear(seeded) -> None:
    for table, evidence, kind in (("venue_offer_mirror", _H, "cancelled"),):
        with seeded.begin() as conn:
            conn.exec_driver_sql(
                f"UPDATE {table} SET present_in_latest_accepted_snapshot=false, "
                f"terminal_evidence_id='{evidence}',terminal_kind='{kind}'"
            )
        for statement in (
            f"UPDATE {table} SET terminal_evidence_id=NULL,terminal_kind=NULL",
            f"UPDATE {table} SET present_in_latest_accepted_snapshot=true",
            f"DELETE FROM {table}",
            f"TRUNCATE {table} CASCADE",
        ):
            with seeded.begin() as conn, pytest.raises(Exception, match="immutable ledger"):
                conn.exec_driver_sql(statement)


def test_a_mirror_row_never_changes_scope(seeded) -> None:
    # The scope trigger would refuse first (no accepted observation in the new scope); this
    # proves the mirror's own rule underneath it.
    with seeded.begin() as conn:
        for table in ("venue_offer_mirror", "venue_credit_mirror"):
            conn.exec_driver_sql(f"ALTER TABLE {table} DISABLE TRIGGER guard_ledger_mirror_scope")
    for table in ("venue_offer_mirror", "venue_credit_mirror"):
        with (
            seeded.begin() as conn,
            pytest.raises(Exception, match="immutable ledger mirror scope"),
        ):
            conn.exec_driver_sql(f"UPDATE {table} SET exchange_account_id = '{uuid4()}'")


def test_duplicate_facts_and_scope_mismatch_fail(seeded) -> None:
    with seeded.begin() as conn:
        other = _other_account(conn)
        conn.exec_driver_sql(_offer_sql(str(uuid4()), "offer-other", "fEUR"))
        conn.exec_driver_sql(
            f"""INSERT INTO execution_resolution_journal(id,
      attempt_id,
      exchange_account_id,
      symbol,
      action,
      observation_id,
      actor_kind,
      actor_id,
      resolved_at_ms,
      reason,
      evidence)
      VALUES ('{uuid4()}',
      '{_T}',
      '{_A}',
      'fUST',
      'not_accepted',
      '{_O}',
      'operator',
      'test',
      6,
      'test',
      '{{}}')"""
        )
    cases = (
        (
            f"""INSERT INTO transport_outcome_journal(attempt_id,
      kind,
      completed_at_ms,
      evidence)
      VALUES ('{_T}',
      'unknown',
      6,
      '{{}}')""",
            "duplicate key",
        ),
        (
            f"""INSERT INTO execution_resolution_journal(id,
      quarantine_id,
      exchange_account_id,
      symbol,
      action,
      observation_id,
      actor_kind,
      actor_id,
      resolved_at_ms,
      reason,
      evidence)
      VALUES ('{uuid4()}',
      '{_Q}',
      '{_A}',
      'fUST',
      'not_accepted',
      '{_O}',
      'operator',
      'test',
      6,
      'test',
      '{{}}')""",
            "uq_execution_resolution_quarantine",
        ),
        (
            f"""INSERT INTO execution_resolution_journal(id,
      attempt_id,
      exchange_account_id,
      symbol,
      action,
      observation_id,
      actor_kind,
      actor_id,
      resolved_at_ms,
      reason,
      evidence)
      VALUES ('{uuid4()}',
      '{_T}',
      '{_A}',
      'fUST',
      'not_accepted',
      '{_O}',
      'operator',
      'test',
      7,
      'test',
      '{{}}')""",
            "uq_execution_resolution_attempt",
        ),
        (
            f"""INSERT INTO quarantine_member(quarantine_id,
      source_kind,
      venue_object_id,
      observation_id,
      amount_at_join)
      VALUES ('{_Q}',
      'offer',
      'offer-1',
      '{_O}',
      2)""",
            "duplicate key",
        ),
        (
            f"""INSERT INTO quarantine_member(quarantine_id,
      source_kind,
      venue_object_id,
      observation_id,
      amount_at_join)
      VALUES ('{_Q}',
      'offer',
      'offer-other',
      '{_O}',
      1)""",
            "ledger member scope mismatch",
        ),
        (
            f"""INSERT INTO submission_attempt_journal(attempt_id,
      execution_decision_id,
      exchange_account_id,
      symbol,
      cell_id,
      attempt_seq,
      normalized_payload,
      payload_sha256,
      basis_id,
      policy_revision_id,
      authorization_evidence,
      started_at_ms)
      VALUES ('{uuid4()}',
      '{_D2}',
      '{other}',
      'fUST',
      'cell',
      2,
      '{{"amount": "1"}}',
      'hash',
      '{_B}',
      '{_P}',
      '{{}}',
      4)""",
            "ledger decision scope mismatch",
        ),
        (
            f"""INSERT INTO execution_resolution_journal(id,
      attempt_id,
      exchange_account_id,
      symbol,
      action,
      observation_id,
      actor_kind,
      actor_id,
      resolved_at_ms,
      reason,
      evidence)
      VALUES ('{uuid4()}',
      '{_T}',
      '{other}',
      'fUST',
      'not_accepted',
      '{_O}',
      'operator',
      'test',
      6,
      'test',
      '{{}}')""",
            "ledger resolution scope mismatch",
        ),
    )
    for statement, message in cases:
        with seeded.begin() as conn, pytest.raises(Exception, match=message):
            conn.exec_driver_sql(statement)


def test_credit_and_loan_members_match_detail_and_scope(seeded) -> None:
    with seeded.begin() as conn:
        conn.exec_driver_sql(_member_sql("credit", "credit-1"))
        for kind, venue_id, table in (
            ("loan", "loan-detail", "ledger_observation_credit"),
        ):
            conn.exec_driver_sql(
                f"INSERT INTO {table} "
                f"(id, observation_id, venue_credit_id, source_kind, symbol, amount, status, raw) "
                f"VALUES ('{uuid4()}', '{_O}', '{venue_id}', '{kind}', 'fUST', 1, 'CLOSED', '{{}}')"
            )
            conn.exec_driver_sql(_member_sql(kind, venue_id))

    for kind, venue_id in (
        ("loan", "credit-1"),
        ("offer", "credit-1"),
        ("credit", "loan-detail"),
        ("credit", "absent"),
    ):
        with seeded.begin() as conn, pytest.raises(Exception, match="ledger member scope mismatch"):
            conn.exec_driver_sql(_member_sql(kind, venue_id))

    with seeded.begin() as conn:
        for symbol, account, venue_id in (
            ("fEUR", _A, "wrong-symbol"),
            ("fUST", _other_account(conn), "wrong-scope"),
        ):
            query_id, observation_id = str(uuid4()), str(uuid4())
            conn.exec_driver_sql(_query_sql(query_id, 2, account=account))
            conn.exec_driver_sql(
                _observation_sql(observation_id, query_id, accepted=False, account=account)
            )
            conn.exec_driver_sql(
                "INSERT INTO ledger_observation_credit "
                "(id, observation_id, venue_credit_id, source_kind, symbol, amount, status, raw) "
                f"VALUES ('{uuid4()}', '{observation_id}', '{venue_id}', 'credit', "
                f"'{symbol}', 1, 'ACTIVE', '{{}}')"
            )
            with (
                pytest.raises(Exception, match="ledger member scope mismatch"),
                conn.begin_nested(),
            ):
                conn.exec_driver_sql(_member_sql("credit", venue_id, observation_id))


def test_basis_credit_constraints_and_foreign_key(seeded) -> None:
    for statement, message in (
        (
            f"INSERT INTO accepted_capital_basis_credit "
            f"(basis_id, source_kind, venue_credit_id, symbol, amount) "
            f"VALUES ('{_B}', 'swap', 'bad-kind', 'fUST', 1)",
            "ck_accepted_basis_credit_kind",
        ),
        (
            f"INSERT INTO accepted_capital_basis_credit_cell "
            f"(basis_id, source_kind, venue_credit_id, cell_id) "
            f"VALUES ('{_B}', 'loan', 'missing', 'cell')",
            "fk_accepted_basis_credit_cell_credit",
        ),
    ):
        with seeded.begin() as conn, pytest.raises(Exception, match=message):
            conn.exec_driver_sql(statement)


def test_observation_pair_and_accepted_basis_are_enforced(seeded) -> None:
    other = str(uuid4())
    other_query = str(uuid4())
    with seeded.begin() as conn:
        other_account = _other_account(conn)
        conn.exec_driver_sql(_query_sql(other_query, 2))
        conn.exec_driver_sql(_observation_sql(other, other_query, accepted=False))
    with seeded.begin() as conn, pytest.raises(Exception, match="fk_accepted_basis_observation"):
        conn.exec_driver_sql(_basis_sql(str(uuid4()), other))
    with (
        seeded.begin() as conn,
        pytest.raises(Exception, match="ledger offer mirror scope mismatch"),
    ):
        conn.exec_driver_sql(
            f"UPDATE venue_offer_mirror SET last_accepted_observation_id='{other}'"
        )
    with (
        seeded.begin() as conn,
        pytest.raises(Exception, match="ledger credit mirror scope mismatch"),
    ):
        conn.exec_driver_sql(
            f"UPDATE venue_credit_mirror SET last_accepted_observation_id='{other}'"
        )
    with seeded.begin() as conn, pytest.raises(Exception, match="ledger basis scope mismatch"):
        conn.exec_driver_sql(_basis_sql(str(uuid4()), _O, account=other_account))
    with seeded.begin() as conn, pytest.raises(Exception, match="ledger basis scope mismatch"):
        conn.exec_driver_sql(_basis_sql(str(uuid4()), _O, revision=1))
    with seeded.begin() as conn, pytest.raises(Exception, match="ck_accepted_basis_high_water"):
        conn.exec_driver_sql(_basis_sql(str(uuid4()), _O, high_water=-1))
    query_ids = [str(uuid4()) for _ in range(3)]
    with seeded.begin() as conn:
        for revision, query_id in enumerate(query_ids, start=3):
            conn.exec_driver_sql(_query_sql(query_id, revision))
    with (
        seeded.begin() as conn,
        pytest.raises(Exception, match="ck_ledger_observation_matching_digest"),
    ):
        conn.exec_driver_sql(
            _observation_sql(
                str(uuid4()), query_ids[0], accepted=False, first="x", confirmation="y"
            )
        )
    with seeded.begin() as conn, pytest.raises(Exception, match="ck_ledger_observation_acceptance"):
        conn.exec_driver_sql(
            _observation_sql(str(uuid4()), query_ids[2], accepted=True, complete=False)
        )
    with seeded.begin() as conn, pytest.raises(Exception, match="ck_ledger_observation_acceptance"):
        conn.exec_driver_sql(
            _observation_sql(str(uuid4()), query_ids[2], accepted=True, trades_complete=False)
        )
    with seeded.begin() as conn, pytest.raises(Exception, match="ledger observation accept fence"):
        conn.exec_driver_sql(
            _observation_sql(str(uuid4()), query_ids[2], accepted=True, accept_revision=1)
        )
    with seeded.begin() as conn, pytest.raises(Exception, match="duplicate key"):
        conn.exec_driver_sql(_observation_sql(str(uuid4()), _QID, accepted=False))


def test_stale_query_and_interleaved_acceptance_fail(seeded) -> None:
    older_query = str(uuid4())
    newer_query = str(uuid4())
    with seeded.begin() as conn:
        conn.exec_driver_sql(_query_sql(older_query, 2))
        conn.exec_driver_sql(_query_sql(newer_query, 3, started_at_ms=2))
    # The first REST call may finish after the second query has already started.
    with seeded.begin() as conn, pytest.raises(Exception, match="ledger observation accept fence"):
        conn.exec_driver_sql(
            _observation_sql(str(uuid4()), older_query, accepted=True, finished_at_ms=5)
        )
    with seeded.begin() as conn:
        conn.exec_driver_sql(_observation_sql(str(uuid4()), newer_query, accepted=True))
    with seeded.begin() as conn, pytest.raises(Exception, match="ledger observation accept fence"):
        conn.exec_driver_sql(
            _observation_sql(str(uuid4()), older_query, accepted=True, finished_at_ms=5)
        )


def test_accept_revision_must_match_query_start_and_current_clock(seeded) -> None:
    query_id = str(uuid4())
    with seeded.begin() as conn:
        conn.exec_driver_sql(_query_sql(query_id, 2))
    with seeded.begin() as conn, pytest.raises(Exception, match="ledger observation accept fence"):
        conn.exec_driver_sql(
            _observation_sql(str(uuid4()), query_id, accepted=True, accept_revision=1)
        )
    with seeded.begin() as conn:
        conn.exec_driver_sql("UPDATE capital_command_clock SET revision=1")
    with seeded.begin() as conn, pytest.raises(Exception, match="ledger observation accept fence"):
        conn.exec_driver_sql(_observation_sql(str(uuid4()), query_id, accepted=True))
    # A command committed after the query started: the clock moved, so matching
    # the current clock alone must not accept an observation of the older query.
    with seeded.begin() as conn, pytest.raises(Exception, match="ledger observation accept fence"):
        conn.exec_driver_sql(
            _observation_sql(str(uuid4()), query_id, accepted=True, accept_revision=1)
        )
    started_at_one = str(uuid4())
    with seeded.begin() as conn:
        conn.exec_driver_sql(_query_sql(started_at_one, 3, start_revision=1))
    with seeded.begin() as conn, pytest.raises(Exception, match="ledger observation accept fence"):
        conn.exec_driver_sql(_observation_sql(str(uuid4()), started_at_one, accepted=True))
    with seeded.begin() as conn:
        conn.exec_driver_sql(
            _observation_sql(str(uuid4()), started_at_one, accepted=True, accept_revision=1)
        )


def test_observation_query_scope_mismatch_fails(seeded) -> None:
    query_id = str(uuid4())
    with seeded.begin() as conn:
        conn.exec_driver_sql(_query_sql(query_id, 2, account=_other_account(conn)))
    with (
        seeded.begin() as conn,
        pytest.raises(Exception, match="ledger observation query scope mismatch"),
    ):
        conn.exec_driver_sql(_observation_sql(str(uuid4()), query_id, accepted=False))


# f836fdee9bf3 (9d-7) left bfx_webauth nothing at head, not even USAGE on public: a name it
# cannot resolve fails before the privilege check.
_DENIED = {"bfx_bot": "permission denied", "bfx_webapi": "permission denied",
           "bfx_webauth": 'relation "ledger_observation" does not exist'}


def test_roles_are_read_only_or_exact_writer(seeded) -> None:  # noqa: C901
    with seeded.connect() as conn:
        for table in LEDGER_TABLES:
            name = table.name
            for role in ("bfx_webapi", "bfx_webauth"):
                assert not conn.scalar(
                    text("SELECT has_any_column_privilege(:r,:t,'INSERT')"), {"r": role, "t": name}
                )
                assert not conn.scalar(
                    text("SELECT has_any_column_privilege(:r,:t,'UPDATE')"), {"r": role, "t": name}
                )
                assert not conn.scalar(
                    text("SELECT has_table_privilege(:r,:t,'DELETE')"), {"r": role, "t": name}
                )
            assert not conn.scalar(
                text("SELECT has_table_privilege('bfx_bot',:t,'DELETE')"), {"t": name}
            )
            assert not conn.scalar(
                text("SELECT has_table_privilege('bfx_bot',:t,'TRUNCATE')"), {"t": name}
            )
            if name not in {"capital_command_clock", "venue_offer_mirror", "venue_credit_mirror"}:
                assert not conn.scalar(
                    text("SELECT has_any_column_privilege('bfx_bot',:t,'UPDATE')"), {"t": name}
                )
            assert conn.scalar(
                text("SELECT has_table_privilege('bfx_bot',:t,'INSERT')"), {"t": name}
            )
        for table in (
            "accepted_capital_basis_credit",
            "accepted_capital_basis_credit_cell",
            "ledger_observation_trade",
        ):
            for privilege in ("SELECT", "INSERT"):
                assert conn.scalar(
                    text("SELECT has_table_privilege('bfx_bot',:t,:p)"),
                    {"t": table, "p": privilege},
                )
            for privilege in ("UPDATE", "DELETE", "TRUNCATE"):
                assert not conn.scalar(
                    text("SELECT has_table_privilege('bfx_bot',:t,:p)"),
                    {"t": table, "p": privilege},
                )
    for role in ("bfx_bot", "bfx_webapi", "bfx_webauth"):
        for statement in (
            "UPDATE ledger_observation SET accepted=false",
            "DELETE FROM ledger_observation",
        ):
            with seeded.begin() as conn, pytest.raises(Exception, match=_DENIED[role]):
                conn.exec_driver_sql(f"SET LOCAL ROLE {role}")
                conn.exec_driver_sql(statement)
    # The grants hold as written once the ledger is the authority (f6a7b8c9d0e1).
    with seeded.begin() as conn:
        append_epoch(conn, "ledger", "role grants")
    with seeded.begin() as conn:
        conn.exec_driver_sql("SET LOCAL ROLE bfx_bot")
        conn.exec_driver_sql("UPDATE capital_command_clock SET revision=1")
        conn.exec_driver_sql("UPDATE venue_offer_mirror SET amount_remaining=2")
        conn.exec_driver_sql("UPDATE venue_credit_mirror SET amount=2")
        conn.exec_driver_sql(
            f"INSERT INTO accepted_capital_basis_credit "
            f"(basis_id, source_kind, venue_credit_id, symbol, amount) "
            f"VALUES ('{_B}', 'loan', 'loan-role', 'fUST', 1)"
        )
        conn.exec_driver_sql(
            f"INSERT INTO accepted_capital_basis_credit_cell "
            f"(basis_id, source_kind, venue_credit_id, cell_id) "
            f"VALUES ('{_B}', 'loan', 'loan-role', 'cell')"
        )
    for table in ("capital_command_clock", "venue_offer_mirror", "venue_credit_mirror"):
        for statement in (f"DELETE FROM {table}", f"TRUNCATE {table} CASCADE"):
            with seeded.begin() as conn, pytest.raises(Exception, match="permission denied"):
                conn.exec_driver_sql("SET LOCAL ROLE bfx_bot")
                conn.exec_driver_sql(statement)
    # The web API reads an allowlisted column set (c9d0e1f2a3b5); evidence stays denied.
    with seeded.begin() as conn:
        conn.exec_driver_sql("SET LOCAL ROLE bfx_webapi")
        conn.exec_driver_sql("SELECT id FROM ledger_observation")
    with seeded.begin() as conn, pytest.raises(Exception, match="permission denied"):
        conn.exec_driver_sql("SET LOCAL ROLE bfx_webapi")
        conn.exec_driver_sql("SELECT evidence FROM ledger_observation")
    with seeded.begin() as conn, pytest.raises(Exception, match=_DENIED["bfx_webauth"]):
        conn.exec_driver_sql("SET LOCAL ROLE bfx_webauth")
        conn.exec_driver_sql("SELECT id FROM ledger_observation")


def test_downgrade_removes_only_its_objects(reversible_ledger_db) -> None:
    url = reversible_ledger_db.url.render_as_string(hide_password=False)
    with reversible_ledger_db.connect() as conn:
        # d3e4f5a6b7c8 dropped the group at head unless another database still granted it
        # something (roles are cluster-wide); its downgrade recreates a missing group as this
        # database's own.
        survives = conn.scalar(
            text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='bfx_cutover_reader')"))
    reversible_ledger_db.dispose()
    pre_switch_url(url)
    alembic(url, "downgrade", "9a4d6e2c7b18")
    with create_engine(url).connect() as conn:
        assert not ({table.name for table in LEDGER_TABLES} & set(inspect(conn).get_table_names()))
        for function in (
            "reject_ledger_mutation",
            "guard_ledger_mirror",
            "guard_ledger_scope",
            "guard_ledger_observation_accept",
        ):
            assert not conn.scalar(
                text("SELECT EXISTS (SELECT 1 FROM pg_proc WHERE proname=:n)"), {"n": function}
            )
        # A group another database created survives; one this database created does not.
        assert conn.scalar(
            text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='bfx_cutover_reader')")
        ) is survives


def test_populated_ledger_refuses_downgrade(reversible_seeded) -> None:
    url = reversible_seeded.url.render_as_string(hide_password=False)
    reversible_seeded.dispose()
    pre_switch_url(url)
    with pytest.raises(Exception, match="refuse downgrade of populated ledger"):
        alembic(url, "downgrade", "9a4d6e2c7b18")


def test_corrective_downgrade_restores_offer_member_guard(reversible_ledger_db) -> None:
    url = reversible_ledger_db.url.render_as_string(hide_password=False)
    reversible_ledger_db.dispose()
    pre_switch_url(url)
    alembic(url, "downgrade", "b1e2d3a4c5f6")
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            assert "NEW.venue_offer_id" in conn.scalar(
                text("SELECT pg_get_functiondef('public.guard_ledger_scope()'::regprocedure)")
            )
            for column in ("policy_revision_id", "authorization_block", "credit_cells_present"):
                assert conn.scalar(
                    text(
                        "SELECT has_column_privilege('bfx_cutover_reader',"
                        "'accepted_capital_basis',:c,'SELECT')"
                    ),
                    {"c": column},
                )
            _seed(conn, old_member=True)
    finally:
        engine.dispose()


def test_attempt_cell_must_equal_its_decision_cell(seeded) -> None:
    statement = f"""INSERT INTO submission_attempt_journal(attempt_id, execution_decision_id,
      exchange_account_id, symbol, cell_id, attempt_seq,
      normalized_payload, payload_sha256, basis_id, policy_revision_id,
      authorization_evidence, started_at_ms)
      VALUES ('{uuid4()}', '{_D2}', '{_A}', 'fUST', '{{cell}}', 2, '{{{{"amount": "1"}}}}', 'hash',
      '{_B}', '{_P}', '{{{{}}}}', 4)"""
    with seeded.begin() as conn, pytest.raises(Exception, match="ledger decision scope mismatch"):
        conn.exec_driver_sql(statement.format(cell="other-cell"))
    with seeded.begin() as conn:
        conn.exec_driver_sql(statement.format(cell="cell"))


def test_manual_resolution_is_for_quarantines_only(seeded) -> None:
    with seeded.begin() as conn, pytest.raises(Exception, match="ck_execution_resolution_manual"):
        conn.exec_driver_sql(
            f"""INSERT INTO execution_resolution_journal(id, attempt_id, exchange_account_id,
      symbol, action, observation_id, actor_kind, actor_id,
      resolved_at_ms, reason, evidence)
      VALUES ('{uuid4()}', '{_T}', '{_A}', 'fUST', 'manual', '{_O}', 'operator',
      'test', 5, 'test', '{{}}')"""
        )
