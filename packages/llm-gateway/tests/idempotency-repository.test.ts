
import assert from "node:assert/strict";
import { test } from "node:test";
import type { Pool } from "pg";

import {
  IdempotencyRepository,
  type IdempotencyClaimInput,
} from "../src/idempotency/repository.js";

const TENANT_ID = "11111111-1111-4111-8111-111111111111";
const RECORD_ID = "22222222-2222-4222-8222-222222222222";
const REQUEST_HASH = "a".repeat(64);

interface MockRecord {
  id: string;
  request_hash: string;
  status: "processing" | "completed" | "uncertain";
  response_status: number | null;
  response_body: Record<string, unknown> | null;
}

interface MockQuery {
  sql: string;
  values: unknown[];
}

function createRepository() {
  let record: MockRecord | null = null;

  const queries: MockQuery[] = [];

  const client = {
    async query(sql: string, values: unknown[] = []) {
      const normalizedSql = sql.replace(/\s+/g, " ").trim();
      const upperSql = normalizedSql.toUpperCase();

      queries.push({
        sql: normalizedSql,
        values,
      });

      if (["BEGIN", "COMMIT", "ROLLBACK"].includes(upperSql)) {
        return { rows: [] };
      }

      if (normalizedSql.includes("set_config('app.tenant_id'")) {
        assert.equal(values[0], TENANT_ID);
        return { rows: [] };
      }

      if (upperSql.startsWith("INSERT INTO LLM_IDEMPOTENCY_RECORDS")) {
        if (record !== null) {
          return { rows: [] };
        }

        record = {
          id: RECORD_ID,
          request_hash: String(values[2]),
          status: "processing",
          response_status: null,
          response_body: null,
        };

        return { rows: [{ id: RECORD_ID }] };
      }

      if (
        upperSql.startsWith("SELECT") &&
        upperSql.includes("FROM LLM_IDEMPOTENCY_RECORDS")
      ) {
        if (record === null) {
          return { rows: [] };
        }

        return { rows: [{ ...record }] };
      }

      if (upperSql.startsWith("UPDATE LLM_IDEMPOTENCY_RECORDS")) {
        if (record === null || record.id !== values[1]) {
          return { rows: [] };
        }

        if (upperSql.includes("SET STATUS = 'COMPLETED'")) {
          if (record.status !== "processing") {
            return { rows: [] };
          }

          record.status = "completed";
          record.response_status = Number(values[2]);
          record.response_body = JSON.parse(
            String(values[3]),
          ) as Record<string, unknown>;

          return { rows: [{ id: RECORD_ID }] };
        }

        if (upperSql.includes("SET STATUS = 'UNCERTAIN'")) {
          if (record.status !== "processing") {
            return { rows: [] };
          }

          record.status = "uncertain";

          return { rows: [{ id: RECORD_ID }] };
        }
      }

      throw new Error(`Unexpected SQL in test: ${normalizedSql}`);
    },

    release() {},
  };

  const pool = {
    async connect() {
      return client;
    },
  } as unknown as Pool;

  return {
    repository: new IdempotencyRepository(pool),
    queries,
    getRecord: () => record,
  };
}

const claimInput: IdempotencyClaimInput = {
  key: "request-123",
  requestHash: REQUEST_HASH,
};

test("claims a new idempotency key", async () => {
  const { repository, getRecord } = createRepository();

  const result = await repository.claim(TENANT_ID, claimInput);

  assert.deepEqual(result, {
    outcome: "claimed",
    id: RECORD_ID,
  });

  assert.equal(getRecord()?.status, "processing");
});

test("returns in_progress when the same key is already processing", async () => {
  const { repository } = createRepository();

  await repository.claim(TENANT_ID, claimInput);

  const result = await repository.claim(TENANT_ID, claimInput);

  assert.deepEqual(result, {
    outcome: "in_progress",
    id: RECORD_ID,
  });
});

test("returns conflict when a key is reused with a different request hash", async () => {
  const { repository } = createRepository();

  await repository.claim(TENANT_ID, claimInput);

  const result = await repository.claim(TENANT_ID, {
    key: claimInput.key,
    requestHash: "b".repeat(64),
  });

  assert.deepEqual(result, {
    outcome: "conflict",
    id: RECORD_ID,
  });
});

test("replays a completed response", async () => {
  const { repository } = createRepository();

  await repository.claim(TENANT_ID, claimInput);

  const response = {
    status: 200,
    body: {
      requestId: RECORD_ID,
      content: "Generated response",
    },
  };

  await repository.complete(TENANT_ID, RECORD_ID, response);

  const result = await repository.claim(TENANT_ID, claimInput);

  assert.deepEqual(result, {
    outcome: "replay",
    id: RECORD_ID,
    response,
  });
});

test("returns uncertain instead of allowing an automatic retry", async () => {
  const { repository } = createRepository();

  await repository.claim(TENANT_ID, claimInput);
  await repository.markUncertain(TENANT_ID, RECORD_ID);

  const result = await repository.claim(TENANT_ID, claimInput);

  assert.deepEqual(result, {
    outcome: "uncertain",
    id: RECORD_ID,
  });
});

test("rejects an empty idempotency key", async () => {
  const { repository } = createRepository();

  await assert.rejects(
    repository.claim(TENANT_ID, {
      key: "   ",
      requestHash: REQUEST_HASH,
    }),
    /Idempotency key/,
  );
});

test("rejects an invalid request hash", async () => {
  const { repository } = createRepository();

  await assert.rejects(
    repository.claim(TENANT_ID, {
      key: "request-123",
      requestHash: "invalid",
    }),
    /SHA-256/,
  );
});

test("rejects attempts to complete with a non-success HTTP status", async () => {
  const { repository } = createRepository();

  await assert.rejects(
    repository.complete(TENANT_ID, RECORD_ID, {
      status: 500,
      body: { error: "failed" },
    }),
    /successful HTTP status/,
  );
});

test("uses tenant-scoped SQL for record lookup and updates", async () => {
  const { repository, queries } = createRepository();

  await repository.claim(TENANT_ID, claimInput);
  await repository.claim(TENANT_ID, claimInput);

  await repository.complete(TENANT_ID, RECORD_ID, {
    status: 200,
    body: { content: "OK" },
  });

  const select = queries.find((query) =>
    query.sql.toUpperCase().startsWith("SELECT") &&
    query.sql.toUpperCase().includes("FROM LLM_IDEMPOTENCY_RECORDS"),
  );

  const update = queries.find((query) =>
    query.sql.toUpperCase().startsWith("UPDATE LLM_IDEMPOTENCY_RECORDS"),
  );

  assert.ok(select, "Expected an idempotency SELECT query");
  assert.ok(update, "Expected an idempotency UPDATE query");

  assert.match(select.sql, /WHERE tenant_id\s*=\s*\$1/i);
  assert.match(update.sql, /WHERE tenant_id\s*=\s*\$1/i);

  assert.deepEqual(select.values, [TENANT_ID, claimInput.key]);
  assert.deepEqual(update.values.slice(0, 2), [TENANT_ID, RECORD_ID]);
});
