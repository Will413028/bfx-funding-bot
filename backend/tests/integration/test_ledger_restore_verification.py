"""Ledger restore verification (restore_drill.py --restore-test) on real PostgreSQL clones.

SIMULATION NOTE: pgBackRest + R2 cannot run here. The restore point is simulated by cloning
one seeded template twice: the "restored" clone stays at the restore point, the "production"
clone keeps writing afterwards. Everything after that is the production code path: the bounds
script and the bounded COPY script through `psql` (the drill's own streaming runner), the
comparison, the drill's ledger bootstrap grants, and the image's boot check entry
(`python -m bfx_funding_bot.apps.restore_boot_check`).

Mutations, each applied alone to deploy/vm/pgbackrest/ledger_digest.py and reverted:

* drop the upper bound of a rule (``where`` -> ``TRUE``):
  ``test_production_ahead_of_the_restore_point_matches`` fails (ledger_digest_mismatch).
* drop the pending-attempt exclusion of transport_outcome_journal: the same test fails.
* compare resolutions with ``<=`` instead of ``<``:
  ``test_resolutions_naming_the_restored_latest_accepted_observation_are_not_compared`` fails.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import psycopg
import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from bfx_funding_bot.modules.trading import (
    CapitalPolicy,
    policy_digest,
    policy_payload,
    policy_schema_version,
)
from tests import pg_local

from .test_ledger_schema_roles import (
    _A,
    _B,
    _D2,
    _O,
    _P,
    _QID,
    _build,
    _has_realm_column,
    _observation_sql,
    _query_sql,
    _realm,
    _seed,
)

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[3]
PGBACKREST = ROOT / "deploy/vm/pgbackrest"

_D3 = "ledger-decision-3"
_T2 = "00000000-0000-0000-0000-00000000c002"  # attempt without an outcome at the restore point
_T3 = "00000000-0000-0000-0000-00000000c003"
_Q2 = "00000000-0000-0000-0000-00000000c011"
_O2 = "00000000-0000-0000-0000-00000000c012"
_B2 = "00000000-0000-0000-0000-00000000c013"
_P2 = "00000000-0000-0000-0000-00000000c014"


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


drill = _load("ledger_restore_verification_drill", PGBACKREST / "restore_drill.py")
ledger = drill._ledger


# ``realm``: the database is older than 545b2877e9bd, so its rows still carry the realm column
# (the drill reads such a copy before it rehearses the migration).
def _decision_sql(decision_id: str, *, realm: bool = False) -> str:
    column, value = _realm(realm)
    return (
        "INSERT INTO execution_decisions(decision_id, account_id, exchange_account_id, "
        f"{column}reconcile_id, cell_id, symbol, signal_correlation_id, outcome, "
        "signal_rate, amount_usdt, duration_days, model_evidence, safety_result, execution_policy, "
        "service_version, config_hash, occurred_at_ms, recorded_at_ms) "
        f"VALUES ('{decision_id}', 'account', '{_A}', {value}'r', 'cell', 'fUST', '{decision_id}', "
        "'submitted', 0, 1, 2, '{}', '{}', 'policy', 'test', 'hash', 1, 1)"
    )


def _attempt_sql(attempt_id: str, decision_id: str, seq: int, *, realm: bool = False) -> str:
    column, value = _realm(realm)
    return (
        "INSERT INTO submission_attempt_journal(attempt_id, execution_decision_id, "
        f"exchange_account_id, {column}symbol, cell_id, attempt_seq, "
        "normalized_payload, payload_sha256, basis_id, policy_revision_id, "
        "authorization_evidence, started_at_ms) "
        f"VALUES ('{attempt_id}', '{decision_id}', '{_A}', {value}'fUST', 'cell', {seq}, "
        f"'{{\"amount\": \"1.10\"}}', 'hash', '{_B}', '{_P}', '{{}}', {seq + 3})"
    )


def _outcome_sql(attempt_id: str) -> str:
    return (
        "INSERT INTO transport_outcome_journal(attempt_id, kind, venue_offer_id, "
        f"completed_at_ms, evidence) VALUES ('{attempt_id}', 'ack', 'offer-1', 9, '{{}}')"
    )


def restore_point(url: str) -> None:
    """The ledger at the restore point on a migrated database: one accepted observation +
    basis, every table filled, one attempt still without an outcome, the epoch ``ledger`` at
    ``epoch_seq`` 2 (the genesis row at head; the switch row on a database migrated before it)."""
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            _seed(conn)
            realm = _has_realm_column(conn)
            conn.exec_driver_sql(_decision_sql(_D3, realm=realm))
            conn.exec_driver_sql("UPDATE capital_command_clock SET revision = 1")  # the opening
            conn.exec_driver_sql(_attempt_sql(_T2, _D2, 2, realm=realm))
            conn.exec_driver_sql(
                "INSERT INTO capital_authority_epoch (epoch_seq, authority, set_at_ms, actor, "
                "reason) SELECT 2, 'ledger', 2, 'test', 'switch' WHERE (SELECT authority FROM "
                "capital_authority_epoch ORDER BY epoch_seq DESC LIMIT 1) <> 'ledger'"
            )
    finally:
        engine.dispose()


def _template(url: str) -> None:
    _build(url)
    restore_point(url)


def _production_moves_on(url: str) -> None:
    """Writes committed after the restore point: none may be compared."""
    with psycopg.connect(_libpq(url), autocommit=True) as conn:
        realm = conn.execute(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' "
            "AND table_name = 'capital_command_clock' "
            "AND column_name = 'deployment_environment'").fetchone() == (1,)
        column, value = _realm(realm)
        history = conn.execute(
            "SELECT to_regclass('public.ledger_observation_credit_history') IS NOT NULL"
        ).fetchone() == (True,)  # older than a7d3f1c94e28
        history_column, history_value = (
            ("credit_history_complete, ", "true, ") if history else ("", ""))
        conn.execute(_outcome_sql(_T2))  # the pending attempt's outcome arrives
        conn.execute(_attempt_sql(_T3, _D3, 3, realm=realm))
        conn.execute(_outcome_sql(_T3))
        conn.execute(
            "INSERT INTO ledger_observation_query (query_id, exchange_account_id, "
            f"{column}query_revision, started_at_ms, start_revision) "
            f"VALUES ('{_Q2}', '{_A}', {value}2, 10, 1)"
        )
        conn.execute(
            "INSERT INTO ledger_observation (id, query_id, exchange_account_id, "
            f"{column}schema_version, query_finished_at_ms, "
            "confirmation_finished_at_ms, accept_revision, wallets_complete, offers_complete, "
            "credits_complete, loans_complete, offer_history_complete, "
            f"{history_column}trades_complete, first_digest, confirmation_digest, accepted, evidence) VALUES "
            f"('{_O2}', '{_Q2}', '{_A}', {value}1, 11, 12, 1, true, true, true, true, true, "
            f"{history_value}true, 'd', 'd', false, '{{}}')"
        )
        conn.execute(
            "INSERT INTO ledger_observation_wallet(observation_id, wallet_type, currency, "
            f"available, balance) VALUES ('{_O2}', 'funding', 'UST', 11, 11)"
        )
        conn.execute("UPDATE capital_command_clock SET revision = 2")
        conn.execute(
            "INSERT INTO capital_authority_epoch (epoch_seq, authority, set_at_ms, actor, "
            "reason) VALUES (3, 'ledger', 3, 'test', 'later')"
        )


def _libpq(url: str) -> str:
    return make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)


def _psql(url: str) -> tuple[str, ...]:
    pg_bin = pg_local.find_pg_bin()
    assert pg_bin is not None
    return (str(pg_bin / "psql"), _libpq(url), "-X", "-qAt", "-F", "\t", "-v", "ON_ERROR_STOP=1")


def _bounds(url: str) -> Any:
    completed = subprocess.run(_psql(url), input=ledger.bounds_script(), capture_output=True,
                               text=True, check=False, timeout=120)
    assert completed.returncode == 0, completed.stderr
    return ledger.parse_bounds(completed.stdout)


def _digest(url: str, bounds: Any, *, restored: bool) -> Any:
    digest = ledger.StreamDigest(ledger.compared_tables(bounds))
    status, _ = drill._stream_command(_psql(url), input_text=ledger.digest_script(bounds, restored=restored, timeout_ms=60_000),
                                   timeout=120, consume=digest)
    assert status == 0
    return digest


def _verify(restored_url: str, production_url: str) -> dict[str, Any]:
    bounds = _bounds(restored_url)
    return ledger.compare(bounds, _digest(restored_url, bounds, restored=True),
                          _digest(production_url, bounds, restored=False))


def _superuser(url: str, *statements: str) -> None:
    """Change the restored copy behind the triggers (what a corrupt restore would look like)."""
    with psycopg.connect(_libpq(url), autocommit=True) as conn:
        conn.execute("SET session_replication_role = replica")
        for statement in statements:
            conn.execute(statement)


@pytest.fixture
def clusters(pg_templates, pg_clone) -> tuple[str, str]:
    template = pg_templates.template("ledger_restore_verification", _template)
    restored, production = pg_clone(template), pg_clone(template)
    _production_moves_on(production)
    return restored, production


def test_production_ahead_of_the_restore_point_matches(clusters) -> None:
    restored, production = clusters
    summary = _verify(restored, production)
    tables = summary["tables"]
    assert set(tables) == set(ledger.RULES) and summary["absent"] == []
    # Each table holds its restored rows only, although production holds more of most.
    assert tables["ledger_observation_query"]["count"] == 1
    assert tables["ledger_observation"]["count"] == 1
    assert tables["ledger_observation_wallet"]["count"] == 1
    assert tables["submission_attempt_journal"]["count"] == 2
    assert tables["transport_outcome_journal"]["count"] == 1  # T2's later outcome excluded
    assert tables["capital_authority_epoch"]["count"] == 2
    assert all(entry["count"] == entry["restored_total"] for name, entry in tables.items()
               if name not in ledger.PARTIAL_TABLES)
    [scope] = summary["scopes"]
    assert scope["exchange_account_id"] == _A and "deployment_environment" not in scope
    assert (scope["clock_revision"], scope["production_clock_revision"]) == (1, 2)
    assert (scope["query_revision"], scope["attempt_seq"], scope["opened_revision"]) == (1, 2, 1)
    assert summary["pending_attempts"] == 1 and summary["epoch_seq"] == 2
    assert summary["rows_compared"] == sum(entry["count"] for entry in tables.values())
    assert set(summary["mutable"]) == set(ledger.MUTABLE_TABLES)
    # Production really holds more: the bound is what makes the two comparable.
    with psycopg.connect(_libpq(production)) as conn:
        assert conn.execute("SELECT count(*) FROM transport_outcome_journal").fetchone() == (3,)
        assert conn.execute("SELECT count(*) FROM ledger_observation_wallet").fetchone() == (2,)


def _lendable(url: str) -> None:
    """A valid capital policy for fUST and the scope's head at it: the account can lend it."""
    policy = CapitalPolicy(enabled=True)
    payload = policy_payload(policy)
    with psycopg.connect(_libpq(url), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO capital_policy_revisions(id, exchange_account_id, symbol, revision, "
            "schema_version, policy, digest, source) VALUES (%s, %s, 'fUST', 2, %s, %s::jsonb, "
            "%s, '{}')",
            (_P2, _A, policy_schema_version(policy), json.dumps(payload), policy_digest(payload)),
        )
        conn.execute(
            "INSERT INTO capital_policy_heads(exchange_account_id, symbol, revision_id, revision) "
            "VALUES (%s, 'fUST', %s, 2)", (_A, _P2),
        )


def _accept_a_basis_without_credit_cells(url: str) -> None:
    """A second accepted observation whose basis is the shape written since cells stopped
    holding lent credits: ``schema_version`` 2, a credit row, no credit-cell row."""
    with psycopg.connect(_libpq(url), autocommit=True) as conn:
        conn.execute(_query_sql(_Q2, 2, 1, started_at_ms=10))
        conn.execute(_observation_sql(_O2, _Q2, accepted=True, accept_revision=1,
                                      finished_at_ms=11))
        conn.execute(
            "INSERT INTO ledger_observation_wallet(observation_id, wallet_type, currency, "
            f"available, balance) VALUES ('{_O2}', 'funding', 'UST', 9, 9)"
        )
        conn.execute(
            "INSERT INTO accepted_capital_basis (id, exchange_account_id, observation_id, "
            "accepted, accept_revision, attempt_seq_high_water, schema_version, digest, "
            f"accepted_at_ms) VALUES ('{_B2}', '{_A}', '{_O2}', true, 1, 2, 2, 'v2-digest', 12)"
        )
        conn.execute(
            "INSERT INTO accepted_capital_basis_symbol(basis_id, symbol, available, offered, "
            "credits, foreign_offers, conservation, lent_unexplained, "
            f"foreign_executed, fill_conflicts) VALUES ('{_B2}', 'fUST', 9, 0, 1, 0, "
            "'conserved', 0, 0, 0)"
        )
        conn.execute(
            "INSERT INTO accepted_capital_basis_credit (basis_id, source_kind, venue_credit_id, "
            f"symbol, amount) VALUES ('{_B2}', 'credit', 'credit-1', 'fUST', 1)"
        )


def test_a_basis_without_credit_cells_after_one_with_them_matches(pg_templates, pg_clone) -> None:
    """The release that stops attributing credits to cells leaves both shapes in one ledger:
    the older basis keeps its credit-cell rows, the newer one has none. The row-by-row
    comparison covers both, and the boot check reads the newer one."""
    template = pg_templates.template("ledger_restore_verification", _template)
    restored, production = pg_clone(template), pg_clone(template)
    for url in (restored, production):
        _lendable(url)
        _accept_a_basis_without_credit_cells(url)
    tables = _verify(restored, production)["tables"]
    assert tables["accepted_capital_basis"]["count"] == 2
    assert tables["accepted_capital_basis_credit"]["count"] == 2
    assert tables["accepted_capital_basis_credit_cell"]["count"] == 1  # the older basis only
    assert tables["accepted_capital_basis_cell"]["count"] == 1
    completed = _boot_check(_verifier_url(restored))
    assert completed.returncode == 0, completed.stdout + completed.stderr
    [scope] = ledger.parse_boot(completed.stdout, _bounds(restored))["scopes"]
    assert scope["basis_id"] == _B2
    assert [(read["symbol"], read["cell_id"], read["basis_id"]) for read in scope["reads"]] == [
        ("fUST", "boot-check", _B2)]
    # A newer basis the restore lacks a row of is still a mismatch.
    _superuser(restored, f"DELETE FROM accepted_capital_basis_credit WHERE basis_id = '{_B2}'")
    with pytest.raises(ledger.LedgerVerificationError, match=r"^ledger_digest_mismatch$") as exc:
        _verify(restored, production)
    assert exc.value.detail == ("accepted_capital_basis_credit",)


def test_resolutions_naming_the_restored_latest_accepted_observation_are_not_compared(
    clusters,
) -> None:
    restored, production = clusters
    summary = _verify(restored, production)
    # The seeded resolution names the restored latest accepted observation: not compared...
    assert summary["tables"]["execution_resolution_journal"]["count"] == 0
    assert summary["tables"]["execution_resolution_journal"]["restored_total"] == 1
    # ...so production may hold a different set of them (an operator may still add one).
    _superuser(production, "DELETE FROM execution_resolution_journal")
    assert _verify(restored, production)["tables"]["execution_resolution_journal"]["count"] == 0


@pytest.mark.parametrize(("statement", "table"), [
    ("UPDATE ledger_observation_wallet SET balance = 10.0", "ledger_observation_wallet"),
    ("DELETE FROM ledger_observation_trade", "ledger_observation_trade"),
    ("UPDATE submission_attempt_journal SET payload_sha256 = 'other' WHERE attempt_seq = 1",
     "submission_attempt_journal"),
    ("DELETE FROM accepted_capital_basis_cell", "accepted_capital_basis_cell"),
    ("UPDATE capital_authority_epoch SET reason = 'other' WHERE epoch_seq = 1",
     "capital_authority_epoch"),
])
def test_a_restored_row_that_differs_within_the_bound_is_a_mismatch(
    clusters, statement: str, table: str,
) -> None:
    restored, production = clusters
    _superuser(restored, statement)
    with pytest.raises(ledger.LedgerVerificationError, match=r"^ledger_digest_mismatch$") as exc:
        _verify(restored, production)
    assert exc.value.detail == (table,)


def test_a_production_row_inside_the_bound_that_the_restore_lacks_is_a_mismatch(clusters) -> None:
    restored, production = clusters
    with psycopg.connect(_libpq(production), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO ledger_observation_wallet(observation_id, wallet_type, currency, "
            f"available, balance) VALUES ('{_O}', 'funding', 'BTC', 1, 1)"
        )
    with pytest.raises(ledger.LedgerVerificationError, match=r"^ledger_digest_mismatch$") as exc:
        _verify(restored, production)
    assert exc.value.detail == ("ledger_observation_wallet",)


def test_a_restored_clock_ahead_of_production_fails(clusters) -> None:
    restored, production = clusters
    _superuser(restored, "UPDATE capital_command_clock SET revision = 9")
    with pytest.raises(ledger.LedgerVerificationError, match=r"^ledger_ahead_of_production$"):
        _verify(restored, production)


@pytest.mark.parametrize(("statement", "check"), [
    ("UPDATE capital_command_clock SET revision = 0", "clock_behind"),
    (f"UPDATE venue_offer_mirror SET last_accepted_observation_id = '{_QID}'",
     "venue_offer_mirror_orphans"),
])
def test_an_inconsistent_restored_copy_fails(clusters, statement: str, check: str) -> None:
    restored, production = clusters
    _superuser(restored, statement)
    with pytest.raises(ledger.LedgerVerificationError, match=r"^ledger_restored_inconsistent$") as exc:
        _verify(restored, production)
    assert exc.value.detail == (check,)


def test_a_bound_rule_that_drops_restored_rows_fails_closed(
    clusters, monkeypatch: pytest.MonkeyPatch,
) -> None:
    restored, production = clusters
    rule = ledger.RULES["ledger_observation_wallet"]
    monkeypatch.setitem(ledger.RULES, "ledger_observation_wallet",
                        ledger.Rule(rule.join, "q.query_revision < b.q_obs", rule.bound))
    with pytest.raises(ledger.LedgerVerificationError, match=r"^ledger_bound_invalid$") as exc:
        _verify(restored, production)
    assert exc.value.detail == ("ledger_observation_wallet",)


def test_the_epoch_must_be_the_ledger(clusters) -> None:
    restored, production = clusters
    _superuser(restored, "DELETE FROM capital_authority_epoch WHERE epoch_seq = 2")
    with pytest.raises(ledger.LedgerVerificationError, match=r"^ledger_authority_not_ledger$"):
        _verify(restored, production)


# --------------------------------------------------------------------------- boot check


def _verifier_url(restored: str) -> str:
    """The drill's own ephemeral role (its bootstrap SQL), as the boot check connects."""
    resources = drill.build_restore_resources(
        backup_label="20261001-031700F", target_time=None, run_id=drill._new_run_id(),
        database_name=make_url(restored).database)
    password = drill._new_password()

    def runner(command: tuple[str, ...], *, input_text: str | None = None,
               timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        with psycopg.connect(_libpq(restored), autocommit=True) as conn:
            conn.execute(input_text)
        return subprocess.CompletedProcess(command, 0, "", "")

    bootstrap = drill.RestoreDrill(command_runner=runner)
    bootstrap._deadline = drill.time.monotonic() + 600
    bootstrap._bootstrap_role(resources, password)
    return make_url(restored).set(
        drivername="postgresql+asyncpg", username=resources.verify_role, password=password,
    ).render_as_string(hide_password=False)


def _boot_check(database_url: str) -> subprocess.CompletedProcess[str]:
    """Exactly how the drill runs it: the image's module, only the verifier's DATABASE_URL."""
    return subprocess.run(
        [sys.executable, "-m", drill._commands.BOOT_CHECK_MODULE],
        cwd=ROOT / "backend", env={**os.environ, "DATABASE_URL": database_url},
        capture_output=True, text=True, check=False, timeout=300,
    )


def test_boot_check_accepts_the_restored_copy_with_the_drill_grants_only(clusters) -> None:
    restored, _ = clusters
    completed = _boot_check(_verifier_url(restored))
    assert completed.returncode == 0, completed.stdout + completed.stderr
    boot = ledger.parse_boot(completed.stdout, _bounds(restored))
    assert (boot["authority"], boot["realm"]) == ("ledger", "ci")
    [scope] = boot["scopes"]
    assert scope["basis_id"] == _B
    assert [(read["symbol"], read["cell_id"], read["basis_id"]) for read in scope["reads"]] == [
        ("fUST", "cell", _B)]


def _reads(completed: subprocess.CompletedProcess[str], restored: str) -> list[tuple[Any, ...]]:
    assert completed.returncode == 0, completed.stdout + completed.stderr
    [scope] = ledger.parse_boot(completed.stdout, _bounds(restored))["scopes"]
    return [(read["symbol"], read["cell_id"], read["basis_id"], read["result"])
            for read in scope["reads"]]


def test_boot_check_reads_a_symbol_whose_capital_is_all_lent(clusters) -> None:
    """A basis names a cell only while that cell has an offer resting. With none, a symbol
    the account can lend is still read once, under the probe cell id, and the drill accepts
    that report."""
    restored, _ = clusters
    _lendable(restored)
    _superuser(restored, "DELETE FROM accepted_capital_basis_cell")
    [read] = _reads(_boot_check(_verifier_url(restored)), restored)
    assert read[:3] == ("fUST", "boot-check", _B)


def test_boot_check_probe_reports_a_pending_query(clusters) -> None:
    """The restore point fell inside an observation cycle: the probe read says so."""
    restored, _ = clusters
    _lendable(restored)
    _superuser(restored, "DELETE FROM accepted_capital_basis_cell")
    with psycopg.connect(_libpq(restored), autocommit=True) as conn:
        conn.execute(_query_sql(_Q2, 2, 1, started_at_ms=10))
    assert _reads(_boot_check(_verifier_url(restored)), restored) == [
        ("fUST", "boot-check", None, "blocked:snapshot_query_pending")]


def test_boot_check_does_not_read_a_wallet_symbol_that_cannot_lend(clusters) -> None:
    """No cell row and no capital policy (a dust wallet): nothing to read. Reading it would
    refuse a healthy copy whenever the newest query is pending, since the reader answers
    with the missing policy before it looks at the query."""
    restored, _ = clusters
    _superuser(restored, "DELETE FROM accepted_capital_basis_cell")
    with psycopg.connect(_libpq(restored), autocommit=True) as conn:
        conn.execute(_query_sql(_Q2, 2, 1, started_at_ms=10))
    assert _reads(_boot_check(_verifier_url(restored)), restored) == []


def test_boot_check_refuses_a_restored_copy_that_is_not_on_the_ledger(clusters) -> None:
    restored, _ = clusters
    _superuser(restored, "DELETE FROM capital_authority_epoch WHERE epoch_seq = 2")
    completed = _boot_check(_verifier_url(restored))
    assert completed.returncode == 3
    assert json.loads(completed.stdout.splitlines()[-1]) == {"error": "boot_authority_not_ledger"}
    assert ledger.boot_failure_code(completed.stdout) == "boot_authority_not_ledger"


def test_boot_check_refuses_a_ledger_epoch_from_an_unknown_writer(clusters) -> None:
    """The Bitfinex bot's epoch guard: only the genesis migration or the S1-7 switch writes it."""
    restored, _ = clusters
    _superuser(restored, "INSERT INTO capital_authority_epoch "
               "(epoch_seq, authority, set_at_ms, actor, reason) "
               "SELECT max(epoch_seq) + 1, 'ledger', 9, 'by hand', 'test' "
               "FROM capital_authority_epoch")
    completed = _boot_check(_verifier_url(restored))
    assert completed.returncode == 3
    assert json.loads(completed.stdout.splitlines()[-1]) == {"error": "boot_epoch_writer_unknown"}
    assert ledger.boot_failure_code(completed.stdout) == "boot_epoch_writer_unknown"


def test_boot_check_role_cannot_write(clusters) -> None:
    restored, _ = clusters
    url = make_url(_verifier_url(restored)).set(drivername="postgresql")
    with (psycopg.connect(url.render_as_string(hide_password=False), autocommit=True) as conn,
          pytest.raises(psycopg.errors.ReadOnlySqlTransaction)):
        conn.execute("UPDATE capital_command_clock SET revision = revision")


# --------------------------------------------------------------------------- migration rehearsal


def test_the_rehearsal_migrates_the_copy_as_its_owner_and_boots_the_candidate_on_it(
    clusters, tmp_path: Path,
) -> None:
    """``RestoreDrill._rehearse`` against the restored clone, with only docker simulated: the
    owner password SQL and the regrant run on PostgreSQL, the "candidate image" is this
    checkout's own ``alembic upgrade head`` (over TCP, with the DATABASE_URL the drill wrote for
    the migrator) and its boot check module. The copy is at head, so nothing migrates: the
    monthly case, and every release's plumbing."""
    restored, _ = clusters
    url = make_url(restored)
    owner = f"bfx_rehearsal_owner_{drill.secrets.token_hex(4)}"
    resources = drill.build_restore_resources(
        backup_label="20261001-031700F", target_time=None, run_id=drill._new_run_id(),
        database_name=url.database)
    resources = dataclasses.replace(resources, sql_admin_role=owner)
    candidate = f"sha256:{'c' * 64}"
    verifier_password = drill._new_password()
    seen: list[tuple[str, ...]] = []

    def runner(command: tuple[str, ...], *, input_text: str | None = None,
               timeout: float | None = None, env: Any = None) -> subprocess.CompletedProcess[str]:
        seen.append(command)
        if command[:3] == ("docker", "image", "ls"):
            return subprocess.CompletedProcess(
                command, 0, f"{drill._commands.BACKEND_REPOSITORY}\t{candidate}\n", "")
        if command[:2] == ("docker", "exec") and "-F" in command:  # bounds: psql -At, tabs
            return subprocess.run(_psql(restored), input=input_text, capture_output=True,
                                  text=True, check=False, timeout=120)
        if command[:2] == ("docker", "exec"):  # the admin on the copy's socket
            with psycopg.connect(_libpq(restored), autocommit=True) as conn:
                conn.execute(input_text)
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[-3:] == ("/app/.venv/bin/alembic", "upgrade", "head"):
            env_file = Path(command[command.index("--env-file") + 1])
            [line] = env_file.read_text().splitlines()
            target = line.removeprefix("DATABASE_URL=").replace(
                f"@{resources.container_name}:5432/", f"@{url.host}:{url.port}/")
            assert make_url(target).username == owner
            return subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT / "backend",
                env={**os.environ, "DATABASE_URL": target}, capture_output=True, text=True,
                check=False, timeout=300)
        if command[-2:] == ("-m", drill._commands.BOOT_CHECK_MODULE):
            assert command[-3] == candidate
            return _boot_check(url.set(drivername="postgresql+asyncpg",
                                       username=resources.verify_role,
                                       password=verifier_password).render_as_string(
                                           hide_password=False))
        return subprocess.run(command, capture_output=True, text=True, check=False,
                              timeout=timeout)  # git rev-parse HEAD of this checkout

    _superuser(restored, f'CREATE ROLE "{owner}" LOGIN SUPERUSER')
    migrator = drill._Migrator()
    try:
        rehearsal_drill = drill.RestoreDrill(command_runner=runner)
        rehearsal_drill._deadline = drill.time.monotonic() + 600
        rehearsal_drill._bootstrap_role(resources, verifier_password)
        rehearsal = rehearsal_drill._rehearse(resources, tmp_path / "verifier.env", migrator)
    finally:
        _superuser(restored, f'DROP ROLE IF EXISTS "{owner}"')
        if migrator.env_path is not None:  # the drill's cleanup unlinks it after a run
            migrator.env_path.unlink(missing_ok=True)
    head = list(_bounds(restored).migration_heads)
    assert rehearsal["migration_heads_before"] == rehearsal["migration_heads_after"] == head
    assert (rehearsal["candidate_image_digest"], rehearsal["boot_scopes"]) == (candidate, 1)
    assert re.fullmatch(r"[0-9a-f]{40}", str(rehearsal["source_revision"]))
    assert migrator.started and migrator.env_path is not None
    assert any(command[-3:] == ("/app/.venv/bin/alembic", "upgrade", "head") for command in seen)


def _stalled_read(production: str, *, statement_ms: int, transaction_ms: int,
                  stall: str) -> tuple[int, str]:
    """The drill's production script with each timeout set apart and a stall inserted."""
    script = ledger.digest_script(_bounds(production), restored=False, timeout_ms=1)
    script = script.replace("SET statement_timeout = 1;", f"SET statement_timeout = {statement_ms};")
    script = script.replace("SET transaction_timeout = 1;",
                            f"SET transaction_timeout = {transaction_ms};")
    script = script.replace("SET LOCAL lock_timeout = '10s';",
                            f"SET LOCAL lock_timeout = '10s';\n{stall}", 1)
    return drill._stream_command(_psql(production), input_text=script, timeout=60,
                                 consume=lambda line: None)


def test_the_server_ends_a_statement_that_outlives_its_budget(clusters) -> None:
    _, production = clusters
    status, stderr = _stalled_read(production, statement_ms=300, transaction_ms=60_000,
                                   stall="SELECT pg_sleep(5);")
    assert status != 0 and "unrecognized configuration parameter" not in stderr
    assert "canceling statement due to statement timeout" in stderr
    assert ledger.classify_read_failure(status, stderr) == "statement_timeout"


def test_the_server_ends_a_snapshot_whose_statements_each_fit_but_together_do_not(clusters) -> None:
    """Only transaction_timeout can fire: every statement is far below statement_timeout."""
    _, production = clusters
    status, stderr = _stalled_read(production, statement_ms=60_000, transaction_ms=500,
                                   stall="SELECT pg_sleep(0.2);\n" * 8)
    assert status != 0 and "unrecognized configuration parameter" not in stderr
    assert "terminating connection due to transaction timeout" in stderr
    assert ledger.classify_read_failure(status, stderr) == "transaction_timeout"
