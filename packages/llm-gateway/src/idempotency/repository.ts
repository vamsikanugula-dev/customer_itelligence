
import type { Pool } from "pg";
import { withTenantTransaction } from "../db/pool.js";

export interface IdempotencyClaimInput {
  readonly key: string;
  readonly requestHash: string;
}

export interface StoredIdempotencyResponse {
  readonly status: number;
  readonly body: Record<string, unknown>;
}

export type IdempotencyClaimResult =
  | {
      readonly outcome: "claimed";
      readonly id: string;
    }
  | {
      readonly outcome: "replay";
      readonly id: string;
      readonly response: StoredIdempotencyResponse;
    }
  | {
      readonly outcome: "in_progress";
      readonly id: string;
    }
  | {
      readonly outcome: "conflict";
      readonly id: string;
    }
  | {
      readonly outcome: "uncertain";
      readonly id: string;
    };

interface ExistingIdempotencyRecord {
  readonly id: string;
  readonly request_hash: string;
  readonly status: "processing" | "completed" | "uncertain";
  readonly response_status: number | null;
  readonly response_body: Record<string, unknown> | null;
}

function validateClaimInput(input: IdempotencyClaimInput): void {
  if (
    !input.key.trim() ||
    input.key.length > 255
  ) {
    throw new Error(
      "Idempotency key must contain between 1 and 255 characters.",
    );
  }

  if (!/^[a-f0-9]{64}$/.test(input.requestHash)) {
    throw new Error("Request hash must be a SHA-256 hex digest.");
  }
}

export class IdempotencyRepository {
  constructor(private readonly pool: Pool) {}

  async claim(
    tenantId: string,
    input: IdempotencyClaimInput,
  ): Promise<IdempotencyClaimResult> {
    validateClaimInput(input);

    return withTenantTransaction(
      this.pool,
      tenantId,
      async (client) => {
        const inserted = await client.query<{ id: string }>(
          `
            INSERT INTO llm_idempotency_records (
              tenant_id,
              idempotency_key,
              request_hash,
              status
            )
            VALUES ($1, $2, $3, 'processing')
            ON CONFLICT (tenant_id, idempotency_key)
            DO NOTHING
            RETURNING id
          `,
          [tenantId, input.key, input.requestHash],
        );

        const created = inserted.rows[0];

        if (created) {
          return {
            outcome: "claimed",
            id: created.id,
          };
        }

        const existing = await client.query<ExistingIdempotencyRecord>(
          `
            SELECT
              id,
              request_hash,
              status,
              response_status,
              response_body
            FROM llm_idempotency_records
            WHERE tenant_id = $1
              AND idempotency_key = $2
            FOR UPDATE
          `,
          [tenantId, input.key],
        );

        const record = existing.rows[0];

        if (!record) {
          throw new Error(
            "Idempotency record disappeared during claim.",
          );
        }

        if (record.request_hash !== input.requestHash) {
          return {
            outcome: "conflict",
            id: record.id,
          };
        }

        if (record.status === "completed") {
          if (
            record.response_status === null ||
            record.response_body === null
          ) {
            throw new Error(
              "Completed idempotency record has no stored response.",
            );
          }

          return {
            outcome: "replay",
            id: record.id,
            response: {
              status: record.response_status,
              body: record.response_body,
            },
          };
        }

        if (record.status === "uncertain") {
          return {
            outcome: "uncertain",
            id: record.id,
          };
        }

        return {
          outcome: "in_progress",
          id: record.id,
        };
      },
    );
  }

  async complete(
    tenantId: string,
    id: string,
    response: StoredIdempotencyResponse,
  ): Promise<void> {
    if (
      !Number.isInteger(response.status) ||
      response.status < 200 ||
      response.status > 299
    ) {
      throw new Error(
        "Completed idempotency responses must have a successful HTTP status.",
      );
    }

    await withTenantTransaction(
      this.pool,
      tenantId,
      async (client) => {
        const result = await client.query<{ id: string }>(
          `
            UPDATE llm_idempotency_records
            SET
              status = 'completed',
              response_status = $3,
              response_body = $4::jsonb,
              completed_at = now(),
              updated_at = now()
            WHERE tenant_id = $1
              AND id = $2
              AND status = 'processing'
            RETURNING id
          `,
          [
            tenantId,
            id,
            response.status,
            JSON.stringify(response.body),
          ],
        );

        if (!result.rows[0]) {
          throw new Error(
            "Could not complete idempotency record.",
          );
        }
      },
    );
  }

  async markUncertain(
    tenantId: string,
    id: string,
  ): Promise<void> {
    await withTenantTransaction(
      this.pool,
      tenantId,
      async (client) => {
        const result = await client.query<{ id: string }>(
          `
            UPDATE llm_idempotency_records
            SET
              status = 'uncertain',
              updated_at = now()
            WHERE tenant_id = $1
              AND id = $2
              AND status = 'processing'
            RETURNING id
          `,
          [tenantId, id],
        );

        if (!result.rows[0]) {
          throw new Error(
            "Could not mark idempotency record uncertain.",
          );
        }
      },
    );
  }
}
