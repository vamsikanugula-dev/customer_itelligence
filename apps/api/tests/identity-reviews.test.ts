import assert from "node:assert/strict";
import { test } from "node:test";
import { SignJWT } from "jose";
import type { Pool } from "pg";

import type { JwtAuthConfig } from "../src/auth/jwt.js";
import { IdentityReviewRepository } from "../src/db/identity-review-repository.js";
import { createApiServer } from "../src/server.js";

const authConfig: JwtAuthConfig = {
  secret: "integration-test-secret-with-at-least-32-bytes",
  issuer: "customer-intelligence",
  audience: "customer-intelligence-api",
};

const tenantId = "123e4567-e89b-42d3-a456-426614174000";
const reviewId = "123e4567-e89b-42d3-a456-426614174001";
const assigneeId = "123e4567-e89b-42d3-a456-426614174002";

interface QueryCall {
  readonly text: string;
  readonly values: readonly unknown[] | undefined;
}

interface FakePoolOptions {
  readonly reviews?: readonly Record<string, unknown>[];
  readonly updated?: Record<string, unknown> | null;
  readonly readyError?: Error;
}

function createFakePool(options: FakePoolOptions = {}) {
  const calls: QueryCall[] = [];
  const reviews = options.reviews ?? [];
  const updated =
    options.updated === undefined
      ? { id: reviewId, status: "in_review" }
      : options.updated;

  const client = {
    on: () => {},
    removeListener: () => {},
    release: () => {},
    query: async (text: string, values?: readonly unknown[]) => {
      calls.push({ text, values });

      if (text.includes("FROM identity_review_queue")) {
        return { rows: reviews, rowCount: reviews.length };
      }

      if (text.includes("UPDATE identity_review_queue")) {
        const rows = updated === null ? [] : [updated];
        return { rows, rowCount: rows.length };
      }

      return { rows: [{ "?column?": 1 }], rowCount: 1 };
    },
  };

  const pool = {
    query: async (text: string, values?: readonly unknown[]) => {
      calls.push({ text, values });

      if (options.readyError) {
        throw options.readyError;
      }

      return { rows: [{ "?column?": 1 }], rowCount: 1 };
    },
    connect: async () => client,
  };

  return { pool: pool as unknown as Pool, calls };
}

async function createToken(): Promise<string> {
  const now = Math.floor(Date.now() / 1000);

  return new SignJWT({ tenant_id: tenantId })
    .setProtectedHeader({ alg: "HS256" })
    .setIssuer(authConfig.issuer)
    .setAudience(authConfig.audience)
    .setSubject("identity-api-test")
    .setIssuedAt(now)
    .setExpirationTime(now + 60)
    .sign(new TextEncoder().encode(authConfig.secret));
}

test("health and readiness endpoints respond without authentication", async () => {
  const { pool } = createFakePool();
  const app = createApiServer({ jwtAuth: authConfig, pool });

  try {
    const health = await app.inject({ method: "GET", url: "/health" });
    assert.equal(health.statusCode, 200);
    assert.deepEqual(health.json(), {
      status: "ok",
      service: "customer-intelligence-api",
    });

    const ready = await app.inject({ method: "GET", url: "/ready" });
    assert.equal(ready.statusCode, 200);
    assert.deepEqual(ready.json(), {
      status: "ready",
      database: "connected",
    });
  } finally {
    await app.close();
  }
});

test("readiness returns 503 when the database check fails", async () => {
  const { pool } = createFakePool({
    readyError: new Error("database unavailable"),
  });
  const app = createApiServer({ jwtAuth: authConfig, pool });

  try {
    const response = await app.inject({ method: "GET", url: "/ready" });
    assert.equal(response.statusCode, 503);
    assert.deepEqual(response.json(), {
      status: "not_ready",
      database: "unavailable",
    });
  } finally {
    await app.close();
  }
});

test("review routes require a valid bearer token", async () => {
  const { pool } = createFakePool();
  const app = createApiServer({ jwtAuth: authConfig, pool });

  try {
    const missing = await app.inject({
      method: "GET",
      url: "/api/identity/reviews",
    });
    assert.equal(missing.statusCode, 401);

    const forged = await app.inject({
      method: "GET",
      url: "/api/identity/reviews",
      headers: { authorization: "Bearer forged-token" },
    });
    assert.equal(forged.statusCode, 401);
  } finally {
    await app.close();
  }
});

