"""add tenant-scoped Temporal dead-letter records

Revision ID: 3d7a91c4e2f0
Revises: 2cb8b26a1eb5
"""

from alembic import op

revision = "3d7a91c4e2f0"
down_revision = "2cb8b26a1eb5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE dead_letter_items (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            raw_item_id uuid NOT NULL,
            workflow_id text NOT NULL,
            workflow_run_id text NOT NULL,
            failure_stage text NOT NULL,
            failure_type text NOT NULL,
            failure_message text NOT NULL,
            failed_at timestamptz NOT NULL DEFAULT now(),
            status text NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'replayed', 'resolved')),
            resolved_at timestamptz,

            CONSTRAINT fk_dead_letter_raw_item
                FOREIGN KEY (tenant_id, raw_item_id)
                REFERENCES raw_items (tenant_id, id),

            CONSTRAINT uq_dead_letter_workflow_run
                UNIQUE (tenant_id, workflow_id, workflow_run_id)
        )
    """)

    op.execute("""
        CREATE INDEX ix_dead_letter_pending
        ON dead_letter_items (tenant_id, failed_at DESC)
        WHERE status = 'pending'
    """)

    op.execute("""
        ALTER TABLE dead_letter_items ENABLE ROW LEVEL SECURITY
    """)
    op.execute("""
        ALTER TABLE dead_letter_items FORCE ROW LEVEL SECURITY
    """)
    op.execute("""
        CREATE POLICY tenant_isolation ON dead_letter_items
        USING (
            tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid
        )
        WITH CHECK (
            tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid
        )
    """)

    op.execute("GRANT SELECT, INSERT, UPDATE ON dead_letter_items TO app_user")
    op.execute("REVOKE DELETE ON dead_letter_items FROM app_user")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS dead_letter_items")
