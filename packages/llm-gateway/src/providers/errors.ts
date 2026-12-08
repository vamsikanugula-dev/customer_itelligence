
export type ProviderErrorCategory =
  | "authentication"
  | "rate_limit"
  | "timeout"
  | "unavailable"
  | "request_rejected"
  | "invalid_response"
  | "unknown";

export interface ProviderErrorOptions {
  readonly category: ProviderErrorCategory;
  readonly retryable: boolean;
  readonly upstreamStatus?: number;
  readonly cause?: unknown;
}

export class ProviderError extends Error {
  readonly category: ProviderErrorCategory;
  readonly retryable: boolean;
  readonly upstreamStatus?: number;

  constructor(message: string, options: ProviderErrorOptions) {
    super(message, { cause: options.cause });

    this.name = "ProviderError";
    this.category = options.category;
    this.retryable = options.retryable;

    if (options.upstreamStatus !== undefined) {
      this.upstreamStatus = options.upstreamStatus;
    }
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

export function normalizeProviderError(error: unknown): ProviderError {
  if (error instanceof ProviderError) {
    return error;
  }

  const status = getProperty(error, "status");
  const code = getProperty(error, "code");
  const name = getProperty(error, "name");

  if (status === 401 || status === 403) {
    return new ProviderError("Provider authentication failed.", {
      category: "authentication",
      retryable: false,
      upstreamStatus: status,
      cause: error,
    });
  }

  if (status === 429) {
    return new ProviderError("Provider rate limit exceeded.", {
      category: "rate_limit",
      retryable: true,
      upstreamStatus: 429,
      cause: error,
    });
  }

  if (status === 408 || name === "AbortError") {
    return new ProviderError("Provider request timed out.", {
      category: "timeout",
      retryable: true,
      ...(typeof status === "number" ? { upstreamStatus: status } : {}),
      cause: error,
    });
  }

  if (typeof status === "number" && status >= 500 && status <= 599) {
    return new ProviderError("Provider service is unavailable.", {
      category: "unavailable",
      retryable: true,
      upstreamStatus: status,
      cause: error,
    });
  }

  if (status === 400 || status === 404 || status === 422) {
    return new ProviderError("Provider rejected the invocation request.", {
      category: "request_rejected",
      retryable: false,
      upstreamStatus: status,
      cause: error,
    });
  }

  const retryableNetworkCodes = new Set([
    "ECONNRESET",
    "ETIMEDOUT",
    "EAI_AGAIN",
    "ECONNREFUSED",
    "ENOTFOUND",
    "ECONNABORTED",
    "UND_ERR_CONNECT_TIMEOUT",
    "UND_ERR_SOCKET",
  ]);

  if (typeof code === "string" && retryableNetworkCodes.has(code)) {
    return new ProviderError("Provider network request failed.", {
      category: "unavailable",
      retryable: true,
      cause: error,
    });
  }

  return new ProviderError("Provider invocation failed.", {
    category: "unknown",
    retryable: false,
    cause: error,
  });
}
