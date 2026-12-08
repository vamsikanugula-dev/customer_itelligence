
import {
  createServer,
  type IncomingMessage,
  type Server,
  type ServerResponse,
} from "node:http";
import { createHash, randomUUID } from "node:crypto";
import type { Pool } from "pg";

import {
  AuthenticationError,
  verifyAccessToken,
  type JwtAuthConfig,
} from "./auth/jwt.js";

import type {
  ChatMessage,
  MessageRole,
  ModelInvocationRequest,
} from "./providers/types.js";

import type { RoutedInvoker } from "./routing/invoker.js";
import { ModelRouteNotFoundError } from "./routing/router.js";

import type { UsageRepository } from "./usage/repository.js";
import { calculateUsageCost } from "./pricing/calculator.js";

import type { IdempotencyRepository } from "./idempotency/repository.js";

interface GatewayDependencies {
  readonly pool?: Pick<Pool, "query">;
  readonly invoker?: Pick<RoutedInvoker, "invoke">;
  readonly usageRepository?: Pick<UsageRepository, "record">;
  readonly idempotencyRepository?: Pick<
    IdempotencyRepository,
    "claim" | "complete" | "markUncertain"
  >;
}

interface InvocationBody {
  readonly model: string;
  readonly messages: readonly ChatMessage[];
  readonly maxTokens: number;
  readonly temperature?: number;
  readonly topP?: number;
}

interface ClaimedIdempotencyRecord {
  readonly tenantId: string;
  readonly id: string;
}

const MAX_BODY_BYTES = 1_000_000;

const VALID_ROLES = new Set<MessageRole>([
  "system",
  "user",
  "assistant",
]);

class InvalidRequestError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "InvalidRequestError";
  }
}

class UsageRecordingError extends Error {
  constructor() {
    super("Could not persist usage information.");
    this.name = "UsageRecordingError";
  }
}

function sendJson(
  response: ServerResponse,
  status: number,
  body: Record<string, unknown>,
  headers: Record<string, string> = {},
): void {
  response.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
    ...headers,
  });

  response.end(JSON.stringify(body));
}

async function readJsonBody(
  request: IncomingMessage,
): Promise<unknown> {
  const chunks: Buffer[] = [];
  let totalBytes = 0;

  for await (const chunk of request) {
    const buffer = Buffer.isBuffer(chunk)
      ? chunk
      : Buffer.from(chunk);

    totalBytes += buffer.length;

    if (totalBytes > MAX_BODY_BYTES) {
      throw new InvalidRequestError("Request body is too large.");
    }

    chunks.push(buffer);
  }

  if (totalBytes === 0) {
    throw new InvalidRequestError("Request body cannot be empty.");
  }

  try {
    return JSON.parse(Buffer.concat(chunks).toString("utf8")) as unknown;
  } catch {
    throw new InvalidRequestError("Request body must contain valid JSON.");
  }
}

function validateInvocationBody(value: unknown): InvocationBody {
  if (
    typeof value !== "object" ||
    value === null ||
    Array.isArray(value)
  ) {
    throw new InvalidRequestError("Request body must be a JSON object.");
  }

  const body = value as Record<string, unknown>;

  if (
    typeof body.model !== "string" ||
    !body.model.trim() ||
    body.model.length > 200
  ) {
    throw new InvalidRequestError("A valid model is required.");
  }

  if (
    !Array.isArray(body.messages) ||
    body.messages.length === 0 ||
    body.messages.length > 100
  ) {
    throw new InvalidRequestError(
      "Messages must contain between 1 and 100 entries.",
    );
  }

  const messages: ChatMessage[] = body.messages.map(
    (message: unknown): ChatMessage => {
      if (
        typeof message !== "object" ||
        message === null ||
        Array.isArray(message)
      ) {
        throw new InvalidRequestError("Invalid chat message.");
      }

      const item = message as Record<string, unknown>;

      if (
        typeof item.role !== "string" ||
        !VALID_ROLES.has(item.role as MessageRole) ||
        typeof item.content !== "string" ||
        item.content.length === 0 ||
        item.content.length > 100_000
      ) {
        throw new InvalidRequestError("Invalid chat message.");
      }

      return {
        role: item.role as MessageRole,
        content: item.content,
      };
    },
  );

  if (
    !Number.isSafeInteger(body.maxTokens) ||
    (body.maxTokens as number) < 1 ||
    (body.maxTokens as number) > 100_000
  ) {
    throw new InvalidRequestError(
      "maxTokens must be an integer between 1 and 100000.",
    );
  }

  if (
    body.temperature !== undefined &&
    (typeof body.temperature !== "number" ||
      !Number.isFinite(body.temperature) ||
      body.temperature < 0 ||
      body.temperature > 2)
  ) {
    throw new InvalidRequestError(
      "temperature must be a number between 0 and 2.",
    );
  }

  if (
    body.topP !== undefined &&
    (typeof body.topP !== "number" ||
      !Number.isFinite(body.topP) ||
      body.topP < 0 ||
      body.topP > 1)
  ) {
    throw new InvalidRequestError(
      "topP must be a number between 0 and 1.",
    );
  }

  return {
    model: body.model,
    messages,
    maxTokens: body.maxTokens as number,
    ...(body.temperature !== undefined
      ? { temperature: body.temperature as number }
      : {}),
    ...(body.topP !== undefined
      ? { topP: body.topP as number }
      : {}),
  };
}

