"""Drop the observed credit history: ``ledger_observation_credit_history``, the two
``credit_history_*`` columns of ``ledger_observation`` and the terminal columns of
``venue_credit_mirror``.

Conservation explains lending by funding trades (docs/adr/2026-09-28-ledger-journal-and-venue-
mirror-replace-event-sourcing.md, amendment 2026-12-24), so no decision reads a credit's end from
an observation. The venue lists a closed credit minutes late, and the table never received a row
in production. Closed credits stay in ``funding_credit_history``, synced hourly.

In order, all in the revision's transaction:

1. Lock the three tables; count the rows of the two that stay.
2. Replace the three trigger functions that read the table or the mirror's terminal columns.
   A credit mirror row still needs an accepted observation of its account; the offer mirror's
   rules are unchanged. The credit mirror no longer carries evidence, so its seed-evidence
   trigger goes.
3. Rebuild the three CHECKs of ``ledger_observation`` that name a dropped column; drop
   ``ck_venue_credit_mirror_terminal``.
4. Drop the columns (the mirror's foreign key goes with its column), then the table. Grants on
   them go with them.
5. Assert the end state: nothing dropped is left, no function outside the archive schemas names
   it, and both row counts are unchanged.

squawk: the drops and the CHECKs without ``NOT VALID`` are marked ``squawk-ignore``: bfx-deploy
stops every reader and writer while migrations run (precedent: dc9d9290c2c0).

The downgrade raises (docs/adr/2026-10-08-forward-only-migrations.md).

Revision ID: a7d3f1c94e28
Revises: dc9d9290c2c0
"""
from __future__ import annotations

from sqlalchemy import text

from alembic import op

revision = "a7d3f1c94e28"
down_revision = "dc9d9290c2c0"
branch_labels = None
depends_on = None
# No projection table, cursor or event_log content changes (core/schema_head.py).
ledger_contract = "preserved"

TABLE = "ledger_observation_credit_history"
OBSERVATION = "ledger_observation"
MIRROR = "venue_credit_mirror"
DROPPED: tuple[tuple[str, str], ...] = (
    (OBSERVATION, "credit_history_complete"),
    (OBSERVATION, "credit_history_pages"),
    (MIRROR, "terminal_evidence_id"),
    (MIRROR, "terminal_kind"),
)
CHECKS: dict[str, str] = {
    "ck_ledger_observation_acceptance": (
        "NOT accepted OR origin <> 'venue' OR (wallets_complete AND "
        "offers_complete AND credits_complete AND loans_complete AND "
        "offer_history_complete AND trades_complete)"
    ),
    "ck_ledger_observation_seed": (
        "origin <> 'legacy_seed' OR (accepted AND NOT wallets_complete AND "
        "NOT offer_history_complete AND "
        "NOT trades_complete AND trades_requested_start_ms IS NULL AND "
        "history_requested_start_ms IS NULL AND history_oldest_mts_created IS NULL AND "
        "offer_history_pages IS NULL)"
    ),
    "ck_ledger_observation_history_pages": (
        "offer_history_pages IS NULL OR offer_history_pages >= 0"
    ),
}
ARCHIVE_SCHEMAS = ("legacy_archive", "release_archive")

