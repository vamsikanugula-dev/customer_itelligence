"""add tenant-scoped Temporal concurrency leases

Revision ID: 4e8f2a6c1d90
Revises: 3d7a91c4e2f0
"""

from alembic import op

revision = "4e8f2a6c1d90"
down_revision = "3d7a91c4e2f0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE tenant_concurrency_leases (
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            workflow_id text NOT NULL,
            workflow_run_id text NOT NULL,
            acquired_at timestamptz NOT NULL DEFAULT now(),
            expires_at timestamptz NOT NULL,

            PRIMARY KEY (tenant_id, workflow_id, workflow_run_id)
        )
    """)

    op.execute("""
        CREATE INDEX ix_tenant_concurrency_leases_expiry
        ON tenant_concurrency_leases (tenant_id, expires_at)
    """)

    op.execute("""
        ALTER TABLE tenant_concurrency_leases
        ENABLE ROW LEVEL SECURITY
    """)
    op.execute("""
        ALTER TABLE tenant_concurrency_leases
        FORCE ROW LEVEL SECURITY
    """)

    op.execute("""
        CREATE POLICY tenant_isolation
        ON tenant_concurrency_leases
        USING (
            tenant_id =
            nullif(current_setting('app.tenant_id', true), '')::uuid
        )
        WITH CHECK (
            tenant_id =
            nullif(current_setting('app.tenant_id', true), '')::uuid
        )
    """)

    op.execute("""
        GRANT SELECT, INSERT, UPDATE, DELETE
        ON tenant_concurrency_leases TO app_user
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS tenant_concurrency_leases")
