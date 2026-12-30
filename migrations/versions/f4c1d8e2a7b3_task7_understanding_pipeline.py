"""Task 7 understanding pipeline: ticket segments, settings, metrics, failures.

Revision ID: f4c1d8e2a7b3
Revises: e5a1c7d2b9f0
"""

from alembic import op

revision = "f4c1d8e2a7b3"
down_revision = "e5a1c7d2b9f0"
branch_labels = None
depends_on = None

TENANT_EXPR = "tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid"


def upgrade() -> None:
    # Extend the connector framework for support ticket sources and objects.
    op.execute(
        """
        ALTER TABLE connector_installations
            DROP CONSTRAINT IF EXISTS connector_installations_provider_check;
        ALTER TABLE connector_installations
            ADD CONSTRAINT connector_installations_provider_check
            CHECK (provider IN ('hubspot', 'csv', 'zendesk', 'intercom'));
        ALTER TABLE connector_sync_state
            DROP CONSTRAINT IF EXISTS connector_sync_state_object_type_check;
        ALTER TABLE connector_sync_state
            ADD CONSTRAINT connector_sync_state_object_type_check
            CHECK (object_type IN (
                'companies', 'contacts', 'deals', 'tickets'
            ));
        """
    )

    # Append-only provenance block on claims. Existing claims stay valid.
    op.execute(
        """
        ALTER TABLE claims
            ADD COLUMN provenance jsonb NOT NULL DEFAULT '{}'::jsonb;
        """
    )

    op.execute(
        """
        CREATE TABLE ticket_segments (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            raw_item_id uuid NOT NULL,
            segment_id text NOT NULL CHECK (btrim(segment_id) <> ''),
            thread_key text,
            message_index integer NOT NULL CHECK (message_index >= 0),
            channel text,
            author_role text,
            occurred_at timestamptz,
            text_version text NOT NULL CHECK (btrim(text_version) <> ''),
            cleaning_version text NOT NULL,
            redaction_policy_version text NOT NULL,
            raw_char_start integer NOT NULL CHECK (raw_char_start >= 0),
            raw_char_end integer NOT NULL CHECK (raw_char_end >= raw_char_start),
            cleaned_text text NOT NULL,
            redacted_text text NOT NULL,
            offset_map jsonb NOT NULL DEFAULT '[]'::jsonb
                CHECK (jsonb_typeof(offset_map) = 'array'),
            content_hash text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (tenant_id, id),
            UNIQUE (tenant_id, raw_item_id, segment_id),
            UNIQUE (tenant_id, raw_item_id, message_index, text_version),
            FOREIGN KEY (tenant_id, raw_item_id)
                REFERENCES raw_items(tenant_id, id)
        );
        CREATE INDEX ix_ticket_segments_raw_item
            ON ticket_segments (tenant_id, raw_item_id, message_index);

        CREATE OR REPLACE FUNCTION ticket_segments_immutable_guard()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE'
               AND current_setting('app.deletion_mode', true) = 'on' THEN
                RETURN OLD;
            END IF;
            RAISE EXCEPTION 'ticket segments are append-only';
        END;
        $$;
        CREATE TRIGGER ticket_segments_immutable
            BEFORE UPDATE OR DELETE ON ticket_segments
            FOR EACH ROW EXECUTE FUNCTION ticket_segments_immutable_guard();

        CREATE TABLE tenant_understanding_settings (
            tenant_id uuid PRIMARY KEY REFERENCES tenants(id),
            redaction_enabled boolean NOT NULL DEFAULT true,
            redaction_categories jsonb NOT NULL
                DEFAULT '["email","phone","ssn","ipv4"]'::jsonb,
            partial_support_policy text NOT NULL DEFAULT 'review'
                CHECK (partial_support_policy IN ('review', 'discard')),
            unsupported_policy text NOT NULL DEFAULT 'discard'
                CHECK (unsupported_policy IN ('review', 'discard')),
            relevance_model text NOT NULL DEFAULT 'claude-haiku-5.5',
            extraction_model text NOT NULL DEFAULT 'claude-haiku-5.5',
            support_model text NOT NULL DEFAULT 'claude-sonnet-5.6',
            max_prompt_tokens integer NOT NULL DEFAULT 100000
                CHECK (max_prompt_tokens BETWEEN 1 AND 100000),
            updated_at timestamptz NOT NULL DEFAULT now()
        );

        CREATE TABLE ticket_relevance_results (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            raw_item_id uuid NOT NULL,
            decision text NOT NULL CHECK (decision IN ('feedback', 'noise')),
            method text NOT NULL CHECK (method IN ('rule', 'model', 'fallback')),
            score real NOT NULL CHECK (score BETWEEN 0 AND 1),
            reason text NOT NULL DEFAULT '',
            model text,
            source_type text,
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (tenant_id, raw_item_id),
            FOREIGN KEY (tenant_id, raw_item_id)
                REFERENCES raw_items(tenant_id, id)
        );
        CREATE INDEX ix_ticket_relevance_tenant_source
            ON ticket_relevance_results (tenant_id, source_type, decision);

        CREATE TABLE understanding_metric_events (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            task text NOT NULL CHECK (
                task IN ('relevance', 'extraction', 'support', 'relevance_eval')
            ),
            model text,
            item_count integer NOT NULL DEFAULT 1 CHECK (item_count >= 0),
            input_tokens integer NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
            output_tokens integer NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
            latency_ms numeric NOT NULL DEFAULT 0 CHECK (latency_ms >= 0),
            cost_usd numeric(14, 8) NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
            metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
            created_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX ix_understanding_metrics_tenant_task
            ON understanding_metric_events (tenant_id, task, created_at DESC);

        CREATE TABLE understanding_failure_events (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            raw_item_id uuid,
            claim_id uuid,
            segment_id text,
            error_code text NOT NULL CHECK (
                error_code IN (
                    'ERR-01','ERR-02','ERR-03','ERR-04','ERR-05','ERR-06',
                    'ERR-07','ERR-08','ERR-09','ERR-10','ERR-11','ERR-12',
                    'ERR-13','ERR-14'
                )
            ),
            detector text NOT NULL,
            detail jsonb NOT NULL DEFAULT '{}'::jsonb,
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (tenant_id, raw_item_id)
                REFERENCES raw_items(tenant_id, id),
            FOREIGN KEY (tenant_id, claim_id)
                REFERENCES claims(tenant_id, id)
        );
        CREATE INDEX ix_understanding_failures_tenant_code
            ON understanding_failure_events (tenant_id, error_code, created_at DESC);

        CREATE TABLE ticket_content_dedupe (
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            content_hash text NOT NULL,
            raw_item_id uuid NOT NULL,
            source_type text NOT NULL,
            source_id text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, content_hash),
            FOREIGN KEY (tenant_id, raw_item_id)
                REFERENCES raw_items(tenant_id, id)
        );
        """
    )

    for table in (
        "ticket_segments",
        "tenant_understanding_settings",
        "ticket_relevance_results",
        "understanding_metric_events",
        "understanding_failure_events",
    ):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING ({TENANT_EXPR}) WITH CHECK ({TENANT_EXPR})"
        )

    op.execute(
        "ALTER TABLE ticket_content_dedupe ENABLE ROW LEVEL SECURITY;"
        "ALTER TABLE ticket_content_dedupe FORCE ROW LEVEL SECURITY;"
        "CREATE POLICY tenant_isolation ON ticket_content_dedupe "
        f"USING ({TENANT_EXPR}) WITH CHECK ({TENANT_EXPR});"
    )

    op.execute("GRANT SELECT, INSERT ON ticket_segments TO app_user")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE ON tenant_understanding_settings TO app_user"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON ticket_relevance_results TO app_user")
    op.execute("GRANT SELECT, INSERT ON understanding_metric_events TO app_user")
    op.execute("GRANT SELECT, INSERT ON understanding_failure_events TO app_user")
    op.execute("GRANT SELECT, INSERT ON ticket_content_dedupe TO app_user")
    # Update grant on claims remains column-scoped from e5a1c7d2b9f0.
    op.execute(
        "GRANT UPDATE (support_status, support_score, support_method) "
        "ON claims TO app_user"
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS ticket_content_dedupe;
        DROP TABLE IF EXISTS understanding_failure_events;
        DROP TABLE IF EXISTS understanding_metric_events;
        DROP TABLE IF EXISTS ticket_relevance_results;
        DROP TABLE IF EXISTS tenant_understanding_settings;
        DROP TRIGGER IF EXISTS ticket_segments_immutable ON ticket_segments;
        DROP FUNCTION IF EXISTS ticket_segments_immutable_guard();
        DROP TABLE IF EXISTS ticket_segments;
        ALTER TABLE claims DROP COLUMN IF EXISTS provenance;
        ALTER TABLE connector_sync_state
            DROP CONSTRAINT IF EXISTS connector_sync_state_object_type_check;
        ALTER TABLE connector_sync_state
            ADD CONSTRAINT connector_sync_state_object_type_check
            CHECK (object_type IN ('companies', 'contacts', 'deals'));
        ALTER TABLE connector_installations
            DROP CONSTRAINT IF EXISTS connector_installations_provider_check;
        ALTER TABLE connector_installations
            ADD CONSTRAINT connector_installations_provider_check
            CHECK (provider IN ('hubspot', 'csv'));
        """
    )
