import type { Pool } from "pg";
import { withTenantTransaction } from "../db/pool.js";

export type UsageSource = "actual" | "estimated" | "not_applicable";

export interface UsageEventInput {
  readonly requestId: string;
  readonly provider: string;
  readonly model: string;
  readonly operation: string;
  readonly inputTokens: number;
  readonly outputTokens: number;
  readonly inputCost: string;
  readonly outputCost: string;
  readonly currency?: string;
  readonly usageSource: UsageSource;
  readonly cacheHit?: boolean;
  readonly latencyMs?: number | null;
  readonly traceId?: string | null;
  readonly workflowId?: string | null;
  readonly workflowRunId?: string | null;
}

export interface UsageEventResult {
  readonly id: string;
  readonly duplicate: boolean;
}

export class IdempotencyConflictError extends Error {
  constructor() {
    super("The request ID already exists with different usage data.");
    this.name = "IdempotencyConflictError";
  }
}

function validateInput(input: UsageEventInput): void {
  if (
    !input.requestId.trim() ||
    input.requestId.length > 200 ||
    !input.provider.trim() ||
    input.provider.length > 100 ||
    !input.model.trim() ||
    input.model.length > 200 ||
    !input.operation.trim() ||
    input.operation.length > 100
  ) {
    throw new Error("Invalid usage event identifiers.");
  }

  if (
    !Number.isSafeInteger(input.inputTokens) ||
    input.inputTokens < 0 ||
    !Number.isSafeInteger(input.outputTokens) ||
    input.outputTokens < 0
  ) {
    throw new Error("Token counts must be non-negative safe integers.");
  }

  const decimalPattern = /^\d+(\.\d{1,12})?$/;

  if (
    !decimalPattern.test(input.inputCost) ||
    !decimalPattern.test(input.outputCost)
  ) {
    throw new Error("Costs must be non-negative decimal strings.");
  }

  const currency = input.currency ?? "USD";

  if (!/^[A-Z]{3}$/.test(currency)) {
    throw new Error("Currency must be a three-letter uppercase code.");
  }

  if (
    input.latencyMs !== undefined &&
    input.latencyMs !== null &&
    (!Number.isSafeInteger(input.latencyMs) || input.latencyMs < 0)
  ) {
    throw new Error("Latency must be a non-negative safe integer.");
  }

  if (input.cacheHit && (input.inputCost !== "0" || input.outputCost !== "0")) {
    throw new Error("Cached requests must have zero provider cost.");
  }
}

export class UsageRepository {
  constructor(private readonly pool: Pool) {}

  async record(
    tenantId: string,
    input: UsageEventInput,
  ): Promise<UsageEventResult> {
    validateInput(input);

    const currency = input.currency ?? "USD";
    const cacheHit = input.cacheHit ?? false;

    return withTenantTransaction(this.pool, tenantId, async (client) => {
      const inserted = await client.query<{ id: string }>(
        `
          INSERT INTO llm_usage_events (
            tenant_id,
            request_id,
            provider,
            model,
            operation,
            input_tokens,
            output_tokens,
            input_cost,
            output_cost,
            currency,
            usage_source,
            cache_hit,
            latency_ms,
            trace_id,
            workflow_id,
            workflow_run_id
          )
          VALUES (
            $1, $2, $3, $4, $5, $6, $7, $8,
            $9, $10, $11, $12, $13, $14, $15, $16
          )
          ON CONFLICT (tenant_id, request_id) DO NOTHING
          RETURNING id
        `,
        [
          tenantId,
          input.requestId,
          input.provider,
          input.model,
          input.operation,
          input.inputTokens,
          input.outputTokens,
          input.inputCost,
          input.outputCost,
          currency,
          input.usageSource,
          cacheHit,
          input.latencyMs ?? null,
          input.traceId ?? null,
          input.workflowId ?? null,
          input.workflowRunId ?? null,
        ],
      );

      const created = inserted.rows[0];

      if (created) {
        return { id: created.id, duplicate: false };
      }

      // A duplicate is valid only if every accounting field matches.
      const existing = await client.query<{ id: string }>(
        `
          SELECT id
          FROM llm_usage_events
          WHERE tenant_id = $1
            AND request_id = $2
            AND provider = $3
            AND model = $4
            AND operation = $5
            AND input_tokens = $6
            AND output_tokens = $7
            AND input_cost = $8
            AND output_cost = $9
            AND currency = $10
            AND usage_source = $11
            AND cache_hit = $12
            AND latency_ms IS NOT DISTINCT FROM $13
            AND trace_id IS NOT DISTINCT FROM $14
            AND workflow_id IS NOT DISTINCT FROM $15
            AND workflow_run_id IS NOT DISTINCT FROM $16
        `,
        [
          tenantId,
          input.requestId,
          input.provider,
          input.model,
          input.operation,
          input.inputTokens,
          input.outputTokens,
          input.inputCost,
          input.outputCost,
          currency,
          input.usageSource,
          cacheHit,
          input.latencyMs ?? null,
          input.traceId ?? null,
          input.workflowId ?? null,
          input.workflowRunId ?? null,
        ],
      );

      const previous = existing.rows[0];

      if (!previous) {
        throw new IdempotencyConflictError();
      }

      return { id: previous.id, duplicate: true };
    });
  }
}