# Each body as 545b2877e9bd / c6d7e8f9a0b1 left it, less what reads the dropped names.
FUNCTIONS: dict[str, str] = {
    "guard_ledger_mirror": """
        BEGIN
          IF TG_OP = 'DELETE' OR TG_OP = 'TRUNCATE' THEN
            RAISE EXCEPTION 'immutable ledger mirror deletion';
          END IF;
          -- Nested: only the offer mirror has the terminal columns.
          IF TG_TABLE_NAME = 'venue_offer_mirror' THEN
            IF OLD.terminal_evidence_id IS NOT NULL
               AND (NEW.terminal_evidence_id IS DISTINCT FROM OLD.terminal_evidence_id
                 OR NEW.terminal_kind IS DISTINCT FROM OLD.terminal_kind
                 OR NEW.present_in_latest_accepted_snapshot) THEN
              RAISE EXCEPTION 'immutable ledger terminal evidence';
            END IF;
          END IF;
          IF NEW.exchange_account_id IS DISTINCT FROM OLD.exchange_account_id THEN
            RAISE EXCEPTION 'immutable ledger mirror scope';
          END IF;
          RETURN NEW;
        END""",
    "guard_ledger_scope": """
        DECLARE parent_scope record;
        BEGIN
          IF TG_TABLE_NAME = 'submission_attempt_journal' THEN
            SELECT exchange_account_id, symbol, cell_id
              INTO parent_scope
              FROM public.execution_decisions WHERE decision_id = NEW.execution_decision_id;
            IF parent_scope.exchange_account_id IS NULL
               OR (parent_scope.exchange_account_id, parent_scope.symbol,
                   parent_scope.cell_id)
                  IS DISTINCT FROM (NEW.exchange_account_id, NEW.symbol, NEW.cell_id) THEN
              RAISE EXCEPTION 'ledger decision scope mismatch';
            END IF;
          ELSIF TG_TABLE_NAME = 'quarantine_member' THEN
            SELECT q.exchange_account_id, q.symbol INTO parent_scope
              FROM public.quarantine_opening q WHERE q.quarantine_id = NEW.quarantine_id;
            IF NOT EXISTS (
              SELECT 1 FROM public.ledger_observation o
              JOIN (
                SELECT observation_id, 'offer'::text AS source_kind,
                       venue_offer_id AS venue_object_id, symbol
                  FROM public.ledger_observation_offer
                UNION ALL
                SELECT observation_id, 'offer'::text, venue_offer_id, symbol
                  FROM public.ledger_observation_offer_history
                UNION ALL
                SELECT observation_id, source_kind, venue_credit_id, symbol
                  FROM public.ledger_observation_credit
              ) h ON h.observation_id = o.id
              WHERE o.id = NEW.observation_id
                AND h.source_kind = NEW.source_kind
                AND h.venue_object_id = NEW.venue_object_id
                AND (o.exchange_account_id, h.symbol)
                    = (parent_scope.exchange_account_id, parent_scope.symbol)) THEN
              RAISE EXCEPTION 'ledger member scope mismatch';
            END IF;
          ELSIF TG_TABLE_NAME = 'execution_resolution_journal' THEN
            IF NEW.attempt_id IS NOT NULL THEN
              SELECT exchange_account_id, symbol INTO parent_scope
                FROM public.submission_attempt_journal WHERE attempt_id = NEW.attempt_id;
            ELSE
              SELECT exchange_account_id, symbol INTO parent_scope
                FROM public.quarantine_opening WHERE quarantine_id = NEW.quarantine_id;
            END IF;
            IF (parent_scope.exchange_account_id, parent_scope.symbol)
                 IS DISTINCT FROM (NEW.exchange_account_id, NEW.symbol)
               OR NOT EXISTS (SELECT 1 FROM public.ledger_observation o
                 WHERE o.id = NEW.observation_id
                 AND o.exchange_account_id = NEW.exchange_account_id) THEN
              RAISE EXCEPTION 'ledger resolution scope mismatch';
            END IF;
          ELSIF TG_TABLE_NAME = 'accepted_capital_basis' THEN
            IF NOT EXISTS (SELECT 1 FROM public.ledger_observation o WHERE o.id = NEW.observation_id
              AND o.exchange_account_id = NEW.exchange_account_id
              AND o.accept_revision = NEW.accept_revision) THEN
              RAISE EXCEPTION 'ledger basis scope mismatch';
            END IF;
          ELSIF TG_TABLE_NAME = 'venue_offer_mirror' THEN
            IF NOT EXISTS (SELECT 1 FROM public.ledger_observation o
              WHERE o.id = NEW.last_accepted_observation_id AND o.accepted
              AND o.exchange_account_id = NEW.exchange_account_id)
              OR (NEW.terminal_evidence_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM public.ledger_observation_offer_history h
                JOIN public.ledger_observation o ON o.id = h.observation_id
                WHERE h.id = NEW.terminal_evidence_id AND h.venue_offer_id = NEW.venue_offer_id
                  AND h.symbol = NEW.symbol AND h.terminal_kind = NEW.terminal_kind
                  AND o.exchange_account_id = NEW.exchange_account_id)) THEN
              RAISE EXCEPTION 'ledger offer mirror scope mismatch';
            END IF;
          ELSIF TG_TABLE_NAME = 'venue_credit_mirror' THEN
            IF NOT EXISTS (SELECT 1 FROM public.ledger_observation o
              WHERE o.id = NEW.last_accepted_observation_id AND o.accepted
              AND o.exchange_account_id = NEW.exchange_account_id) THEN
              RAISE EXCEPTION 'ledger credit mirror scope mismatch';
            END IF;
          END IF;
          RETURN NEW;
        END""",
    "guard_ledger_seed_evidence": """
        DECLARE seed_evidence boolean;
        BEGIN
          IF TG_TABLE_NAME IN ('execution_resolution_journal',
                               'uncertainty_resolution_requests') THEN
            seed_evidence := NEW.observation_id IS NOT NULL AND EXISTS (
              SELECT 1 FROM public.ledger_observation o
              WHERE o.id = NEW.observation_id AND o.origin = 'legacy_seed');
          ELSE
            seed_evidence := NEW.terminal_evidence_id IS NOT NULL AND EXISTS (
              SELECT 1 FROM public.ledger_observation_offer_history h
              JOIN public.ledger_observation o ON o.id = h.observation_id
              WHERE h.id = NEW.terminal_evidence_id AND o.origin = 'legacy_seed');
          END IF;
          IF seed_evidence THEN
            RAISE EXCEPTION 'a seed observation is not evidence: %', TG_TABLE_NAME;
          END IF;
          RETURN NEW;
        END""",
}
# The seed-evidence guard reads tables its callers may not: it stays SECURITY DEFINER.
DEFINER = frozenset({"guard_ledger_seed_evidence"})


