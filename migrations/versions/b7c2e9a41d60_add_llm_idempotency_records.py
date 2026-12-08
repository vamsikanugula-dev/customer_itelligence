"""add tenant-scoped LLM request idempotency records

Revision ID: b7c2e9a41d60
Revises: 9c4e2a7b1d60
"""

from alembic import op

revision = "b7c2e9a41d60"
down_revision = "9c4e2a7b1d60"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE llm_idempotency_records (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),

            tenant_id uuid NOT NULL REFERENCES tenants(id),

            idempotency_key varchar(255) NOT NULL,
            request_hash varchar(64) NOT NULL,

            status text NOT NULL DEFAULT 'processing',

            response_status integer,
            response_body jsonb,

            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            completed_at timestamptz,

            CONSTRAINT uq_llm_idempotency_tenant_key
                UNIQUE (tenant_id, idempotency_key),

            CONSTRAINT ck_llm_idempotency_key
                CHECK (length(idempotency_key) BETWEEN 1 AND 255),

            CONSTRAINT ck_llm_idempotency_hash
                CHECK (request_hash ~ '^[a-f0-9]{64}$'),

            CONSTRAINT ck_llm_idempotency_status
                CHECK (
                    status IN (
                        'processing',
                        'completed',
                        'uncertain'
                    )
                ),

            CONSTRAINT ck_llm_idempotency_response
                CHECK (
                    (
                        status = 'completed'
                        AND response_status BETWEEN 200 AND 299
                        AND response_body IS NOT NULL
                        AND completed_at IS NOT NULL
                    )
                    OR
                    (
                        status IN ('processing', 'uncertain')
                        AND response_status IS NULL
                        AND response_body IS NULL
                        AND completed_at IS NULL
                    )
                )
        )
    """)

    op.execute("""
        CREATE INDEX ix_llm_idempotency_tenant_created
        ON llm_idempotency_records (tenant_id, created_at DESC)
    """)

    op.execute("""
        ALTER TABLE llm_idempotency_records
        ENABLE ROW LEVEL SECURITY
    """)

    op.execute("""
        ALTER TABLE llm_idempotency_records
        FORCE ROW LEVEL SECURITY
    """)

    op.execute("""
        CREATE POLICY tenant_isolation
        ON llm_idempotency_records
        USING (
            tenant_id = nullif(
                current_setting('app.tenant_id', true), ''
            )::uuid
        )
        WITH CHECK (
            tenant_id = nullif(
                current_setting('app.tenant_id', true), ''
            )::uuid
        )
    """)

    op.execute("""
        GRANT SELECT, INSERT, UPDATE
        ON llm_idempotency_records TO app_user
    """)

    op.execute("""
        REVOKE DELETE
        ON llm_idempotency_records FROM app_user
    """)


def downgrade() -> None:
    op.execute("""
        DROP TABLE IF EXISTS llm_idempotency_records
    """)
