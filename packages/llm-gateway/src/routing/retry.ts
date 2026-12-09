import { ProviderError } from "../providers/errors.js";

export class AttemptTimeoutError extends Error {
  constructor(timeoutMs: number) {
    super(`Provider attempt timed out after ${timeoutMs}ms.`);
    this.name = "AttemptTimeoutError";
  }
}

export interface RetryOptions {
  readonly maxAttempts?: number;
  readonly timeoutMs?: number;
  readonly initialDelayMs?: number;
  readonly maxDelayMs?: number;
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

function createAbortError(): Error {
  const error = new Error("Operation was aborted.");
  error.name = "AbortError";
  return error;
}

function throwIfAborted(signal?: AbortSignal): void {
  if (signal?.aborted) {
    throw createAbortError();
  }
}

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
  if (
    error instanceof Error &&
    error.name === "AbortError"
  ) {
    return false;
  }

  if (error instanceof ProviderError) {
    return error.retryable;
  }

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
  callerSignal?: AbortSignal,
): Promise<T> {
  throwIfAborted(callerSignal);

  const controller = new AbortController();

  let timeoutHandle: ReturnType<typeof setTimeout> | undefined;
  let rejectCallerAbort: ((error: Error) => void) | undefined;

  const callerAbortPromise = new Promise<never>((_, reject) => {
    rejectCallerAbort = reject;
  });

  const onCallerAbort = (): void => {
    controller.abort();
    rejectCallerAbort?.(createAbortError());
  };

  callerSignal?.addEventListener("abort", onCallerAbort, {
    once: true,
  });

  const timeoutPromise = new Promise<never>((_, reject) => {
    timeoutHandle = setTimeout(() => {
      controller.abort();
      reject(new AttemptTimeoutError(timeoutMs));
    }, timeoutMs);
  });

  try {
    throwIfAborted(callerSignal);

    return await Promise.race([
      Promise.resolve().then(() => operation(controller.signal)),
      timeoutPromise,
      ...(callerSignal ? [callerAbortPromise] : []),
    ]);
  } finally {
    if (timeoutHandle !== undefined) {
      clearTimeout(timeoutHandle);
    }

    callerSignal?.removeEventListener("abort", onCallerAbort);
  }
}

async function waitForRetry(
  delayMs: number,
  sleepFn: (ms: number) => Promise<void>,
  callerSignal?: AbortSignal,
): Promise<void> {
  throwIfAborted(callerSignal);

  if (!callerSignal) {
    await sleepFn(delayMs);
    return;
  }

  let rejectAbort: ((error: Error) => void) | undefined;

  const abortPromise = new Promise<never>((_, reject) => {
    rejectAbort = reject;
  });

  const onAbort = (): void => {
    rejectAbort?.(createAbortError());
  };

  callerSignal.addEventListener("abort", onAbort, {
    once: true,
  });

  try {
    await Promise.race([
      sleepFn(delayMs),
      abortPromise,
    ]);

    throwIfAborted(callerSignal);
  } finally {
    callerSignal.removeEventListener("abort", onAbort);
  }
}

export async function withRetry<T>(
  operation: (signal: AbortSignal) => Promise<T>,
  options: RetryOptions = {},
  callerSignal?: AbortSignal,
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
    throwIfAborted(callerSignal);

    try {
      return await runWithTimeout(
        operation,
        timeoutMs,
        callerSignal,
      );
    } catch (error) {
      if (callerSignal?.aborted) {
        throw createAbortError();
      }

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

      const randomValue = Math.min(1, Math.max(0, random()));
      const delayMs = Math.floor(exponentialDelay * randomValue);

      await waitForRetry(delayMs, sleepFn, callerSignal);
    }
  }

  throw new Error("Retry loop exited unexpectedly.");
}