def _row_counts() -> dict[str, int]:
    bind = op.get_bind()
    return {table: int(bind.execute(text(f"SELECT count(*) FROM public.{table}")).scalar() or 0)
            for table in (OBSERVATION, MIRROR)}


def _assert_end_state(rows: dict[str, int]) -> None:
    bind = op.get_bind()
    left = [f"{table}.{column}" for table, column in DROPPED if bind.execute(text(
        "SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = :table AND column_name = :column"
    ), {"table": table, "column": column}).scalar()]
    if bind.execute(text("SELECT to_regclass(:t)"), {"t": f"public.{TABLE}"}).scalar():
        left.append(TABLE)
    if left:
        raise RuntimeError(f"refuse: still present: {', '.join(left)}")
    # A PL/pgSQL body is not a dependency PostgreSQL tracks. The terminal columns' names stay
    # in use on the offer mirror, so only the names that are gone everywhere are searched.
    readers = list(bind.execute(text(
        "SELECT n.nspname || '.' || p.proname FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE p.prosrc ~* :names AND n.nspname <> ALL (:archives) "
        "AND n.nspname NOT IN ('pg_catalog', 'information_schema')"
    ), {"names": f"{TABLE}|credit_history_complete|credit_history_pages",
        "archives": list(ARCHIVE_SCHEMAS)}).scalars())
    if readers:
        raise RuntimeError(f"refuse: functions still read what is dropped: {', '.join(readers)}")
    if _row_counts() != rows:
        raise RuntimeError(f"refuse: row counts changed from {rows} to {_row_counts()}")


def upgrade() -> None:
    op.execute(f"LOCK TABLE public.{OBSERVATION}, public.{MIRROR}, public.{TABLE} "
               "IN ACCESS EXCLUSIVE MODE")
    rows = _row_counts()
    op.execute(f"DROP TRIGGER ledger_seed_evidence ON public.{MIRROR}")
    for name, body in FUNCTIONS.items():
        security = "SECURITY DEFINER " if name in DEFINER else ""
        op.execute(f"CREATE OR REPLACE FUNCTION public.{name}() RETURNS trigger LANGUAGE plpgsql "
                   f"{security}SET search_path = pg_catalog AS $${body}$$")
    for name, condition in CHECKS.items():
        op.execute(f"ALTER TABLE public.{OBSERVATION} DROP CONSTRAINT {name}")
        op.execute("-- squawk-ignore constraint-missing-not-valid\n"
                   f"ALTER TABLE public.{OBSERVATION} ADD CONSTRAINT {name} CHECK ({condition})")
    op.execute(f"ALTER TABLE public.{MIRROR} DROP CONSTRAINT ck_venue_credit_mirror_terminal")
    for table, column in DROPPED:
        op.execute("-- squawk-ignore ban-drop-column\n"
                   f"ALTER TABLE public.{table} DROP COLUMN {column}")
    op.execute(f"-- squawk-ignore ban-drop-table\nDROP TABLE public.{TABLE}")
    _assert_end_state(rows)


def downgrade() -> None:
    raise RuntimeError(
        "a7d3f1c94e28 is irreversible: the observed credit history is gone "
        "(docs/adr/2026-10-08-forward-only-migrations.md)")
