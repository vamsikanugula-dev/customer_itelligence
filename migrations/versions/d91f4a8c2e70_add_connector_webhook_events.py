"""add durable connector webhook events

Revision ID: d91f4a8c2e70
Revises: 6c3a63f883a4
"""

from alembic import op

revision = "d91f4a8c2e70"
down_revision = "6c3a63f883a4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE connector_webhook_events (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            installation_id uuid NOT NULL,
            event_key text NOT NULL,
            event_type text,
            object_type text,
            external_id text,
            payload jsonb NOT NULL,

            status text NOT NULL DEFAULT 'pending'
                CHECK (status IN (
                    'pending',
                    'processing',
                    'processed',
                    'failed'
                )),

            attempts integer NOT NULL DEFAULT 0
                CHECK (attempts >= 0),

            received_at timestamptz NOT NULL DEFAULT now(),
            processing_started_at timestamptz,
            processed_at timestamptz,
            next_attempt_at timestamptz NOT NULL DEFAULT now(),
            last_error text,

            UNIQUE (tenant_id, id),
            UNIQUE (tenant_id, installation_id, event_key),

            FOREIGN KEY (tenant_id, installation_id)
                REFERENCES connector_installations(tenant_id, id)
                ON DELETE CASCADE
        );

        CREATE INDEX ix_connector_webhook_events_pending
            ON connector_webhook_events (
                tenant_id,
                next_attempt_at,
                received_at
            )
            WHERE status IN ('pending', 'failed');

        CREATE INDEX ix_connector_webhook_events_installation
            ON connector_webhook_events (
                tenant_id,
                installation_id,
                received_at DESC
            );

        CREATE INDEX ix_connector_webhook_events_processing
            ON connector_webhook_events (
                tenant_id,
                processing_started_at
            )
            WHERE status = 'processing';

        ALTER TABLE connector_webhook_events
            ENABLE ROW LEVEL SECURITY;

        ALTER TABLE connector_webhook_events
            FORCE ROW LEVEL SECURITY;

        CREATE POLICY tenant_isolation
            ON connector_webhook_events
            USING (
                tenant_id =
                nullif(
                    current_setting('app.tenant_id', true),
                    ''
                )::uuid
            )
            WITH CHECK (
                tenant_id =
                nullif(
                    current_setting('app.tenant_id', true),
                    ''
                )::uuid
            );

        GRANT SELECT, INSERT, UPDATE
            ON connector_webhook_events TO app_user;
    """)


def downgrade() -> None:
    op.execute("""
        DROP POLICY IF EXISTS tenant_isolation
            ON connector_webhook_events;

        DROP TABLE IF EXISTS connector_webhook_events;
    """)
