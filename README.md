# Customer Intelligence

Monorepo for Customer Intelligence (Tasks 0-7, ARCHITECTURE v2).

## Layout

- `packages/memory` - Python repositories, claims, identity, keys, deletion.
- `packages/evals` - evaluation harness, datasets, gates, calibration.
- `packages/connectors` - CRM connector framework (HubSpot, CSV).
- `packages/contracts` - JSON Schema contracts and generated TS/Python types.
- `packages/llm-gateway` - the only route to model providers.
- `apps/api` - Fastify API (identity review queue).
- `workers/` - Temporal TypeScript and Python workers.
- `migrations/` - Alembic (single schema owner).
- `docs/` - runbook and ADRs.

## Conventions

- Secrets live only in the root `.env` (not committed). Copy values from the
  deployment secret store. Required keys include `DATABASE_ADMIN_URL`,
  `DATABASE_URL` (app_user role), `APP_DB_PASSWORD`,
  `LOCAL_KMS_MASTER_KEY` (base64 32 bytes) and `GATEWAY_JWT_SECRET`.
- Postgres is the source of truth with RLS on every table and view.
- Python and TS never call model provider SDKs directly; use the LLM gateway.
- New AI steps need an eval and a release gate.

## Commands

- `make up` - start Postgres, Redis, MinIO and Temporal.
- `make migrate` - apply Alembic migrations.
- `make test` - Python and API tests.
- `make lint`, `make typecheck` - static checks.
- `make contracts` - verify generated contract types are current.
- `make eval`, `make eval-identity`, `make eval-tickets` - eval suites and
  gates (fail closed).
- `make deletion-check` - deletion, crypto-shred and retention tests.
