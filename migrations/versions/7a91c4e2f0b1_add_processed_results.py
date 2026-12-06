"""add tenant-scoped durable workflow results

Revision ID: 7a91c4e2f0b1
Revises: 6849d2b8f310
"""

from alembic import op

revision = "7a91c4e2f0b1"
down_revision = "6849d2b8f310"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE processed_results (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            raw_item_id uuid NOT NULL,
            workflow_id text NOT NULL,
            workflow_run_id text NOT NULL,
            result jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),

            CONSTRAINT fk_processed_result_raw_item
                FOREIGN KEY (tenant_id, raw_item_id)
                REFERENCES raw_items (tenant_id, id),

            CONSTRAINT uq_processed_result_raw_item
                UNIQUE (tenant_id, raw_item_id)
        )
    """)

    op.execute("""
        ALTER TABLE processed_results ENABLE ROW LEVEL SECURITY
    """)
    op.execute("""
        ALTER TABLE processed_results FORCE ROW LEVEL SECURITY
    """)
    op.execute("""
        CREATE POLICY tenant_isolation ON processed_results
        USING (
            tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid
        )
        WITH CHECK (
            tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid
        )
    """)

    op.execute("""
        GRANT SELECT, INSERT ON processed_results TO app_user
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS processed_results")
