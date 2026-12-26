"""The web API may request a resume and an enable, and reads the loans in force.

docs/adr/2026-12-27-web-api-may-resume-and-enable.md: the owner's private site stops and
resumes lending through the web API.

- ``guard_operator_only_request_action``: ``bfx_webapi`` joins the allowlist beside the table
  owner and ``bfx_operator``. It stays an allowlist: any other role holding the request
  columns' INSERT is still refused. Adjudications and credentials stay with the CLI (their
  INSERT was revoked in 36e59526f8cf and is not granted back).
- ``venue_credit_mirror``: SELECT on the columns the loans read names, never ``flags``.

Forward-only (docs/adr/2026-10-08-forward-only-migrations.md).

Revision ID: b8e2c5a1f647
Revises: a7d3f1c94e28
"""
from sqlalchemy import text

from alembic import op

revision = "b8e2c5a1f647"
down_revision = "a7d3f1c94e28"
branch_labels = None
depends_on = None
# A function body and a grant; no table, cursor or event_log content changes.
ledger_contract = "preserved"

GUARD = "public.guard_operator_only_request_action"
LOAN_COLUMNS = ("exchange_account_id", "venue_credit_id", "source_kind", "symbol", "amount", "rate",
                "period_days", "mts_opening", "present_in_latest_accepted_snapshot")


def upgrade() -> None:
    # SECURITY INVOKER, as in 36e59526f8cf: current_user is the role writing the row. The
    # triggers and the function's privileges stay as that revision left them.
    op.execute(f"""CREATE OR REPLACE FUNCTION {GUARD}() RETURNS trigger
        LANGUAGE plpgsql SET search_path=pg_catalog AS $$ BEGIN
        IF NEW.action = TG_ARGV[0] AND NOT (
             pg_has_role(current_user, (SELECT relowner FROM pg_class WHERE oid = TG_RELID), 'USAGE')
             OR current_user IN ('bfx_operator', 'bfx_webapi'))
          THEN RAISE EXCEPTION '% may be requested only by the operator CLI or the web API', NEW.action
               USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW; END $$""")
    if op.get_bind().execute(text("SELECT 1 FROM pg_roles WHERE rolname = 'bfx_webapi'")).scalar():
        op.execute(f"GRANT SELECT ({', '.join(LOAN_COLUMNS)}) ON public.venue_credit_mirror "
                   "TO bfx_webapi")


def downgrade() -> None:
    raise NotImplementedError("forward-only: docs/adr/2026-10-08-forward-only-migrations.md")
