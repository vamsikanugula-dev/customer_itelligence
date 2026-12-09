
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  normalizeProviderError,
  ProviderError,
  type ProviderErrorCategory,
} from "../src/providers/errors.js";

import { isRetryableError } from "../src/routing/retry.js";

function sdkError(
  properties: Record<string, unknown>,
): Error {
  return Object.assign(new Error("SDK error"), properties);
}

function assertNormalized(
  input: unknown,
  expected: {
    category: ProviderErrorCategory;
    retryable: boolean;
    upstreamStatus?: number;
  },
): ProviderError {
  const result = normalizeProviderError(input);

  assert.ok(result instanceof ProviderError);
  assert.equal(result.category, expected.category);
  assert.equal(result.retryable, expected.retryable);
  assert.equal(result.upstreamStatus, expected.upstreamStatus);

  return result;
}

test("normalizes authentication failures", () => {
  for (const status of [401, 403]) {
    const result = assertNormalized(
      sdkError({ status }),
      {
        category: "authentication",
        retryable: false,
        upstreamStatus: status,
      },
    );

    assert.equal(result.message, "Provider authentication failed.");
  }
});

test("normalizes rate-limit failures", () => {
  const result = assertNormalized(
    sdkError({ status: 429 }),
    {
      category: "rate_limit",
      retryable: true,
      upstreamStatus: 429,
    },
  );

  assert.equal(result.message, "Provider rate limit exceeded.");
});

test("normalizes timeout status 408", () => {
  assertNormalized(
    sdkError({ status: 408 }),
    {
      category: "timeout",
      retryable: true,
      upstreamStatus: 408,
    },
  );
});

test("normalizes AbortError", () => {
  const error = Object.assign(new Error("Aborted"), {
    name: "AbortError",
  });

  assertNormalized(error, {
    category: "timeout",
    retryable: true,
  });
});

test("normalizes provider 5xx failures", () => {
  for (const status of [500, 502, 503, 504, 599]) {
    assertNormalized(
      sdkError({ status }),
      {
        category: "unavailable",
        retryable: true,
        upstreamStatus: status,
      },
    );
  }
});

test("normalizes rejected invocation requests", () => {
  for (const status of [400, 404, 422]) {
    assertNormalized(
      sdkError({ status }),
      {
        category: "request_rejected",
        retryable: false,
        upstreamStatus: status,
      },
    );
  }
});

test("normalizes retryable network errors", () => {
  const codes = [
    "ECONNRESET",
    "ETIMEDOUT",
    "EAI_AGAIN",
    "ECONNREFUSED",
    "ENOTFOUND",
    "ECONNABORTED",
    "UND_ERR_CONNECT_TIMEOUT",
    "UND_ERR_SOCKET",
  ];

  for (const code of codes) {
    assertNormalized(
      sdkError({ code }),
      {
        category: "unavailable",
        retryable: true,
      },
    );
  }
});

test("normalizes unknown errors as non-retryable", () => {
  assertNormalized(
    new Error("Unexpected failure"),
    {
      category: "unknown",
      retryable: false,
    },
  );
});

test("normalizes non-object values as unknown errors", () => {
  for (const value of [null, undefined, "failure", 123]) {
    assertNormalized(value, {
      category: "unknown",
      retryable: false,
    });
  }
});

test("preserves an existing ProviderError", () => {
  const original = new ProviderError("Already normalized", {
    category: "rate_limit",
    retryable: true,
    upstreamStatus: 429,
  });

  const result = normalizeProviderError(original);

  assert.equal(result, original);
});

test("preserves the original error as cause", () => {
  const original = sdkError({ status: 503 });

  const result = normalizeProviderError(original);

  assert.equal(result.cause, original);
});

test("retry classification follows ProviderError.retryable", () => {
  const retryable = new ProviderError("Rate limited", {
    category: "rate_limit",
    retryable: true,
  });

  const permanent = new ProviderError("Authentication failed", {
    category: "authentication",
    retryable: false,
  });

  assert.equal(isRetryableError(retryable), true);
  assert.equal(isRetryableError(permanent), false);
});

test("invalid response errors are non-retryable", () => {
  const error = new ProviderError("Invalid provider response", {
    category: "invalid_response",
    retryable: false,
  });

  assert.equal(error.category, "invalid_response");
  assert.equal(isRetryableError(error), false);
});
