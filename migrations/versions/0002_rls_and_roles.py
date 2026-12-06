"""row-level security, app role, grants, append-only evidence

Revision ID: 0002
Revises: 0001
"""

import os

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TENANT_TABLES = [
    "users",
    "raw_items",
    "accounts",
    "account_aliases",
    "persons",
    "person_aliases",
    "evidence",
    "needs",
    "need_evidence",
    "features",
    "need_features",
    "signals",
    "account_profiles",
    "embeddings",
    "feedback_events",
]
# `true` = missing_ok: if app.tenant_id is unset, the setting is NULL.
# The predicate is then NULL, so zero rows are visible.
# Fails closed instead of raising or leaking.
TENANT_EXPR = "tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid"


def upgrade() -> None:
    pw = os.environ.get("APP_DB_PASSWORD", "app_dev")
    op.execute(f"""
        DO $$ BEGIN
          IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'app_user') THEN
            CREATE ROLE app_user LOGIN PASSWORD '{pw}'
                NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
          END IF;
        END $$;
    """)
    op.execute("GRANT USAGE ON SCHEMA public TO app_user")

    # A request can see only its own tenant row.
    # Creating tenants is an admin action.
    op.execute("ALTER TABLE tenants ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE tenants FORCE ROW LEVEL SECURITY")
    op.execute("""CREATE POLICY tenant_isolation ON tenants
        USING (id = nullif(current_setting('app.tenant_id', true), '')::uuid)""")
    op.execute("GRANT SELECT ON tenants TO app_user")

    for t in TENANT_TABLES:
        op.execute(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"ALTER TABLE {t} FORCE ROW LEVEL SECURITY"
        )  # applies even to the table owner
        op.execute(
            f"CREATE POLICY tenant_isolation ON {t} "
            f"USING ({TENANT_EXPR}) WITH CHECK ({TENANT_EXPR})"
        )
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {t} TO app_user")

    # Append-only: evidence and raw_items are never updated/deleted by the app role.
    # (Task 16 deletion workflows run under a dedicated privileged role.)
    op.execute("REVOKE UPDATE, DELETE ON evidence FROM app_user")
    op.execute("REVOKE DELETE ON raw_items FROM app_user")
    op.execute("REVOKE UPDATE ON raw_items FROM app_user")
    op.execute("GRANT UPDATE (status) ON raw_items TO app_user")  # status machine only

    # Views MUST be security_invoker or they run as owner and bypass RLS.
    op.execute("""
        CREATE VIEW v_account_needs WITH (security_invoker = true) AS
        SELECT e.tenant_id, e.account_id, ne.need_id,
               count(DISTINCT e.person_id) AS distinct_persons,
               count(*) AS evidence_count
        FROM evidence e JOIN need_evidence ne
          ON ne.tenant_id = e.tenant_id AND ne.evidence_id = e.id
        GROUP BY e.tenant_id, e.account_id, ne.need_id
    """)
    op.execute("GRANT SELECT ON v_account_needs TO app_user")


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS v_account_needs")
    for t in TENANT_TABLES + ["tenants"]:
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {t}")
        op.execute(f"ALTER TABLE {t} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {t} DISABLE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM app_user")
    op.execute("REVOKE USAGE ON SCHEMA public FROM app_user")
    # role is cluster-level and left in place on purpose
