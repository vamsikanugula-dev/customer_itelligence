"""add tenant-scoped append-only LLM usage events

Revision ID: 9c4e2a7b1d60
Revises: 7a91c4e2f0b1
"""

from alembic import op

revision = "9c4e2a7b1d60"
down_revision = "7a91c4e2f0b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE llm_usage_events (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),

            -- Gateway-generated idempotency key.
            request_id text NOT NULL,

            provider text NOT NULL,
            model text NOT NULL,
            operation text NOT NULL,

            input_tokens bigint NOT NULL DEFAULT 0,
            output_tokens bigint NOT NULL DEFAULT 0,

            input_cost numeric(20, 12) NOT NULL DEFAULT 0,
            output_cost numeric(20, 12) NOT NULL DEFAULT 0,
            total_cost numeric(20, 12)
                GENERATED ALWAYS AS (input_cost + output_cost) STORED,
            currency varchar(3) NOT NULL DEFAULT 'USD',

            -- actual: provider-reported usage
            -- estimated: gateway-estimated usage
            -- not_applicable: cache hit or no provider usage
            usage_source text NOT NULL,

            cache_hit boolean NOT NULL DEFAULT false,
            latency_ms bigint,

            trace_id text,
            workflow_id text,
            workflow_run_id text,

            created_at timestamptz NOT NULL DEFAULT now(),

            CONSTRAINT uq_llm_usage_tenant_request
                UNIQUE (tenant_id, request_id),

            CONSTRAINT ck_llm_usage_request_id
                CHECK (length(request_id) BETWEEN 1 AND 200),

            CONSTRAINT ck_llm_usage_provider
                CHECK (length(provider) BETWEEN 1 AND 100),

            CONSTRAINT ck_llm_usage_model
                CHECK (length(model) BETWEEN 1 AND 200),

            CONSTRAINT ck_llm_usage_operation
                CHECK (length(operation) BETWEEN 1 AND 100),

            CONSTRAINT ck_llm_usage_tokens
                CHECK (input_tokens >= 0 AND output_tokens >= 0),

            CONSTRAINT ck_llm_usage_costs
                CHECK (input_cost >= 0 AND output_cost >= 0),

            CONSTRAINT ck_llm_usage_currency
                CHECK (currency ~ '^[A-Z]{3}$'),

            CONSTRAINT ck_llm_usage_source
                CHECK (
                    usage_source IN (
                        'actual',
                        'estimated',
                        'not_applicable'
                    )
                ),

            CONSTRAINT ck_llm_usage_latency
                CHECK (latency_ms IS NULL OR latency_ms >= 0),

            CONSTRAINT ck_llm_usage_cache_cost
                CHECK (
                    NOT cache_hit
                    OR (input_cost = 0 AND output_cost = 0)
                )
        )
    """)

    op.execute("""
        CREATE INDEX ix_llm_usage_tenant_created
        ON llm_usage_events (tenant_id, created_at DESC)
    """)

    op.execute("""
        CREATE INDEX ix_llm_usage_tenant_model_created
        ON llm_usage_events (tenant_id, model, created_at DESC)
    """)

    op.execute("""
        ALTER TABLE llm_usage_events ENABLE ROW LEVEL SECURITY
    """)

    op.execute("""
        ALTER TABLE llm_usage_events FORCE ROW LEVEL SECURITY
    """)

    op.execute("""
        CREATE POLICY tenant_isolation ON llm_usage_events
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

    # -- Usage records are immutable after insertion.
    op.execute("""
        GRANT SELECT, INSERT ON llm_usage_events TO app_user
    """)

    op.execute("""
        REVOKE UPDATE, DELETE ON llm_usage_events FROM app_user
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS llm_usage_events")
