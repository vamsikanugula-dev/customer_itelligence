
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { once } from "node:events";
import { test } from "node:test";
import { SignJWT } from "jose";
import { Pool } from "pg";

import { createGatewayServer } from "../src/server.js";
import { createDatabasePool } from "../src/db/pool.js";
import { UsageRepository } from "../src/usage/repository.js";
import { IdempotencyRepository } from "../src/idempotency/repository.js";

const TEST_DATABASE_URL = process.env.CI_TEST_DATABASE_URL;
const ADMIN_DATABASE_URL = process.env.CI_TEST_DATABASE_ADMIN_URL;

const integrationEnabled = Boolean(
  TEST_DATABASE_URL && ADMIN_DATABASE_URL,
);

const TENANT_NAME_PREFIX = "llm-gateway-integration";

test(
  "integration: persists usage and replays idempotent requests",
  { skip: !integrationEnabled },
  async () => {
    const tenantId = randomUUID();
    const tenantName = `${TENANT_NAME_PREFIX}-${tenantId}`;

    const appPool = createDatabasePool(TEST_DATABASE_URL);
    const adminPool = new Pool({
      connectionString: ADMIN_DATABASE_URL,
    });

    let serverStarted = false;
    let server: ReturnType<typeof createGatewayServer> | undefined;

    try {
      // Protect the main development database.
      const adminDatabase = await adminPool.query<{
        database_name: string;
      }>("SELECT current_database() AS database_name");

      assert.equal(
        adminDatabase.rows[0]?.database_name,
        "cip_test",
        "Integration tests must run against cip_test.",
      );

      const appDatabase = await appPool.query<{
        database_name: string;
      }>("SELECT current_database() AS database_name");

      assert.equal(
        appDatabase.rows[0]?.database_name,
        "cip_test",
        "Application connection must point to cip_test.",
      );

      // Create an isolated tenant using the administrative connection.
      await adminPool.query(
        `INSERT INTO tenants (id, name) VALUES ($1, $2)`,
        [tenantId, tenantName],
      );

      const secret =
        "integration-test-secret-with-at-least-32-bytes";

      const authConfig = {
        secret,
        issuer: "customer-intelligence",
        audience: "llm-gateway",
      };

      const token = await new SignJWT({
        tenant_id: tenantId,
      })
        .setProtectedHeader({ alg: "HS256" })
        .setSubject("integration-test")
        .setIssuer(authConfig.issuer)
        .setAudience(authConfig.audience)
        .setIssuedAt()
        .setExpirationTime("5m")
        .sign(new TextEncoder().encode(secret));

      // Real repositories; only the provider is mocked.
      const usageRepository = new UsageRepository(appPool);
      const idempotencyRepository =
        new IdempotencyRepository(appPool);

      let providerCalls = 0;

      const fakeInvoker = {
        async invoke(request: {
          requestId: string;
        }) {
          providerCalls += 1;

          return {
            requestId: request.requestId,
            provider: "bedrock-mantle",
            model: "zai.glm-4.7-flash",
            content: "RAG combines retrieval with generation.",
            usage: {
              inputTokens: 12,
              outputTokens: 9,
              source: "actual" as const,
            },
            stopReason: "stop",
            latencyMs: 125,
          };
        },
      };

      server = createGatewayServer(authConfig, {
        pool: appPool,
        invoker: fakeInvoker,
        usageRepository,
        idempotencyRepository,
      });

      server.listen(0, "127.0.0.1");
      await once(server, "listening");
      serverStarted = true;

      const address = server.address();

      assert.ok(address && typeof address !== "string");

      const endpoint = `http://127.0.0.1:${address.port}/v1/llm/invoke`;

      const requestBody = {
        model: "glm-flash",
        messages: [
          {
            role: "user",
            content: "Explain RAG.",
          },
        ],
        maxTokens: 100,
      };

      const sendRequest = () =>
        fetch(endpoint, {
          method: "POST",
          headers: {
            authorization: `Bearer ${token}`,
            "content-type": "application/json",
            "idempotency-key": "integration-test-key",
          },
          body: JSON.stringify(requestBody),
        });

      // First request: provider invocation and persistence.
      const firstResponse = await sendRequest();
      const firstBody = await firstResponse.text();

      assert.equal(
        firstResponse.status,
        200,
        `First request failed: ${firstBody}`,
      );

      assert.equal(providerCalls, 1);

      // Second identical request: must replay the stored response.
      const secondResponse = await sendRequest();
      const secondBody = await secondResponse.text();

      assert.equal(
        secondResponse.status,
        200,
        `Replay request failed: ${secondBody}`,
      );

      assert.deepEqual(
  JSON.parse(secondBody),
  JSON.parse(firstBody),
  "Idempotent replay should return the original response.",
);

      assert.equal(
        providerCalls,
        1,
        "Provider must not be called again for an idempotent replay.",
      );

      // Verify usage was persisted exactly once.
      const usageResult = await adminPool.query<{
        count: string;
      }>(
        `SELECT COUNT(*)::text AS count
         FROM llm_usage_events
         WHERE tenant_id = $1`,
        [tenantId],
      );

      assert.equal(
        usageResult.rows[0]?.count,
        "1",
        "Exactly one usage event should be persisted.",
      );

      // Verify the idempotency record was persisted.
      const idempotencyResult = await adminPool.query<{
        count: string;
      }>(
        `SELECT COUNT(*)::text AS count
         FROM llm_idempotency_records
         WHERE tenant_id = $1`,
        [tenantId],
      );

      assert.equal(
        idempotencyResult.rows[0]?.count,
        "1",
        "Exactly one idempotency record should be persisted.",
      );
    } finally {
      if (serverStarted && server) {
        await new Promise<void>((resolve, reject) => {
          server!.close((error) => {
            if (error) reject(error);
            else resolve();
          });
        });
      }

      // Remove only this test's records and tenant.
      try {
        await adminPool.query(
          `DELETE FROM llm_idempotency_records WHERE tenant_id = $1`,
          [tenantId],
        );

        await adminPool.query(
          `DELETE FROM llm_usage_events WHERE tenant_id = $1`,
          [tenantId],
        );

        await adminPool.query(
          `DELETE FROM tenants WHERE id = $1`,
          [tenantId],
        );
      } finally {
        await appPool.end();
        await adminPool.end();
      }
    }
  },
);
