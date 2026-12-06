"""core schema (section 4 of ARCHITECTURE.md)

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

# NOTE on cross-tenant integrity: every parent has UNIQUE (tenant_id, id)
# and every child references (tenant_id, parent_id). A row can never
# point at another tenant's row,
# even if RLS were misconfigured. Defence in depth.

SCHEMA = """
CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE tenants (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name       text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE users (
  id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenants(id),
  email     text NOT NULL,
  role      text NOT NULL DEFAULT 'member',
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, email)
);

-- raw layer (immutable: app role gets no UPDATE of content columns, see 0002)
CREATE TABLE raw_items (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id    uuid NOT NULL REFERENCES tenants(id),
  source_type  text NOT NULL,
  source_id    text NOT NULL,
  content_hash text NOT NULL,
  s3_uri       text NOT NULL,
  occurred_at  timestamptz NOT NULL,
  ingested_at  timestamptz NOT NULL DEFAULT now(),
  status       text NOT NULL DEFAULT 'registered'
               CHECK (status IN ('registered','processing','processed','failed')),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, source_type, source_id, content_hash)
);

-- spine
CREATE TABLE accounts (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id     uuid NOT NULL REFERENCES tenants(id),
  name          text NOT NULL,
  domain        text,
  crm_id        text,
  segment_attrs jsonb NOT NULL DEFAULT '{}',
  created_at    timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, crm_id)
);

CREATE TABLE account_aliases (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id   uuid NOT NULL REFERENCES tenants(id),
  account_id  uuid NOT NULL,
  alias_type  text NOT NULL,
  alias_value text NOT NULL,
  confidence  real NOT NULL CHECK (confidence BETWEEN 0 AND 1),
  source      text NOT NULL,
  version     int  NOT NULL DEFAULT 1,
  valid_from  timestamptz NOT NULL DEFAULT now(),
  valid_to    timestamptz,
  FOREIGN KEY (tenant_id, account_id) REFERENCES accounts(tenant_id, id)
);
CREATE INDEX ON account_aliases (tenant_id, alias_type, alias_value);

CREATE TABLE persons (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id  uuid NOT NULL REFERENCES tenants(id),
  account_id uuid,
  name       text,
  email      text,
  role       text,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, id),
  FOREIGN KEY (tenant_id, account_id) REFERENCES accounts(tenant_id, id)
);
CREATE INDEX ON persons (tenant_id, email);

CREATE TABLE person_aliases (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id   uuid NOT NULL REFERENCES tenants(id),
  person_id   uuid NOT NULL,
  alias_type  text NOT NULL,
  alias_value text NOT NULL,
  confidence  real NOT NULL CHECK (confidence BETWEEN 0 AND 1),
  source      text NOT NULL,
  version     int  NOT NULL DEFAULT 1,
  valid_from  timestamptz NOT NULL DEFAULT now(),
  valid_to    timestamptz,
  FOREIGN KEY (tenant_id, person_id) REFERENCES persons(tenant_id, id)
);
CREATE INDEX ON person_aliases (tenant_id, alias_type, alias_value);

-- evidence (append-only; corrections = new rows)
CREATE TABLE evidence (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id           uuid NOT NULL REFERENCES tenants(id),
  raw_item_id         uuid NOT NULL,
  account_id          uuid,
  person_id           uuid,
  source_type         text NOT NULL,
  occurred_at         timestamptz NOT NULL,
  ingested_at         timestamptz NOT NULL DEFAULT now(),
  goal                text,
  pain                text,
  workaround          text,
  impact              text,
  frequency           text,
  requested_solution  text,
  quote               text NOT NULL,
  quote_span          int4range NOT NULL,
  confidence          real CHECK (confidence BETWEEN 0 AND 1),
  extraction_version  text NOT NULL,
  model               text,
  identity_confidence real CHECK (identity_confidence BETWEEN 0 AND 1),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, raw_item_id, extraction_version, quote_span),  -- idempotency key
  FOREIGN KEY (tenant_id, raw_item_id) REFERENCES raw_items(tenant_id, id),
  FOREIGN KEY (tenant_id, account_id)  REFERENCES accounts(tenant_id, id),
  FOREIGN KEY (tenant_id, person_id)   REFERENCES persons(tenant_id, id)
);
CREATE INDEX ON evidence (tenant_id, account_id, occurred_at DESC);

