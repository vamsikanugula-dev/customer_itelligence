"""add CRM connector framework

Revision ID: 6c3a63f883a4
Revises: b7c2e9a41d60
"""

from alembic import op

revision = "6c3a63f883a4"
down_revision = "b7c2e9a41d60"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # CRM identity and lifecycle fields.
    op.execute("""
        ALTER TABLE accounts
            ADD COLUMN archived_at timestamptz,
            ADD COLUMN updated_at timestamptz NOT NULL DEFAULT now();

        ALTER TABLE persons
            ADD COLUMN crm_id text,
            ADD COLUMN archived_at timestamptz,
            ADD COLUMN updated_at timestamptz NOT NULL DEFAULT now();

        CREATE UNIQUE INDEX uq_persons_tenant_crm_id
            ON persons (tenant_id, crm_id)
            WHERE crm_id IS NOT NULL;
    """)

    # Deals are tenant-scoped and may optionally belong to an account.
    op.execute("""
        CREATE TABLE deals (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            crm_id text NOT NULL,
            account_id uuid,
            name text NOT NULL,
            stage text,
            pipeline text,
            amount numeric(18, 2),
            currency text,
            close_date date,
            properties jsonb NOT NULL DEFAULT '{}',
            archived_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),

            UNIQUE (tenant_id, id),
            UNIQUE (tenant_id, crm_id),

            FOREIGN KEY (tenant_id, account_id)
                REFERENCES accounts(tenant_id, id)
        );

        CREATE INDEX ix_deals_tenant_account
            ON deals (tenant_id, account_id);

        CREATE INDEX ix_deals_tenant_updated
            ON deals (tenant_id, updated_at);
    """)

    # One installation represents one connected CRM account or CSV source.
    # Tokens are stored outside PostgreSQL; only secret references belong here.
    op.execute("""
        CREATE TABLE connector_installations (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            provider text NOT NULL
                CHECK (provider IN ('hubspot', 'csv')),
            external_account_id text NOT NULL,
            display_name text,
            status text NOT NULL DEFAULT 'active'
                CHECK (status IN (
                    'active',
                    'reauthorization_required',
                    'disabled'
                )),
            credential_ref text,
            webhook_secret_ref text,
            config jsonb NOT NULL DEFAULT '{}',
            installed_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),

            UNIQUE (tenant_id, id),
            UNIQUE (tenant_id, provider, external_account_id)
        );

        CREATE INDEX ix_connector_installations_tenant_provider
            ON connector_installations (tenant_id, provider, status);
    """)

    # Independent cursor state for each object type.
    # A page cursor is only advanced after that page is durably processed.
    op.execute("""
        CREATE TABLE connector_sync_state (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            installation_id uuid NOT NULL,
            object_type text NOT NULL
                CHECK (object_type IN (
                    'companies',
                    'contacts',
                    'deals'
                )),
            status text NOT NULL DEFAULT 'idle'
                CHECK (status IN (
                    'idle',
                    'running',
                    'backoff',
                    'failed'
                )),
            backfill_cursor jsonb,
            incremental_cursor jsonb,
            backfill_completed_at timestamptz,
            last_synced_at timestamptz,
            next_sync_at timestamptz,
            backoff_until timestamptz,
            consecutive_failures integer NOT NULL DEFAULT 0
                CHECK (consecutive_failures >= 0),
            last_error_code text,
            last_error_message text,
            updated_at timestamptz NOT NULL DEFAULT now(),

            UNIQUE (tenant_id, id),
            UNIQUE (tenant_id, installation_id, object_type),

            FOREIGN KEY (tenant_id, installation_id)
                REFERENCES connector_installations(tenant_id, id)
                ON DELETE CASCADE
        );

        CREATE INDEX ix_connector_sync_state_due
            ON connector_sync_state (tenant_id, next_sync_at)
            WHERE status IN ('idle', 'backoff');
    """)

    # Durable history of individual sync attempts.
    op.execute("""
        CREATE TABLE connector_sync_runs (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            installation_id uuid NOT NULL,
            object_type text NOT NULL,
            sync_type text NOT NULL
                CHECK (sync_type IN (
                    'backfill',
                    'incremental',
                    'webhook',
                    'csv_import'
                )),
            status text NOT NULL DEFAULT 'pending'
                CHECK (status IN (
                    'pending',
                    'running',
                    'succeeded',
                    'failed',
                    'cancelled'
                )),
            cursor_start jsonb,
            cursor_end jsonb,
            records_fetched integer NOT NULL DEFAULT 0,
            records_created integer NOT NULL DEFAULT 0,
            records_updated integer NOT NULL DEFAULT 0,
            records_archived integer NOT NULL DEFAULT 0,
            started_at timestamptz,
            finished_at timestamptz,
            error_code text,
            error_message text,
            created_at timestamptz NOT NULL DEFAULT now(),

            UNIQUE (tenant_id, id),

            FOREIGN KEY (tenant_id, installation_id)
                REFERENCES connector_installations(tenant_id, id)
                ON DELETE CASCADE,

            CHECK (
                records_fetched >= 0
                AND records_created >= 0
                AND records_updated >= 0
                AND records_archived >= 0
            )
        );

        CREATE INDEX ix_connector_sync_runs_history
            ON connector_sync_runs (
                tenant_id,
                installation_id,
                created_at DESC
            );

        CREATE INDEX ix_connector_sync_runs_status
            ON connector_sync_runs (tenant_id, status, created_at);
    """)

    # Apply tenant isolation to every new tenant-owned table.
    tenant_tables = [
        "deals",
        "connector_installations",
        "connector_sync_state",
        "connector_sync_runs",
    ]

    for table in tenant_tables:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"""
            CREATE POLICY tenant_isolation ON {table}
            USING (
                tenant_id =
                nullif(current_setting('app.tenant_id', true), '')::uuid
            )
            WITH CHECK (
                tenant_id =
                nullif(current_setting('app.tenant_id', true), '')::uuid
            )
            """
        )
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO app_user")


def downgrade() -> None:
    tenant_tables = [
        "connector_sync_runs",
        "connector_sync_state",
        "connector_installations",
        "deals",
    ]

    for table in tenant_tables:
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"DROP TABLE IF EXISTS {table}")

    op.execute("""
        DROP INDEX IF EXISTS uq_persons_tenant_crm_id;

        ALTER TABLE persons
            DROP COLUMN IF EXISTS updated_at,
            DROP COLUMN IF EXISTS archived_at,
            DROP COLUMN IF EXISTS crm_id;

        ALTER TABLE accounts
            DROP COLUMN IF EXISTS updated_at,
            DROP COLUMN IF EXISTS archived_at;
    """)
