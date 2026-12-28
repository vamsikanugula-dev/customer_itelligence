"""add identity resolution

Revision ID: c9a8b4bd591d
Revises: d91f4a8c2e70
"""

from alembic import op

revision = "c9a8b4bd591d"
down_revision = "d91f4a8c2e70"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE identity_resolution_decisions (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            evidence_id uuid NOT NULL,
            entity_type text NOT NULL
                CHECK (entity_type IN ('account', 'person')),
            method text NOT NULL
                CHECK (method IN (
                    'deterministic',
                    'fuzzy',
                    'llm',
                    'manual'
                )),
            outcome text NOT NULL
                CHECK (outcome IN (
                    'linked',
                    'review',
                    'rejected'
                )),
            confidence numeric(5,4) NOT NULL
                CHECK (confidence BETWEEN 0 AND 1),
            rationale jsonb NOT NULL DEFAULT '{}'::jsonb,
            model text,
            resolver_version text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),

            UNIQUE (tenant_id, id),

            FOREIGN KEY (tenant_id, evidence_id)
                REFERENCES evidence(tenant_id, id)
        );

        CREATE INDEX ix_identity_decisions_evidence
            ON identity_resolution_decisions (
                tenant_id, evidence_id, created_at DESC
            );

        CREATE TABLE identity_links (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            evidence_id uuid NOT NULL,
            account_id uuid,
            person_id uuid,
            decision_id uuid NOT NULL,
            version integer NOT NULL CHECK (version > 0),
            confidence numeric(5,4) NOT NULL
                CHECK (confidence BETWEEN 0 AND 1),
            valid_from timestamptz NOT NULL DEFAULT now(),
            valid_to timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),

            UNIQUE (tenant_id, id),
            UNIQUE (tenant_id, evidence_id, version),

            CHECK (account_id IS NOT NULL OR person_id IS NOT NULL),
            CHECK (valid_to IS NULL OR valid_to > valid_from),

            FOREIGN KEY (tenant_id, evidence_id)
                REFERENCES evidence(tenant_id, id),
            FOREIGN KEY (tenant_id, account_id)
                REFERENCES accounts(tenant_id, id),
            FOREIGN KEY (tenant_id, person_id)
                REFERENCES persons(tenant_id, id),
            FOREIGN KEY (tenant_id, decision_id)
                REFERENCES identity_resolution_decisions(tenant_id, id)
        );

        CREATE UNIQUE INDEX uq_identity_links_current
            ON identity_links (tenant_id, evidence_id)
            WHERE valid_to IS NULL;

        CREATE INDEX ix_identity_links_account
            ON identity_links (tenant_id, account_id)
            WHERE valid_to IS NULL;

        CREATE INDEX ix_identity_links_person
            ON identity_links (tenant_id, person_id)
            WHERE valid_to IS NULL;

        CREATE TABLE identity_review_queue (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            evidence_id uuid NOT NULL,
            decision_id uuid,
            status text NOT NULL DEFAULT 'pending'
                CHECK (status IN (
                    'pending',
                    'in_review',
                    'resolved',
                    'dismissed'
                )),
            reason text NOT NULL,
            candidate_entities jsonb NOT NULL DEFAULT '[]'::jsonb,
            resolution jsonb,
            assigned_to uuid,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            resolved_at timestamptz,

            UNIQUE (tenant_id, id),

            FOREIGN KEY (tenant_id, evidence_id)
                REFERENCES evidence(tenant_id, id),
            FOREIGN KEY (tenant_id, decision_id)
                REFERENCES identity_resolution_decisions(tenant_id, id),
            FOREIGN KEY (tenant_id, assigned_to)
                REFERENCES users(tenant_id, id)
        );

        CREATE INDEX ix_identity_review_queue_pending
            ON identity_review_queue (tenant_id, created_at)
            WHERE status IN ('pending', 'in_review');

        CREATE UNIQUE INDEX uq_identity_review_queue_open
            ON identity_review_queue (tenant_id, evidence_id)
            WHERE status IN ('pending', 'in_review');

        CREATE TABLE identity_merge_events (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            entity_type text NOT NULL
                CHECK (entity_type IN ('account', 'person')),
            operation text NOT NULL
                CHECK (operation IN ('merge', 'split')),

            source_account_id uuid,
            target_account_id uuid,
            source_person_id uuid,
            target_person_id uuid,

            reason text NOT NULL,
            metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
            performed_by uuid,
            created_at timestamptz NOT NULL DEFAULT now(),

            UNIQUE (tenant_id, id),

            CHECK (
                (
                    entity_type = 'account'
                    AND source_account_id IS NOT NULL
                    AND source_person_id IS NULL
                    AND target_person_id IS NULL
                    AND (
                        operation = 'split'
                        OR target_account_id IS NOT NULL
                    )
                    AND (
                        target_account_id IS NULL
                        OR source_account_id <> target_account_id
                    )
                )
                OR
                (
                    entity_type = 'person'
                    AND source_person_id IS NOT NULL
                    AND source_account_id IS NULL
                    AND target_account_id IS NULL
                    AND (
                        operation = 'split'
                        OR target_person_id IS NOT NULL
                    )
                    AND (
                        target_person_id IS NULL
                        OR source_person_id <> target_person_id
                    )
                )
            ),

            FOREIGN KEY (tenant_id, source_account_id)
                REFERENCES accounts(tenant_id, id),
            FOREIGN KEY (tenant_id, target_account_id)
                REFERENCES accounts(tenant_id, id),
            FOREIGN KEY (tenant_id, source_person_id)
                REFERENCES persons(tenant_id, id),
            FOREIGN KEY (tenant_id, target_person_id)
                REFERENCES persons(tenant_id, id),
            FOREIGN KEY (tenant_id, performed_by)
                REFERENCES users(tenant_id, id)
        );

        CREATE INDEX ix_identity_merge_events_source_account
            ON identity_merge_events (
                tenant_id, source_account_id, created_at DESC
            )
            WHERE source_account_id IS NOT NULL;

        CREATE INDEX ix_identity_merge_events_target_account
            ON identity_merge_events (
                tenant_id, target_account_id
            )
            WHERE target_account_id IS NOT NULL;

        CREATE INDEX ix_identity_merge_events_source_person
            ON identity_merge_events (
                tenant_id, source_person_id, created_at DESC
            )
            WHERE source_person_id IS NOT NULL;

        CREATE INDEX ix_identity_merge_events_target_person
            ON identity_merge_events (
                tenant_id, target_person_id
            )
            WHERE target_person_id IS NOT NULL;

        DO $$
        DECLARE
            table_name text;
        BEGIN
            FOREACH table_name IN ARRAY ARRAY[
                'identity_resolution_decisions',
                'identity_links',
                'identity_review_queue',
                'identity_merge_events'
            ]
            LOOP
                EXECUTE format(
                    'ALTER TABLE %I ENABLE ROW LEVEL SECURITY',
                    table_name
                );
                EXECUTE format(
                    'ALTER TABLE %I FORCE ROW LEVEL SECURITY',
                    table_name
                );
                EXECUTE format(
                    'CREATE POLICY tenant_isolation ON %I
                     USING (
                        tenant_id =
                        nullif(
                            current_setting(''app.tenant_id'', true),
                            ''''
                        )::uuid
                     )
                     WITH CHECK (
                        tenant_id =
                        nullif(
                            current_setting(''app.tenant_id'', true),
                            ''''
                        )::uuid
                     )',
                    table_name
                );
                EXECUTE format(
                    'GRANT SELECT, INSERT ON %I TO app_user',
                    table_name
                );
            END LOOP;
        END $$;

        GRANT UPDATE (valid_to) ON identity_links TO app_user;
        GRANT UPDATE (
            status,
            resolution,
            assigned_to,
            updated_at,
            resolved_at,
            decision_id,
            reason,
            candidate_entities
        ) ON identity_review_queue TO app_user;
    """)


def downgrade() -> None:
    op.execute("""
        DROP TABLE IF EXISTS identity_merge_events;
        DROP TABLE IF EXISTS identity_review_queue;
        DROP TABLE IF EXISTS identity_links;
        DROP TABLE IF EXISTS identity_resolution_decisions;
    """)
