
import assert from "node:assert/strict";
import type { AddressInfo } from "node:net";
import { test } from "node:test";
import { SignJWT } from "jose";
import { ProviderError } from "../src/providers/errors.js";

import { createGatewayServer } from "../src/server.js";
import type { JwtAuthConfig } from "../src/auth/jwt.js";

const authConfig: JwtAuthConfig = {
  secret: "integration-test-secret-with-at-least-32-bytes",
  issuer: "customer-intelligence",
  audience: "llm-gateway",
};

const tenantId = "123e4567-e89b-42d3-a456-426614174000";

const successfulResult = {
  requestId: "test-request-123",
  provider: "bedrock-mantle",
  model: "zai.glm-4.7-flash",
  content: "RAG combines retrieval with generation.",
  usage: {
    inputTokens: 12,
    outputTokens: 9,
    source: "actual",
  },
  stopReason: "stop",
  latencyMs: 125,
};

const validRequestBody = {
  model: "glm-flash",
  messages: [
    {
      role: "user",
      content: "Explain RAG.",
    },
  ],
  maxTokens: 100,
};

async function createToken(): Promise<string> {
  const now = Math.floor(Date.now() / 1000);

  return new SignJWT({
    tenant_id: tenantId,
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
  dependencies: NonNullable<
    Parameters<typeof createGatewayServer>[1]
  > = {},
): Promise<void> {
  const server = createGatewayServer(config, dependencies);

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

async function invokeRequest(
  baseUrl: string,
  token: string,
  idempotencyKey?: string,
  body: unknown = validRequestBody,
) {
  return fetch(`${baseUrl}/v1/llm/invoke`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
      ...(idempotencyKey
        ? { "Idempotency-Key": idempotencyKey }
        : {}),
    },
    body: JSON.stringify(body),
  });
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

test("protected route accepts a valid token before model implementation", async () => {
  const token = await createToken();

  await withServer(async (baseUrl) => {
    const response = await fetch(`${baseUrl}/v1/llm/invoke`, {
      method: "POST",
      headers: { Authorization: `Bearer ${token}` },
    });
    const body = await response.json();

    assert.equal(response.status, 503);
    assert.deepEqual(body, {
      error: "model_invocation_unavailable",
    });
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

  await withServer(
    async (baseUrl) => {
      const response = await fetch(`${baseUrl}/health/ready`);

      assert.equal(response.status, 200);
      assert.deepEqual(await response.json(), {
        status: "ready",
        service: "llm-gateway",
      });
    },
    authConfig,
    { pool: pool as never },
  );
});

test("readiness returns 503 when PostgreSQL is unavailable", async () => {
  const pool = {
    query: async () => {
      throw new Error("Database connection failed.");
    },
  };

  await withServer(
    async (baseUrl) => {
      const response = await fetch(`${baseUrl}/health/ready`);

      assert.equal(response.status, 503);
      assert.deepEqual(await response.json(), {
        error: "database_unavailable",
        service: "llm-gateway",
      });
    },
    authConfig,
    { pool: pool as never },
  );
});

test("successful invocation records usage for the authenticated tenant", async () => {
  const token = await createToken();
  const recordedCalls: unknown[][] = [];

  const invoker = {
    invoke: async () => successfulResult,
  };

  const usageRepository = {
    record: async (...args: unknown[]) => {
      recordedCalls.push(args);
      return {
        id: "usage-event-123",
        duplicate: false,
      };
    },
  };

  await withServer(
    async (baseUrl) => {
      const response = await invokeRequest(baseUrl, token);
      const body = await response.json();

      assert.equal(response.status, 200);
      assert.equal(body.requestId, successfulResult.requestId);
      assert.equal(body.content, successfulResult.content);

      assert.equal(recordedCalls.length, 1);
      assert.equal(recordedCalls[0][0], tenantId);

      assert.deepEqual(recordedCalls[0][1], {
        requestId: successfulResult.requestId,
        provider: successfulResult.provider,
        model: successfulResult.model,
        operation: "chat.completion",
        inputTokens: 12,
        outputTokens: 9,
        inputCost: "0.00000084",
        outputCost: "0.0000036",
        currency: "USD",
        usageSource: "actual",
        latencyMs: 125,
      });
    },
    authConfig,
    {
      invoker: invoker as never,
      usageRepository: usageRepository as never,
    },
  );
});

test("usage recording failure returns 503", async () => {
  const token = await createToken();

  const invoker = {
    invoke: async () => successfulResult,
  };

  const usageRepository = {
    record: async () => {
      throw new Error("Database write failed.");
    },
  };

  await withServer(
    async (baseUrl) => {
      const response = await invokeRequest(baseUrl, token);
      const body = await response.json();

      assert.equal(response.status, 503);
      assert.deepEqual(body, {
        error: "usage_recording_failed",
      });
    },
    authConfig,
    {
      invoker: invoker as never,
      usageRepository: usageRepository as never,
    },
  );
});

test("failed model invocation does not record usage", async () => {
  const token = await createToken();
  let recordCallCount = 0;

  const invoker = {
    invoke: async () => {
      throw new Error("Provider unavailable.");
    },
  };

  const usageRepository = {
    record: async () => {
      recordCallCount += 1;
      return {
        id: "usage-event-123",
        duplicate: false,
      };
    },
  };

  await withServer(
    async (baseUrl) => {
      const response = await invokeRequest(baseUrl, token);
      const body = await response.json();

      assert.equal(response.status, 502);
      assert.deepEqual(body, {
        error: "provider_invocation_failed",
      });

      assert.equal(recordCallCount, 0);
    },
    authConfig,
    {
      invoker: invoker as never,
      usageRepository: usageRepository as never,
    },
  );
});

test("idempotent invocation replays the stored response without invoking provider twice", async () => {
  const token = await createToken();

  let providerCallCount = 0;
  let claimCount = 0;
  let storedResponse: {
    status: number;
    body: Record<string, unknown>;
  } | null = null;

  const recordId = "idempotency-record-123";

  const invoker = {
    invoke: async (request: { requestId: string }) => {
      providerCallCount += 1;

      assert.equal(request.requestId, recordId);

      return {
        ...successfulResult,
        requestId: request.requestId,
      };
    },
  };

  const usageRepository = {
    record: async () => ({
      id: "usage-event-123",
      duplicate: false,
    }),
  };

  const idempotencyRepository = {
    claim: async () => {
      claimCount += 1;

      if (claimCount === 1) {
        return {
          outcome: "claimed",
          id: recordId,
        };
      }

      assert.ok(storedResponse);

      return {
        outcome: "replay",
        id: recordId,
        response: storedResponse,
      };
    },

    complete: async (
      _tenantId: string,
      _id: string,
      response: {
        status: number;
        body: Record<string, unknown>;
      },
    ) => {
      storedResponse = response;
    },

    markUncertain: async () => {
      throw new Error("Should not mark a successful request uncertain.");
    },
  };

  await withServer(
    async (baseUrl) => {
      const firstResponse = await invokeRequest(
        baseUrl,
        token,
        "request-key-001",
      );

      const firstBody = await firstResponse.json();

      assert.equal(firstResponse.status, 200);
      assert.equal(firstBody.requestId, recordId);

      const secondResponse = await invokeRequest(
        baseUrl,
        token,
        "request-key-001",
      );

      const secondBody = await secondResponse.json();

      assert.equal(secondResponse.status, 200);
      assert.deepEqual(secondBody, firstBody);

      assert.equal(providerCallCount, 1);
      assert.equal(claimCount, 2);
    },
    authConfig,
    {
      invoker: invoker as never,
      usageRepository: usageRepository as never,
      idempotencyRepository: idempotencyRepository as never,
    },
  );
});

test("same idempotency key with a different payload returns 409", async () => {
  const token = await createToken();

  let providerCallCount = 0;

  const invoker = {
    invoke: async () => {
      providerCallCount += 1;
      return successfulResult;
    },
  };

  const usageRepository = {
    record: async () => ({
      id: "usage-event-123",
      duplicate: false,
    }),
  };

  const idempotencyRepository = {
    claim: async () => ({
      outcome: "conflict",
      id: "idempotency-record-123",
    }),
    complete: async () => {},
    markUncertain: async () => {},
  };

  await withServer(
    async (baseUrl) => {
      const changedBody = {
        ...validRequestBody,
        maxTokens: 200,
      };

      const response = await invokeRequest(
        baseUrl,
        token,
        "request-key-002",
        changedBody,
      );

      const body = await response.json();

      assert.equal(response.status, 409);
      assert.equal(body.error, "idempotency_key_reused");
      assert.equal(providerCallCount, 0);
    },
    authConfig,
    {
      invoker: invoker as never,
      usageRepository: usageRepository as never,
      idempotencyRepository: idempotencyRepository as never,
    },
  );
});

test("request already in progress returns 409 without invoking provider", async () => {
  const token = await createToken();

  let providerCallCount = 0;

  const invoker = {
    invoke: async () => {
      providerCallCount += 1;
      return successfulResult;
    },
  };

  const idempotencyRepository = {
    claim: async () => ({
      outcome: "in_progress",
      id: "idempotency-record-123",
    }),
    complete: async () => {},
    markUncertain: async () => {},
  };

  await withServer(
    async (baseUrl) => {
      const response = await invokeRequest(
        baseUrl,
        token,
        "request-key-003",
      );

      const body = await response.json();

      assert.equal(response.status, 409);
      assert.equal(body.error, "request_in_progress");
      assert.equal(response.headers.get("retry-after"), "1");
      assert.equal(providerCallCount, 0);
    },
    authConfig,
    {
      invoker: invoker as never,
      usageRepository: {
        record: async () => ({
          id: "usage-event-123",
          duplicate: false,
        }),
      } as never,
      idempotencyRepository: idempotencyRepository as never,
    },
  );
});

test("uncertain request returns 409 without invoking provider again", async () => {
  const token = await createToken();

  let providerCallCount = 0;

  const invoker = {
    invoke: async () => {
      providerCallCount += 1;
      return successfulResult;
    },
  };

  const idempotencyRepository = {
    claim: async () => ({
      outcome: "uncertain",
      id: "idempotency-record-123",
    }),
    complete: async () => {},
    markUncertain: async () => {},
  };

  await withServer(
    async (baseUrl) => {
      const response = await invokeRequest(
        baseUrl,
        token,
        "request-key-004",
      );

      const body = await response.json();

      assert.equal(response.status, 409);
      assert.equal(body.error, "request_outcome_uncertain");
      assert.equal(providerCallCount, 0);
    },
    authConfig,
    {
      invoker: invoker as never,
      usageRepository: {
        record: async () => ({
          id: "usage-event-123",
          duplicate: false,
        }),
      } as never,
      idempotencyRepository: idempotencyRepository as never,
    },
  );
});

test("provider failure marks a claimed idempotency request uncertain", async () => {
  const token = await createToken();

  let providerCallCount = 0;
  let uncertainCallCount = 0;

  const invoker = {
    invoke: async () => {
      providerCallCount += 1;
      throw new Error("Provider connection failed.");
    },
  };

  const idempotencyRepository = {
    claim: async () => ({
      outcome: "claimed",
      id: "idempotency-record-123",
    }),
    complete: async () => {},
    markUncertain: async (
      receivedTenantId: string,
      receivedId: string,
    ) => {
      assert.equal(receivedTenantId, tenantId);
      assert.equal(receivedId, "idempotency-record-123");
      uncertainCallCount += 1;
    },
  };

  await withServer(
    async (baseUrl) => {
      const response = await invokeRequest(
        baseUrl,
        token,
        "request-key-005",
      );

      const body = await response.json();

      assert.equal(response.status, 502);
      assert.equal(body.error, "provider_invocation_failed");

      assert.equal(providerCallCount, 1);
      assert.equal(uncertainCallCount, 1);
    },
    authConfig,
    {
      invoker: invoker as never,
      usageRepository: {
        record: async () => ({
          id: "usage-event-123",
          duplicate: false,
        }),
      } as never,
      idempotencyRepository: idempotencyRepository as never,
    },
  );
});

test("provider errors map to the correct HTTP status and safe response", async () => {
  const token = await createToken();

  const scenarios = [
    { category: "authentication", retryable: false, status: 502 },
    { category: "rate_limit", retryable: true, status: 429 },
    { category: "timeout", retryable: true, status: 504 },
    { category: "unavailable", retryable: true, status: 503 },
    { category: "request_rejected", retryable: false, status: 400 },
    { category: "invalid_response", retryable: false, status: 502 },
    { category: "unknown", retryable: false, status: 502 },
  ] as const;

  let invocationCount = 0;

  const invoker = {
    invoke: async () => {
      const scenario = scenarios[invocationCount];
      invocationCount += 1;

      throw new ProviderError("Internal provider error details", {
        category: scenario.category,
        retryable: scenario.retryable,
      });
    },
  };

  const usageRepository = {
    record: async () => ({
      id: "usage-event-123",
      duplicate: false,
    }),
  };

  await withServer(
    async (baseUrl) => {
      for (const scenario of scenarios) {
        const response = await invokeRequest(baseUrl, token);
        const body = await response.json();

        assert.equal(response.status, scenario.status);

        assert.deepEqual(body, {
          error: "provider_error",
          category: scenario.category,
          retryable: scenario.retryable,
        });

        assert.equal(
          JSON.stringify(body).includes(
            "Internal provider error details",
          ),
          false,
        );
      }

      assert.equal(invocationCount, scenarios.length);
    },
    authConfig,
    {
      invoker: invoker as never,
      usageRepository: usageRepository as never,
    },
  );
});


test("client disconnect aborts invocation and marks idempotency uncertain", async () => {
  const token = await createToken();

  let receivedSignal: AbortSignal | undefined;
  let uncertainCallCount = 0;

  let markStarted!: () => void;
  const started = new Promise<void>((resolve) => {
    markStarted = resolve;
  });

  let markUncertain!: () => void;
  const uncertain = new Promise<void>((resolve) => {
    markUncertain = resolve;
  });

  const invoker = {
    invoke: async (
      _request: unknown,
      options?: { signal?: AbortSignal },
    ) => {
      receivedSignal = options?.signal;
      markStarted();

      return new Promise((_, reject) => {
        options?.signal?.addEventListener(
          "abort",
          () => {
            reject(
              Object.assign(new Error("Request aborted"), {
                name: "AbortError",
              }),
            );
          },
          { once: true },
        );
      });
    },
  };

  const idempotencyRepository = {
    claim: async () => ({
      outcome: "claimed",
      id: "cancelled-request-123",
    }),

    complete: async () => {
      throw new Error("Cancelled request should not complete.");
    },

    markUncertain: async (
      receivedTenantId: string,
      receivedId: string,
    ) => {
      assert.equal(receivedTenantId, tenantId);
      assert.equal(receivedId, "cancelled-request-123");

      uncertainCallCount += 1;
      markUncertain();
    },
  };

  const usageRepository = {
    record: async () => ({
      id: "usage-event-123",
      duplicate: false,
    }),
  };

  await withServer(
    async (baseUrl) => {
      const controller = new AbortController();

      const request = fetch(
        `${baseUrl}/v1/llm/invoke`,
        {
          method: "POST",
          headers: {
            Authorization: `Bearer ${token}`,
            "Content-Type": "application/json",
            "Idempotency-Key": "cancel-test-key",
          },
          body: JSON.stringify(validRequestBody),
          signal: controller.signal,
        },
      );

      await started;

      controller.abort();

      await assert.rejects(
        request,
        (error: unknown) =>
          error instanceof Error &&
          error.name === "AbortError",
      );

      await uncertain;

      assert.ok(receivedSignal instanceof AbortSignal);
      assert.equal(receivedSignal.aborted, true);
      assert.equal(uncertainCallCount, 1);
    },
    authConfig,
    {
      invoker: invoker as never,
      usageRepository: usageRepository as never,
      idempotencyRepository: idempotencyRepository as never,
    },
  );
});