-- needs & features
CREATE TABLE needs (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id      uuid NOT NULL REFERENCES tenants(id),
  canonical_name text NOT NULL,
  description    text,
  version        int NOT NULL DEFAULT 1,
  created_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, id)
);

CREATE TABLE need_evidence (
  need_id               uuid NOT NULL,
  evidence_id           uuid NOT NULL,
  tenant_id             uuid NOT NULL REFERENCES tenants(id),
  assignment_confidence real NOT NULL CHECK (assignment_confidence BETWEEN 0 AND 1),
  mapping_version       int  NOT NULL,
  PRIMARY KEY (need_id, evidence_id, mapping_version),
  FOREIGN KEY (tenant_id, need_id)     REFERENCES needs(tenant_id, id),
  FOREIGN KEY (tenant_id, evidence_id) REFERENCES evidence(tenant_id, id)
);
CREATE INDEX ON need_evidence (tenant_id, evidence_id);

CREATE TABLE features (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id    uuid NOT NULL REFERENCES tenants(id),
  name         text NOT NULL,
  external_ref text,
  UNIQUE (tenant_id, id)
);

CREATE TABLE need_features (
  need_id    uuid NOT NULL,
  feature_id uuid NOT NULL,
  tenant_id  uuid NOT NULL REFERENCES tenants(id),
  relation   text NOT NULL,
  PRIMARY KEY (need_id, feature_id, relation),
  FOREIGN KEY (tenant_id, need_id)    REFERENCES needs(tenant_id, id),
  FOREIGN KEY (tenant_id, feature_id) REFERENCES features(tenant_id, id)
);

-- signals
CREATE TABLE signals (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id    uuid NOT NULL REFERENCES tenants(id),
  account_id   uuid NOT NULL,
  kind         text NOT NULL,
  severity     smallint NOT NULL,
  explanation  text NOT NULL,
  evidence_ids uuid[] NOT NULL DEFAULT '{}',
  valid_from   timestamptz NOT NULL DEFAULT now(),
  valid_to     timestamptz,
  FOREIGN KEY (tenant_id, account_id) REFERENCES accounts(tenant_id, id)
);

-- derived (rebuildable)
CREATE TABLE account_profiles (
  account_id   uuid NOT NULL,
  tenant_id    uuid NOT NULL REFERENCES tenants(id),
  summary      text,
  top_needs    jsonb NOT NULL DEFAULT '[]',
  health       jsonb NOT NULL DEFAULT '{}',
  risks        jsonb NOT NULL DEFAULT '[]',
  version      int NOT NULL,
  refreshed_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (account_id, version),                       -- idempotency key
  FOREIGN KEY (tenant_id, account_id) REFERENCES accounts(tenant_id, id)
);

CREATE TABLE embeddings (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id  uuid NOT NULL REFERENCES tenants(id),
  owner_type text NOT NULL,
  owner_id   uuid NOT NULL,
  -- Dimension is tied to the embedding model; a new dimension needs a new column/table.
  vector     vector(1536) NOT NULL,
  model      text NOT NULL,
  UNIQUE (tenant_id, owner_type, owner_id, model)
);
CREATE INDEX ON embeddings USING hnsw (vector vector_cosine_ops);

-- feedback
CREATE TABLE feedback_events (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id   uuid NOT NULL REFERENCES tenants(id),
  user_id     uuid NOT NULL,
  target_type text NOT NULL,
  target_id   uuid NOT NULL,
  action      text NOT NULL,
  payload     jsonb NOT NULL DEFAULT '{}',
  created_at  timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, user_id) REFERENCES users(tenant_id, id)
);
"""

DROP_ORDER = [
    "feedback_events",
    "embeddings",
    "account_profiles",
    "signals",
    "need_features",
    "features",
    "need_evidence",
    "needs",
    "evidence",
    "person_aliases",
    "persons",
    "account_aliases",
    "accounts",
    "raw_items",
    "users",
    "tenants",
]


def upgrade() -> None:
    op.execute(SCHEMA)


def downgrade() -> None:
    for t in DROP_ORDER:
        op.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