function getIdempotencyKey(
  request: IncomingMessage,
): string | undefined {
  const header = request.headers["idempotency-key"];

  if (header === undefined) {
    return undefined;
  }

  if (Array.isArray(header)) {
    throw new InvalidRequestError(
      "Only one Idempotency-Key header is allowed.",
    );
  }

  if (
    !header.trim() ||
    header.length > 255 ||
    /[\r\n]/.test(header)
  ) {
    throw new InvalidRequestError(
      "Idempotency-Key must contain between 1 and 255 characters.",
    );
  }

  return header;
}

function calculateRequestHash(body: InvocationBody): string {
  // Explicit property order gives the validated payload a stable representation.
  const canonicalBody = {
    model: body.model,
    messages: body.messages.map((message) => ({
      role: message.role,
      content: message.content,
    })),
    maxTokens: body.maxTokens,
    ...(body.temperature !== undefined
      ? { temperature: body.temperature }
      : {}),
    ...(body.topP !== undefined
      ? { topP: body.topP }
      : {}),
  };

  return createHash("sha256")
    .update(JSON.stringify(canonicalBody))
    .digest("hex");
}

export function createGatewayServer(
  authConfig: JwtAuthConfig | null = null,
  dependencies: GatewayDependencies = {},
): Server {
  return createServer(async (request, response) => {
    let claimedRecord: ClaimedIdempotencyRecord | null = null;

    const method = request.method ?? "GET";
    const pathname = (request.url ?? "/").split("?")[0];

    if (pathname === "/health/live" || pathname === "/health/ready") {
      if (method !== "GET") {
        sendJson(
          response,
          405,
          { error: "method_not_allowed" },
          { Allow: "GET" },
        );
        return;
      }

      if (pathname === "/health/live") {
        sendJson(response, 200, {
          status: "alive",
          service: "llm-gateway",
        });
        return;
      }

      if (dependencies.pool) {
        try {
          await dependencies.pool.query("SELECT 1");
        } catch {
          sendJson(response, 503, {
            error: "database_unavailable",
            service: "llm-gateway",
          });
          return;
        }
      }

      sendJson(response, 200, {
        status: "ready",
        service: "llm-gateway",
      });
      return;
    }

    if (pathname !== "/v1/llm/invoke") {
      sendJson(response, 404, { error: "not_found" });
      return;
    }

    if (method !== "POST") {
      sendJson(
        response,
        405,
        { error: "method_not_allowed" },
        { Allow: "POST" },
      );
      return;
    }

    if (!authConfig) {
      sendJson(response, 503, {
        error: "authentication_not_configured",
      });
      return;
    }

    const authorization = request.headers.authorization;
    const match = authorization?.match(/^Bearer ([^\s]+)$/i);

    if (!match?.[1]) {
      sendJson(response, 401, { error: "unauthorized" });
      return;
    }

    try {
      const principal = await verifyAccessToken(match[1], authConfig);

      const invoker = dependencies.invoker;

      if (!invoker) {
        sendJson(response, 503, {
          error: "model_invocation_unavailable",
        });
        return;
      }

      const usageRepository = dependencies.usageRepository;

      if (!usageRepository) {
        sendJson(response, 503, {
          error: "usage_tracking_unavailable",
        });
        return;
      }

      const contentType = request.headers["content-type"];

      if (!contentType?.toLowerCase().startsWith("application/json")) {
        sendJson(response, 415, {
          error: "unsupported_media_type",
        });
        return;
      }

      const body = validateInvocationBody(
        await readJsonBody(request),
      );

      const idempotencyKey = getIdempotencyKey(request);

      if (idempotencyKey !== undefined) {
        const idempotencyRepository = dependencies.idempotencyRepository;

        if (!idempotencyRepository) {
          sendJson(response, 503, {
            error: "idempotency_storage_unavailable",
          });
          return;
        }

        const claim = await idempotencyRepository.claim(
          principal.tenantId,
          {
            key: idempotencyKey,
            requestHash: calculateRequestHash(body),
          },
        );

        if (claim.outcome === "conflict") {
          sendJson(response, 409, {
            error: "idempotency_key_reused",
            message: "This key was already used with a different request.",
          });
          return;
        }

        if (claim.outcome === "in_progress") {
          sendJson(
            response,
            409,
            { error: "request_in_progress" },
            { "Retry-After": "1" },
          );
          return;
        }

        if (claim.outcome === "uncertain") {
          sendJson(response, 409, {
            error: "request_outcome_uncertain",
            message:
              "The previous request may have reached the provider. Do not retry it with a new key automatically.",
          });
          return;
        }

        if (claim.outcome === "replay") {
          sendJson(
            response,
            claim.response.status,
            claim.response.body,
          );
          return;
        }

        claimedRecord = {
          tenantId: principal.tenantId,
          id: claim.id,
        };
      }

      const invocationRequest: ModelInvocationRequest = {
        requestId: claimedRecord?.id ?? randomUUID(),
        model: body.model,
        messages: body.messages,
        maxTokens: body.maxTokens,
        ...(body.temperature !== undefined
          ? { temperature: body.temperature }
          : {}),
        ...(body.topP !== undefined
          ? { topP: body.topP }
          : {}),
      };

      const result = await invoker.invoke(invocationRequest);

      const cost = calculateUsageCost({
        provider: result.provider,
        model: result.model,
        inputTokens: result.usage.inputTokens,
        outputTokens: result.usage.outputTokens,
      });

      try {
        await usageRepository.record(
          principal.tenantId,
          {
            requestId: result.requestId,
            provider: result.provider,
            model: result.model,
            operation: "chat.completion",
            inputTokens: result.usage.inputTokens,
            outputTokens: result.usage.outputTokens,
            inputCost: cost.inputCost,
            outputCost: cost.outputCost,
            currency: cost.currency,
            usageSource: result.usage.source,
            latencyMs: result.latencyMs,
          },
        );
      } catch {
        throw new UsageRecordingError();
      }

      const responseBody: Record<string, unknown> = {
        requestId: result.requestId,
        provider: result.provider,
        model: result.model,
        content: result.content,
        usage: result.usage,
        stopReason: result.stopReason,
        latencyMs: result.latencyMs,
      };

      // Store the exact successful response before returning it.
      if (claimedRecord && dependencies.idempotencyRepository) {
        await dependencies.idempotencyRepository.complete(
          claimedRecord.tenantId,
          claimedRecord.id,
          {
            status: 200,
            body: responseBody,
          },
        );

        claimedRecord = null;
      }

      sendJson(response, 200, responseBody);
    } catch (error) {
      // Never automatically repeat a provider call whose outcome is unknown.
      if (claimedRecord && dependencies.idempotencyRepository) {
        try {
          await dependencies.idempotencyRepository.markUncertain(
            claimedRecord.tenantId,
            claimedRecord.id,
          );
        } catch {
          // Preserve the original error. The record may remain processing
          // if PostgreSQL is unavailable.
        }

        claimedRecord = null;
      }

      if (error instanceof AuthenticationError) {
        sendJson(response, 401, { error: "unauthorized" });
        return;
      }

      if (error instanceof InvalidRequestError) {
        sendJson(response, 400, {
          error: "invalid_request",
          message: error.message,
        });
        return;
      }

      if (error instanceof UsageRecordingError) {
        sendJson(response, 503, {
          error: "usage_recording_failed",
        });
        return;
      }

      if (error instanceof ModelRouteNotFoundError) {
        sendJson(response, 400, {
          error: "model_not_available",
        });
        return;
      }

      sendJson(response, 502, {
        error: "provider_invocation_failed",
      });
    }
  });
}
