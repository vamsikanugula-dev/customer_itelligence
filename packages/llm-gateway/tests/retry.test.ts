
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  AttemptTimeoutError,
  isRetryableError,
  withRetry,
} from "../src/routing/retry.js";

test("retries a rate-limit error and succeeds", async () => {
  let attempts = 0;
  const delays: number[] = [];

  const result = await withRetry(
    async () => {
      attempts += 1;

      if (attempts === 1) {
        throw Object.assign(new Error("Rate limited"), {
          status: 429,
        });
      }

      return "success";
    },
    {
      maxAttempts: 3,
      initialDelayMs: 100,
      random: () => 0.5,
      sleep: async (ms) => {
        delays.push(ms);
      },
    },
  );

  assert.equal(result, "success");
  assert.equal(attempts, 2);
  assert.deepEqual(delays, [50]);
});

test("does not retry a permanent client error", async () => {
  let attempts = 0;

  await assert.rejects(
    withRetry(
      async () => {
        attempts += 1;
        throw Object.assign(new Error("Bad request"), {
          status: 400,
        });
      },
      {
        maxAttempts: 3,
        sleep: async () => {},
      },
    ),
    /Bad request/,
  );

  assert.equal(attempts, 1);
});

test("stops after reaching the maximum attempts", async () => {
  let attempts = 0;

  await assert.rejects(
    withRetry(
      async () => {
        attempts += 1;
        throw Object.assign(new Error("Server unavailable"), {
          status: 503,
        });
      },
      {
        maxAttempts: 3,
        sleep: async () => {},
      },
    ),
    /Server unavailable/,
  );

  assert.equal(attempts, 3);
});

test("recognizes network errors as retryable", () => {
  const error = Object.assign(new Error("Connection reset"), {
    code: "ECONNRESET",
  });

  assert.equal(isRetryableError(error), true);
});

test("recognizes attempt timeouts as retryable", () => {
  assert.equal(
    isRetryableError(new AttemptTimeoutError(1000)),
    true,
  );
});

test("aborts an attempt when its timeout expires", async () => {
  let signalAborted = false;

  await assert.rejects(
    withRetry(
      async (signal) =>
        new Promise<string>((_, reject) => {
          signal.addEventListener("abort", () => {
            signalAborted = true;
            reject(new Error("Request aborted"));
          });
        }),
      {
        maxAttempts: 1,
        timeoutMs: 20,
      },
    ),
    /timed out/,
  );

  assert.equal(signalAborted, true);
});