test("GET /api/identity/reviews scopes the query to the token tenant", async () => {
  const review = {
    id: reviewId,
    tenant_id: tenantId,
    evidence_id: "123e4567-e89b-42d3-a456-426614174003",
    decision_id: null,
    status: "pending",
    reason: "Ambiguous account match",
    candidate_entities: [],
    resolution: null,
    assigned_to: null,
  };
  const { pool, calls } = createFakePool({ reviews: [review] });
  const app = createApiServer({ jwtAuth: authConfig, pool });
  const token = await createToken();

  try {
    const response = await app.inject({
      method: "GET",
      url: "/api/identity/reviews?limit=25",
      headers: { authorization: `Bearer ${token}` },
    });

    assert.equal(response.statusCode, 200);
    assert.deepEqual(response.json(), { reviews: [review] });
    assert.ok(
      calls.some(
        (call) =>
          call.text.includes("set_config('app.tenant_id'") &&
          call.values?.[0] === tenantId,
      ),
    );
    assert.ok(
      calls.some(
        (call) =>
          call.text.includes("LIMIT $2") &&
          call.values?.[0] === tenantId &&
          call.values?.[1] === 25,
      ),
    );
  } finally {
    await app.close();
  }
});

test("PATCH /api/identity/reviews/:id validates input and returns 404", async () => {
  const { pool, calls } = createFakePool({ updated: null });
  const app = createApiServer({ jwtAuth: authConfig, pool });
  const token = await createToken();

  try {
    const invalid = await app.inject({
      method: "PATCH",
      url: `/api/identity/reviews/${reviewId}`,
      headers: { authorization: `Bearer ${token}` },
      payload: { status: "unknown" },
    });
    assert.equal(invalid.statusCode, 400);

    const missing = await app.inject({
      method: "PATCH",
      url: `/api/identity/reviews/${reviewId}`,
      headers: { authorization: `Bearer ${token}` },
      payload: { status: "in_review" },
    });
    assert.equal(missing.statusCode, 404);
    assert.ok(calls.some((call) => call.text.includes("UPDATE identity_review_queue")));
  } finally {
    await app.close();
  }
});

test("PATCH preserves omitted review fields and accepts explicit nulls", async () => {
  const updated = {
    id: reviewId,
    status: "resolved",
    resolution: { entity_id: "confirmed" },
    assigned_to: assigneeId,
  };
  const { pool, calls } = createFakePool({ updated });
  const app = createApiServer({ jwtAuth: authConfig, pool });
  const token = await createToken();

  try {
    const response = await app.inject({
      method: "PATCH",
      url: `/api/identity/reviews/${reviewId}`,
      headers: { authorization: `Bearer ${token}` },
      payload: {
        status: "resolved",
        resolution: { entity_id: "confirmed" },
        assignedTo: assigneeId,
      },
    });
    assert.equal(response.statusCode, 200);
    assert.deepEqual(response.json(), { review: updated });

    const update = calls.find((call) =>
      call.text.includes("UPDATE identity_review_queue"),
    );
    assert.ok(update);
    assert.match(update.text, /status = \$1/);
    assert.match(update.text, /resolution = \$2/);
    assert.match(update.text, /assigned_to = \$3/);
    assert.deepEqual(update.values, [
      "resolved",
      JSON.stringify({ entity_id: "confirmed" }),
      assigneeId,
      tenantId,
      reviewId,
    ]);
  } finally {
    await app.close();
  }
});

test("repository updateStatus leaves omitted fields untouched", async () => {
  const { pool, calls } = createFakePool();
  const repository = new IdentityReviewRepository(pool);

  await repository.updateStatus(tenantId, reviewId, "in_review");

  const update = calls.find((call) =>
    call.text.includes("UPDATE identity_review_queue"),
  );
  assert.ok(update);
  assert.match(update.text, /status = \$1/);
  assert.doesNotMatch(update.text, /resolution =/);
  assert.doesNotMatch(update.text, /assigned_to =/);
  assert.deepEqual(update.values, ["in_review", tenantId, reviewId]);
});
