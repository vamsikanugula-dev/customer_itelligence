
export class AttemptTimeoutError extends Error {
  constructor(timeoutMs: number) {
    super(`Provider attempt timed out after ${timeoutMs}ms.`);
    this.name = "AttemptTimeoutError";
  }
}

export interface RetryOptions {
  /** Total attempts, including the first attempt. */
  readonly maxAttempts?: number;

  /** Timeout for each individual attempt. */
  readonly timeoutMs?: number;

  /** Initial exponential backoff delay. */
  readonly initialDelayMs?: number;

  /** Maximum backoff delay. */
  readonly maxDelayMs?: number;

  /** Injectable for deterministic tests. */
  readonly sleep?: (ms: number) => Promise<void>;
  readonly random?: () => number;
}

const RETRYABLE_STATUSES = new Set([
  408, 409, 429, 500, 502, 503, 504,
]);

const RETRYABLE_NETWORK_CODES = new Set([
  "ECONNRESET",
  "ETIMEDOUT",
  "EAI_AGAIN",
  "ECONNREFUSED",
  "ENOTFOUND",
  "ECONNABORTED",
  "UND_ERR_CONNECT_TIMEOUT",
  "UND_ERR_SOCKET",
]);

function getProperty(
  value: unknown,
  property: string,
): unknown {
  if (typeof value !== "object" || value === null) {
    return undefined;
  }

  return (value as Record<string, unknown>)[property];
}

export function isRetryableError(error: unknown): boolean {
  if (error instanceof AttemptTimeoutError) {
    return true;
  }

  const status =
    getProperty(error, "status") ??
    getProperty(error, "statusCode");

  if (
    typeof status === "number" &&
    RETRYABLE_STATUSES.has(status)
  ) {
    return true;
  }

  const code = getProperty(error, "code");
  if (
    typeof code === "string" &&
    RETRYABLE_NETWORK_CODES.has(code)
  ) {
    return true;
  }

  const cause = getProperty(error, "cause");

  if (cause !== undefined && cause !== error) {
    const causeCode = getProperty(cause, "code");

    if (
      typeof causeCode === "string" &&
      RETRYABLE_NETWORK_CODES.has(causeCode)
    ) {
      return true;
    }
  }

  return false;
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function runWithTimeout<T>(
  operation: (signal: AbortSignal) => Promise<T>,
  timeoutMs: number,
): Promise<T> {
  const controller = new AbortController();

  let timeoutHandle: ReturnType<typeof setTimeout> | undefined;

  const timeoutPromise = new Promise<never>((_, reject) => {
    timeoutHandle = setTimeout(() => {
      controller.abort();
      reject(new AttemptTimeoutError(timeoutMs));
    }, timeoutMs);
  });

  try {
    return await Promise.race([
      operation(controller.signal),
      timeoutPromise,
    ]);
  } finally {
    if (timeoutHandle !== undefined) {
      clearTimeout(timeoutHandle);
    }
  }
}

export async function withRetry<T>(
  operation: (signal: AbortSignal) => Promise<T>,
  options: RetryOptions = {},
): Promise<T> {
  const {
    maxAttempts = 3,
    timeoutMs = 30_000,
    initialDelayMs = 250,
    maxDelayMs = 5_000,
    sleep: sleepFn = sleep,
    random = Math.random,
  } = options;

  if (!Number.isInteger(maxAttempts) || maxAttempts < 1) {
    throw new Error("maxAttempts must be a positive integer.");
  }

  if (!Number.isFinite(timeoutMs) || timeoutMs <= 0) {
    throw new Error("timeoutMs must be greater than zero.");
  }

  if (!Number.isFinite(initialDelayMs) || initialDelayMs < 0) {
    throw new Error("initialDelayMs cannot be negative.");
  }

  if (!Number.isFinite(maxDelayMs) || maxDelayMs < 0) {
    throw new Error("maxDelayMs cannot be negative.");
  }

  for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
    try {
      return await runWithTimeout(operation, timeoutMs);
    } catch (error) {
      if (
        attempt === maxAttempts ||
        !isRetryableError(error)
      ) {
        throw error;
      }

      const exponentialDelay = Math.min(
        maxDelayMs,
        initialDelayMs * 2 ** (attempt - 1),
      );

      // Full jitter: random delay between zero and the exponential cap.
      const randomValue = Math.min(1, Math.max(0, random()));
      const delayMs = Math.floor(exponentialDelay * randomValue);

      await sleepFn(delayMs);
    }
  }

  throw new Error("Retry loop exited unexpectedly.");
}
