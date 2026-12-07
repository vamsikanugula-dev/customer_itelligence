import assert from "node:assert/strict";
import { createDatabasePool, withTenantTransaction } from "../src/db/pool.js";
import {
  IdempotencyConflictError,
  UsageRepository,
} from "../src/usage/repository.js";

const tenantA = "00000000-0000-0000-0000-00000000000a";
const tenantB = "00000000-0000-0000-0000-00000000000b";
const requestId = `stage-3b-${crypto.randomUUID()}`;

const pool = createDatabasePool();
const repository = new UsageRepository(pool);

const event = {
  requestId,
  provider: "integration-test",
  model: "test-model",
  operation: "verification",
  inputTokens: 100,
  outputTokens: 50,
  inputCost: "0.001",
  outputCost: "0.002",
  currency: "USD",
  usageSource: "actual" as const,
  cacheHit: false,
  latencyMs: 125,
  traceId: "stage-3b-trace",
};

async function main(): Promise<void> {
  try {
    // 1. First insert must create a record.
    const first = await repository.record(tenantA, event);
    assert.equal(first.duplicate, false);
    console.log("PASS: first insert created a usage event");

    // 2. Identical retry must return the same record.
    const retry = await repository.record(tenantA, event);
    assert.equal(retry.duplicate, true);
    assert.equal(retry.id, first.id);
    console.log("PASS: identical retry is idempotent");

    // 3. Same tenant + request ID with different accounting data must fail.
    await assert.rejects(
      repository.record(tenantA, {
        ...event,
        inputTokens: 999,
      }),
      IdempotencyConflictError,
    );
    console.log("PASS: conflicting retry is rejected");

    // 4. Tenant B must not see Tenant A's record.
    const visibleToB = await withTenantTransaction(
      pool,
      tenantB,
      async (client) => {
        const result = await client.query<{ count: string }>(
          `
            SELECT COUNT(*)::text AS count
            FROM llm_usage_events
            WHERE request_id = $1
          `,
          [requestId],
        );

        const setting = await client.query<{ tenant_id: string }>(
          "SELECT current_setting('app.tenant_id') AS tenant_id",
        );

        assert.equal(setting.rows[0]?.tenant_id, tenantB);
        return Number(result.rows[0]?.count ?? "-1");
      },
    );

    assert.equal(visibleToB, 0);
    console.log("PASS: Tenant B cannot read Tenant A's event");

    // 5. Tenant B can independently use the same request ID.
    const tenantBEvent = await repository.record(tenantB, event);
    assert.equal(tenantBEvent.duplicate, false);
    console.log("PASS: request IDs are isolated by tenant");

    console.log("\nAll PostgreSQL usage repository checks passed.");
    console.log(`Tenant A event ID: ${first.id}`);
    console.log(`Tenant B event ID: ${tenantBEvent.id}`);
  } finally {
    await pool.end();
  }
}

main().catch((error: unknown) => {
  console.error("Usage repository verification failed:", error);
  process.exitCode = 1;
});
