import assert from "node:assert/strict";
import type { AddressInfo } from "node:net";
import { test } from "node:test";
import { SignJWT } from "jose";

import { createGatewayServer } from "../src/server.js";
import type { JwtAuthConfig } from "../src/auth/jwt.js";

const authConfig: JwtAuthConfig = {
  secret: "integration-test-secret-with-at-least-32-bytes",
  issuer: "customer-intelligence",
  audience: "llm-gateway",
};

async function createToken(): Promise<string> {
  const now = Math.floor(Date.now() / 1000);

  return new SignJWT({
    tenant_id: "123e4567-e89b-42d3-a456-426614174000",
  })
    .setProtectedHeader({ alg: "HS256" })
    .setIssuer(authConfig.issuer)
    .setAudience(authConfig.audience)
    .setSubject("integration-test")
    .setIssuedAt(now)
    .setExpirationTime(now + 60)
    .sign(new TextEncoder().encode(authConfig.secret));
}

async function withServer(
  run: (baseUrl: string) => Promise<void>,
  config: JwtAuthConfig | null = authConfig,
): Promise<void> {
  const server = createGatewayServer(config);

  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });

  const address = server.address();

  if (!address || typeof address === "string") {
    throw new Error("Could not determine gateway test server address.");
  }

  const baseUrl = `http://127.0.0.1:${(address as AddressInfo).port}`;

  try {
    await run(baseUrl);
  } finally {
    await new Promise<void>((resolve, reject) => {
      server.close((error) => {
        if (error) reject(error);
        else resolve();
      });
    });
  }
}

test("GET /health/live returns alive status", async () => {
  await withServer(async (baseUrl) => {
    const response = await fetch(`${baseUrl}/health/live`);
    const body = await response.json();

    assert.equal(response.status, 200);
    assert.deepEqual(body, {
      status: "alive",
      service: "llm-gateway",
    });
  });
});

test("GET /health/ready returns ready status", async () => {
  await withServer(async (baseUrl) => {
    const response = await fetch(`${baseUrl}/health/ready`);
    const body = await response.json();

    assert.equal(response.status, 200);
    assert.deepEqual(body, {
      status: "ready",
      service: "llm-gateway",
    });
  });
});

test("unknown routes return 404", async () => {
  await withServer(async (baseUrl) => {
    const response = await fetch(`${baseUrl}/unknown`);
    const body = await response.json();

    assert.equal(response.status, 404);
    assert.deepEqual(body, { error: "not_found" });
  });
});

test("POST to a health route returns 405", async () => {
  await withServer(async (baseUrl) => {
    const response = await fetch(`${baseUrl}/health/live`, {
      method: "POST",
    });
    const body = await response.json();

    assert.equal(response.status, 405);
    assert.equal(response.headers.get("allow"), "GET");
    assert.deepEqual(body, { error: "method_not_allowed" });
  });
});

test("protected route rejects missing bearer token", async () => {
  await withServer(async (baseUrl) => {
    const response = await fetch(`${baseUrl}/v1/llm/invoke`, {
      method: "POST",
    });
    const body = await response.json();

    assert.equal(response.status, 401);
    assert.deepEqual(body, { error: "unauthorized" });
  });
});

test("protected route rejects invalid bearer token", async () => {
  await withServer(async (baseUrl) => {
    const response = await fetch(`${baseUrl}/v1/llm/invoke`, {
      method: "POST",
      headers: { Authorization: "Bearer forged-token" },
    });

    assert.equal(response.status, 401);
  });
});

test("protected route accepts a valid token before model implementation", async () => {
  const token = await createToken();

  await withServer(async (baseUrl) => {
    const response = await fetch(`${baseUrl}/v1/llm/invoke`, {
      method: "POST",
      headers: { Authorization: `Bearer ${token}` },
    });
    const body = await response.json();

    assert.equal(response.status, 501);
    assert.deepEqual(body, {
      error: "model_invocation_not_implemented",
    });
  });
});

test("protected route fails closed when authentication is not configured", async () => {
  await withServer(
    async (baseUrl) => {
      const response = await fetch(`${baseUrl}/v1/llm/invoke`, {
        method: "POST",
      });
      const body = await response.json();

      assert.equal(response.status, 503);
      assert.deepEqual(body, {
        error: "authentication_not_configured",
      });
    },
    null,
  );
});

test("GET to the protected POST route returns 405", async () => {
  await withServer(async (baseUrl) => {
    const response = await fetch(`${baseUrl}/v1/llm/invoke`);

    assert.equal(response.status, 405);
    assert.equal(response.headers.get("allow"), "POST");
  });
});
test("readiness checks PostgreSQL connectivity", async () => {
  const pool = {
    query: async () => ({ rows: [{ "?column?": 1 }] }),
  };

  const server = createGatewayServer(authConfig, {
    pool: pool as never,
  });

  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });

  const address = server.address();
  assert.ok(address && typeof address !== "string");

  try {
    const response = await fetch(
      `http://127.0.0.1:${address.port}/health/ready`,
    );

    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), {
      status: "ready",
      service: "llm-gateway",
    });
  } finally {
    await new Promise<void>((resolve, reject) => {
      server.close((error) => {
        if (error) reject(error);
        else resolve();
      });
    });
  }
});

test("readiness returns 503 when PostgreSQL is unavailable", async () => {
  const pool = {
    query: async () => {
      throw new Error("Database connection failed.");
    },
  };

  const server = createGatewayServer(authConfig, {
    pool: pool as never,
  });

  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });

  const address = server.address();
  assert.ok(address && typeof address !== "string");

  try {
    const response = await fetch(
      `http://127.0.0.1:${address.port}/health/ready`,
    );

    assert.equal(response.status, 503);
    assert.deepEqual(await response.json(), {
      error: "database_unavailable",
      service: "llm-gateway",
    });
  } finally {
    await new Promise<void>((resolve, reject) => {
      server.close((error) => {
        if (error) reject(error);
        else resolve();
      });
    });
  }
});
