
import type { Pool } from "pg";

import { withTenantTransaction } from "./pool.js";

export type ReviewStatus =
  | "pending"
  | "in_review"
  | "resolved"
  | "dismissed";

export interface IdentityReview {
  readonly id: string;
  readonly tenant_id: string;
  readonly evidence_id: string;
  readonly decision_id: string | null;
  readonly status: ReviewStatus;
  readonly reason: string;
  readonly candidate_entities: unknown[];
  readonly resolution: Record<string, unknown> | null;
  readonly assigned_to: string | null;
  readonly created_at: Date;
  readonly updated_at: Date;
  readonly resolved_at: Date | null;
}

const VALID_STATUSES: readonly ReviewStatus[] = [
  "pending",
  "in_review",
  "resolved",
  "dismissed",
];

export class IdentityReviewRepository {
  constructor(private readonly pool: Pool) {}

  async getPending(
    tenantId: string,
    limit = 100,
  ): Promise<IdentityReview[]> {
    if (!Number.isInteger(limit) || limit <= 0 || limit > 500) {
      throw new Error("limit must be between 1 and 500.");
    }

    return withTenantTransaction(
      this.pool,
      tenantId,
      async (client) => {
        const result = await client.query<IdentityReview>(
          `
          SELECT *
          FROM identity_review_queue
          WHERE tenant_id = $1
            AND status IN ('pending', 'in_review')
          ORDER BY created_at ASC
          LIMIT $2
          `,
          [tenantId, limit],
        );

        return result.rows;
      },
    );
  }

  async updateStatus(
    tenantId: string,
    reviewId: string,
    status: ReviewStatus,
    resolution?: Record<string, unknown> | null,
    assignedTo?: string | null,
  ): Promise<IdentityReview | null> {
    if (!VALID_STATUSES.includes(status)) {
      throw new Error("Invalid review status.");
    }

    return withTenantTransaction(
      this.pool,
      tenantId,
      async (client) => {
        const assignments: string[] = [
          "status = $1",
          "updated_at = now()",
          "resolved_at = CASE WHEN $1 IN ('resolved', 'dismissed') THEN now() ELSE NULL END",
        ];
        const values: Array<string | null> = [status];

        if (resolution !== undefined) {
          values.push(
            resolution === null ? null : JSON.stringify(resolution),
          );
          assignments.push(`resolution = $${values.length}`);
        }

        if (assignedTo !== undefined) {
          values.push(assignedTo);
          assignments.push(`assigned_to = $${values.length}`);
        }

        values.push(tenantId);
        const tenantParam = values.length;
        values.push(reviewId);
        const reviewParam = values.length;

        const result = await client.query<IdentityReview>(
          `
          UPDATE identity_review_queue
          SET ${assignments.join(", ")}
          WHERE tenant_id = $${tenantParam}
            AND id = $${reviewParam}
          RETURNING *
          `,
          values,
        );

        return result.rows[0] ?? null;
      },
    );
  }
}
