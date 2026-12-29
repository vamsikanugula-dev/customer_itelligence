"""v2 upgrade for Tasks 0-6: claims, crypto metadata, review/audit tables.

Revision ID: e5a1c7d2b9f0
Revises: c9a8b4bd591d
"""

from alembic import op

revision = "e5a1c7d2b9f0"
down_revision = "c9a8b4bd591d"
branch_labels = None
depends_on = None

TENANT_TABLES = [
    "claims",
    "review_tasks",
    "need_aliases",
    "deletion_manifest",
    "suppression_list",
    "subject_keys",
    "audit_log",
    "eval_runs",
]

TENANT_EXPR = "tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE claims (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            raw_item_id uuid NOT NULL,
            account_id uuid,
            person_id uuid,
            source_type text,
            occurred_at timestamptz,
            ingested_at timestamptz NOT NULL DEFAULT now(),
            claim_type text NOT NULL CHECK (claim_type IN (
                'goal','pain','workaround','impact','frequency',
                'requested_solution','praise','churn_intent','competitor'
            )),
            statement text NOT NULL CHECK (btrim(statement) <> ''),
            asserted_by text NOT NULL CHECK (asserted_by IN (
                'customer','prospect','our_staff_about_customer','unknown'
            )),
            polarity text NOT NULL CHECK (polarity IN ('affirmed','negated')),
            modality text NOT NULL CHECK (modality IN (
                'happened','happens_repeatedly','hypothetical',
                'reported_second_hand'
            )),
            spans jsonb NOT NULL CHECK (
                jsonb_typeof(spans) = 'array'
                AND jsonb_array_length(spans) >= 1
            ),
            segment_id text GENERATED ALWAYS AS (
                spans -> 0 ->> 'segment_id'
            ) STORED,
            span_hash text GENERATED ALWAYS AS (md5(spans::text)) STORED,
            impact_value numeric,
            impact_unit text,
            need_ref uuid,
            abstained boolean NOT NULL DEFAULT false,
            extraction_version text,
            model text,
            prompt_version text,
            normalisation_policy_version text,
            support_status text NOT NULL DEFAULT 'unchecked' CHECK (
                support_status IN ('supported','partial','unsupported','unchecked')
            ),
            support_score real,
            support_method text,
            identity_confidence real,
            supersedes uuid,
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (tenant_id, id),
            UNIQUE (
                raw_item_id, extraction_version, segment_id, span_hash,
                claim_type
            ),
            FOREIGN KEY (tenant_id, raw_item_id)
                REFERENCES raw_items(tenant_id, id),
            FOREIGN KEY (tenant_id, account_id)
                REFERENCES accounts(tenant_id, id),
            FOREIGN KEY (tenant_id, person_id)
                REFERENCES persons(tenant_id, id),
            FOREIGN KEY (tenant_id, supersedes)
                REFERENCES claims(tenant_id, id)
        );
        CREATE INDEX ix_claims_tenant_account
            ON claims (tenant_id, account_id, occurred_at DESC);
        CREATE INDEX ix_claims_tenant_person
            ON claims (tenant_id, person_id, occurred_at DESC);

        CREATE OR REPLACE FUNCTION claims_append_only_guard()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                IF current_setting('app.deletion_mode', true) = 'on'
                   AND current_user <> 'app_user' THEN
                    RETURN OLD;
                END IF;
                RAISE EXCEPTION 'claims are append-only';
            END IF;

            -- Generated columns are NULL in NEW before a BEFORE trigger,
            -- so they are excluded from the immutability comparison.
            IF current_setting('app.support_verifier', true) = 'on'
               AND (
                   to_jsonb(NEW) - 'support_status' - 'support_score'
                       - 'support_method' - 'segment_id' - 'span_hash'
               ) = (
                   to_jsonb(OLD) - 'support_status' - 'support_score'
                       - 'support_method' - 'segment_id' - 'span_hash'
               ) THEN
                RETURN NEW;
            END IF;

            -- Controlled identity merge/split path may re-point subjects only.
            IF current_setting('app.merge_mode', true) = 'on'
               AND (
                   to_jsonb(NEW) - 'account_id' - 'person_id'
                       - 'segment_id' - 'span_hash'
               ) = (
                   to_jsonb(OLD) - 'account_id' - 'person_id'
                       - 'segment_id' - 'span_hash'
               ) THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION
                'claims are append-only; insert a superseding claim';
        END;
        $$;

        CREATE TRIGGER claims_append_only
            BEFORE UPDATE OR DELETE ON claims
            FOR EACH ROW EXECUTE FUNCTION claims_append_only_guard();

        CREATE TABLE review_tasks (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            kind text NOT NULL CHECK (kind IN (
                'identity','support_check','need_merge','claim_flag'
            )),
            target_type text NOT NULL,
            target_id uuid NOT NULL,
            payload jsonb NOT NULL DEFAULT '{}'::jsonb,
            status text NOT NULL DEFAULT 'pending' CHECK (
                status IN ('pending','in_review','resolved','dismissed')
            ),
            assigned_to uuid,
            created_at timestamptz NOT NULL DEFAULT now(),
            resolved_at timestamptz,
            resolution jsonb,
            UNIQUE (tenant_id, id),
            FOREIGN KEY (tenant_id, assigned_to) REFERENCES users(tenant_id, id)
        );
        CREATE INDEX ix_review_tasks_pending
            ON review_tasks (tenant_id, created_at)
            WHERE status IN ('pending','in_review');

        CREATE TABLE need_aliases (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            old_need_id uuid NOT NULL,
            new_need_id uuid NOT NULL,
            reason text NOT NULL,
            actor_id uuid,
            created_at timestamptz NOT NULL DEFAULT now(),
            reversed_at timestamptz,
            UNIQUE (tenant_id, id)
        );

        CREATE TABLE eval_runs (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NULL REFERENCES tenants(id),
            component text NOT NULL,
            dataset_version text NOT NULL,
            candidate_version text NOT NULL,
            baseline_version text,
            metrics jsonb NOT NULL DEFAULT '{}'::jsonb,
            gates_passed boolean NOT NULL DEFAULT false,
            report_path text,
            created_at timestamptz NOT NULL DEFAULT now()
        );

        CREATE TABLE audit_log (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            actor_id uuid,
            action text NOT NULL,
            target_type text NOT NULL,
            target_id uuid,
            at timestamptz NOT NULL DEFAULT now(),
            detail jsonb NOT NULL DEFAULT '{}'::jsonb
        );
        CREATE INDEX ix_audit_log_tenant_at ON audit_log (tenant_id, at DESC);

        CREATE TABLE deletion_manifest (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            subject_type text NOT NULL CHECK (
                subject_type IN ('person','account','email')
            ),
            subject_id text NOT NULL,
            requested_at timestamptz NOT NULL DEFAULT now(),
            completed_at timestamptz,
            scope jsonb NOT NULL DEFAULT '{}'::jsonb,
            result jsonb NOT NULL DEFAULT '{}'::jsonb,
            UNIQUE (tenant_id, id)
        );

        CREATE TABLE suppression_list (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            subject_type text NOT NULL,
            subject_id text NOT NULL,
            reason text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            re_delete_requested_at timestamptz,
            UNIQUE (tenant_id, subject_type, subject_id)
        );

        CREATE TABLE subject_keys (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            subject_type text NOT NULL,
            subject_id text NOT NULL,
            wrapped_key bytea,
            destroyed_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (tenant_id, id)
        );
        CREATE INDEX ix_subject_keys_subject
            ON subject_keys (tenant_id, subject_type, subject_id);
        """
    )

    # Raw and derived crypto metadata plus connector compliance metadata.
    # Identity tables keep their legacy evidence references while also
    # accepting new claim IDs returned by EvidenceRepo.insert. A trigger
    # validates the tenant-scoped reference against either table.
    op.execute(
        """
        ALTER TABLE identity_resolution_decisions
            DROP CONSTRAINT IF EXISTS
                identity_resolution_decisions_tenant_id_evidence_id_fkey;
        ALTER TABLE identity_links
            DROP CONSTRAINT IF EXISTS
                identity_links_tenant_id_evidence_id_fkey;
        ALTER TABLE identity_review_queue
            DROP CONSTRAINT IF EXISTS
                identity_review_queue_tenant_id_evidence_id_fkey;

        CREATE OR REPLACE FUNCTION identity_evidence_ref_guard()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM evidence e
                WHERE e.tenant_id = NEW.tenant_id
                  AND e.id = NEW.evidence_id
            ) AND NOT EXISTS (
                SELECT 1 FROM claims c
                WHERE c.tenant_id = NEW.tenant_id
                  AND c.id = NEW.evidence_id
            ) THEN
                RAISE EXCEPTION 'Identity evidence reference does not exist'
                    USING ERRCODE = 'foreign_key_violation';
            END IF;
            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER identity_evidence_ref_guard
            BEFORE INSERT OR UPDATE OF tenant_id, evidence_id
            ON identity_resolution_decisions
            FOR EACH ROW EXECUTE FUNCTION identity_evidence_ref_guard();
        CREATE TRIGGER identity_evidence_ref_guard
            BEFORE INSERT OR UPDATE OF tenant_id, evidence_id
            ON identity_links
            FOR EACH ROW EXECUTE FUNCTION identity_evidence_ref_guard();
        CREATE TRIGGER identity_evidence_ref_guard
            BEFORE INSERT OR UPDATE OF tenant_id, evidence_id
            ON identity_review_queue
            FOR EACH ROW EXECUTE FUNCTION identity_evidence_ref_guard();
        """
    )

    op.execute(
        """
        ALTER TABLE raw_items
            ADD COLUMN subject_key_id uuid NULL,
            ADD COLUMN retention_expires_at timestamptz NULL,
            ADD COLUMN deleted_at timestamptz NULL;
        ALTER TABLE embeddings ADD COLUMN subject_key_id uuid NULL;

        ALTER TABLE connector_installations
            ADD COLUMN terms_version text,
            ADD COLUMN legal_basis text,
            ADD COLUMN storage_allowed boolean NOT NULL DEFAULT true,
            ADD COLUMN retention_policy text,
            ADD COLUMN ai_use_restrictions jsonb NOT NULL DEFAULT '[]'::jsonb;

        ALTER TABLE identity_resolution_decisions
            ADD COLUMN prompt_version text,
            ADD COLUMN stage text;
        ALTER TABLE identity_links
            ADD COLUMN resolution_version text,
            ADD COLUMN model text,
            ADD COLUMN prompt_version text,
            ADD COLUMN stage text;
        ALTER TABLE identity_merge_events
            ADD COLUMN reversed_at timestamptz,
            ADD COLUMN reversal_of uuid;
        ALTER TABLE identity_merge_events
            ADD FOREIGN KEY (tenant_id, reversal_of)
                REFERENCES identity_merge_events(tenant_id, id);

        CREATE INDEX ix_feedback_tenant_target
            ON feedback_events (tenant_id, target_type, target_id);
        CREATE INDEX ix_raw_items_subject_key_id
            ON raw_items (tenant_id, subject_key_id)
            WHERE subject_key_id IS NOT NULL;
        CREATE INDEX ix_raw_items_retention_expires_at
            ON raw_items (tenant_id, retention_expires_at)
            WHERE retention_expires_at IS NOT NULL AND deleted_at IS NULL;
        CREATE INDEX ix_embeddings_subject_key_id
            ON embeddings (tenant_id, subject_key_id)
            WHERE subject_key_id IS NOT NULL;
        CREATE INDEX ix_claims_supersedes
            ON claims (tenant_id, supersedes)
            WHERE supersedes IS NOT NULL;
        """
    )

    # Append-only legacy evidence becomes read-only, exposed through a
    # security_invoker compatibility view together with mapped claims.
    op.execute("REVOKE INSERT ON evidence FROM app_user")
    op.execute(
        """
        CREATE VIEW evidence_v1 WITH (security_invoker = true) AS
        SELECT
            id, tenant_id, raw_item_id, account_id, person_id, source_type,
            occurred_at, ingested_at,
            goal, pain, workaround, impact, frequency, requested_solution,
            quote, quote_span, confidence, extraction_version, model,
            identity_confidence,
            true AS legacy
        FROM evidence
        UNION ALL
        SELECT
            id, tenant_id, raw_item_id, account_id, person_id, source_type,
            occurred_at, ingested_at,
            CASE WHEN claim_type = 'goal' THEN statement END AS goal,
            CASE WHEN claim_type = 'pain' THEN statement END AS pain,
            CASE WHEN claim_type = 'workaround' THEN statement END AS workaround,
            CASE WHEN claim_type = 'impact' THEN statement END AS impact,
            CASE WHEN claim_type = 'frequency' THEN statement END AS frequency,
            CASE WHEN claim_type = 'requested_solution'
                THEN statement END AS requested_solution,
            COALESCE(spans -> 0 ->> 'quote', '') AS quote,
            CASE
                WHEN (spans -> 0 ->> 'char_start') IS NOT NULL
                 AND (spans -> 0 ->> 'char_end') IS NOT NULL
                THEN int4range(
                    (spans -> 0 ->> 'char_start')::int,
                    (spans -> 0 ->> 'char_end')::int
                )
            END AS quote_span,
            NULL::real AS confidence,
            extraction_version, model, identity_confidence,
            false AS legacy
        FROM claims
        WHERE coalesce(extraction_version, '') <> 'legacy_v1';
        GRANT SELECT ON evidence_v1 TO app_user;
        """
    )

    # Deterministic legacy backfill: one claim per non-empty structured field.
    # Legacy spans never get fabricated character offsets.
    op.execute(
        """
        INSERT INTO claims (
            tenant_id, raw_item_id, account_id, person_id, source_type,
            occurred_at, ingested_at, claim_type, statement, asserted_by,
            polarity, modality, spans, extraction_version, model,
            identity_confidence, support_status
        )
        SELECT
            e.tenant_id, e.raw_item_id, e.account_id, e.person_id,
            e.source_type, e.occurred_at, e.ingested_at,
            m.claim_type, m.statement, 'unknown', 'affirmed',
            'reported_second_hand',
            jsonb_build_array(jsonb_build_object(
                'segment_id',
                'legacy:' || e.id::text || ':' || m.claim_type,
                'quote', e.quote,
                'char_start', NULL,
                'char_end', NULL,
                'text_version', coalesce(e.extraction_version, 'legacy_v1'),
                'legacy', true
            )),
            'legacy_v1', e.model, e.identity_confidence, 'unchecked'
        FROM evidence e
        CROSS JOIN LATERAL (
            VALUES
                ('goal', nullif(btrim(e.goal), '')),
                ('pain', nullif(btrim(e.pain), '')),
                ('workaround', nullif(btrim(e.workaround), '')),
                ('impact', nullif(btrim(e.impact), '')),
                ('frequency', nullif(btrim(e.frequency), '')),
                ('requested_solution',
                    nullif(btrim(e.requested_solution), ''))
        ) AS m(claim_type, statement)
        WHERE m.statement IS NOT NULL
        ON CONFLICT DO NOTHING;
        """
    )

    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING ({TENANT_EXPR}) WITH CHECK ({TENANT_EXPR})"
        )

    # Global eval records (tenant_id NULL) are readable by all tenants but
    # only privileged roles may create them. app_user can insert only rows for
    # its own tenant.
    op.execute("DROP POLICY tenant_isolation ON eval_runs")
    op.execute(
        "CREATE POLICY eval_runs_tenant_select ON eval_runs FOR SELECT "
        "TO app_user USING (tenant_id IS NULL OR tenant_id = "
        "nullif(current_setting('app.tenant_id', true), '')::uuid)"
    )
    op.execute(
        "CREATE POLICY eval_runs_tenant_insert ON eval_runs FOR INSERT "
        "TO app_user WITH CHECK (tenant_id = "
        "nullif(current_setting('app.tenant_id', true), '')::uuid)"
    )

    op.execute("GRANT SELECT, INSERT ON claims TO app_user")
    op.execute(
        "GRANT UPDATE (support_status, support_score, support_method, "
        "account_id, person_id) ON claims TO app_user"
    )
    for table in (
        "review_tasks",
        "need_aliases",
        "eval_runs",
        "audit_log",
        "deletion_manifest",
        "suppression_list",
        "subject_keys",
    ):
        op.execute(f"GRANT SELECT, INSERT ON {table} TO app_user")
    op.execute(
        "GRANT UPDATE (status, assigned_to, resolved_at, resolution) "
        "ON review_tasks TO app_user"
    )
    # Key destruction and manifest completion are privileged operations.
    # app_user keeps SELECT/INSERT only on these tables.
    op.execute(
        "REVOKE UPDATE (wrapped_key, destroyed_at) ON subject_keys FROM app_user"
    )
    op.execute(
        "REVOKE UPDATE (completed_at, result) ON deletion_manifest FROM app_user"
    )
    op.execute("GRANT UPDATE (re_delete_requested_at) ON suppression_list TO app_user")
    op.execute("GRANT UPDATE (reversed_at) ON need_aliases TO app_user")
    op.execute(
        "GRANT UPDATE (reversed_at, reversal_of) ON identity_merge_events TO app_user"
    )
    op.execute(
        "GRANT UPDATE (subject_key_id, retention_expires_at, deleted_at) "
        "ON raw_items TO app_user"
    )


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS evidence_v1")
    op.execute("GRANT INSERT ON evidence TO app_user")
    op.execute("DROP TRIGGER IF EXISTS claims_append_only ON claims")
    op.execute("DROP FUNCTION IF EXISTS claims_append_only_guard()")
    op.execute("DROP INDEX IF EXISTS ix_feedback_tenant_target")
    op.execute("DROP INDEX IF EXISTS ix_raw_items_subject_key_id")
    op.execute("DROP INDEX IF EXISTS ix_raw_items_retention_expires_at")
    op.execute("DROP INDEX IF EXISTS ix_embeddings_subject_key_id")
    op.execute("DROP INDEX IF EXISTS ix_claims_supersedes")
    op.execute(
        """
        DROP TRIGGER IF EXISTS identity_evidence_ref_guard
            ON identity_resolution_decisions;
        DROP TRIGGER IF EXISTS identity_evidence_ref_guard
            ON identity_links;
        DROP TRIGGER IF EXISTS identity_evidence_ref_guard
            ON identity_review_queue;
        DROP FUNCTION IF EXISTS identity_evidence_ref_guard();
        ALTER TABLE identity_resolution_decisions
            ADD CONSTRAINT
                identity_resolution_decisions_tenant_id_evidence_id_fkey
            FOREIGN KEY (tenant_id, evidence_id)
            REFERENCES evidence(tenant_id, id) NOT VALID;
        ALTER TABLE identity_links
            ADD CONSTRAINT identity_links_tenant_id_evidence_id_fkey
            FOREIGN KEY (tenant_id, evidence_id)
            REFERENCES evidence(tenant_id, id) NOT VALID;
        ALTER TABLE identity_review_queue
            ADD CONSTRAINT
                identity_review_queue_tenant_id_evidence_id_fkey
            FOREIGN KEY (tenant_id, evidence_id)
            REFERENCES evidence(tenant_id, id) NOT VALID;
        """
    )
    op.execute(
        """
        ALTER TABLE identity_merge_events
            DROP COLUMN IF EXISTS reversal_of,
            DROP COLUMN IF EXISTS reversed_at;
        ALTER TABLE identity_links
            DROP COLUMN IF EXISTS stage,
            DROP COLUMN IF EXISTS prompt_version,
            DROP COLUMN IF EXISTS model,
            DROP COLUMN IF EXISTS resolution_version;
        ALTER TABLE identity_resolution_decisions
            DROP COLUMN IF EXISTS stage,
            DROP COLUMN IF EXISTS prompt_version;
        ALTER TABLE connector_installations
            DROP COLUMN IF EXISTS ai_use_restrictions,
            DROP COLUMN IF EXISTS retention_policy,
            DROP COLUMN IF EXISTS storage_allowed,
            DROP COLUMN IF EXISTS legal_basis,
            DROP COLUMN IF EXISTS terms_version;
        ALTER TABLE embeddings DROP COLUMN IF EXISTS subject_key_id;
        ALTER TABLE raw_items
            DROP COLUMN IF EXISTS deleted_at,
            DROP COLUMN IF EXISTS retention_expires_at,
            DROP COLUMN IF EXISTS subject_key_id;
        DROP TABLE IF EXISTS subject_keys;
        DROP TABLE IF EXISTS suppression_list;
        DROP TABLE IF EXISTS deletion_manifest;
        DROP TABLE IF EXISTS audit_log;
        DROP TABLE IF EXISTS eval_runs;
        DROP TABLE IF EXISTS need_aliases;
        DROP TABLE IF EXISTS review_tasks;
        DROP TABLE IF EXISTS claims;
        """
    )
