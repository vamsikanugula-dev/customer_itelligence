import type { FastifyInstance } from "fastify";
import { z } from "zod";

import { IdentityReviewRepository } from "../db/identity-review-repository.js";

const reviewParamsSchema = z.object({
  id: z.string().uuid(),
});

const listQuerySchema = z.object({
  limit: z.coerce.number().int().min(1).max(500).default(100),
});

const updateReviewSchema = z.object({
  status: z.enum(["pending", "in_review", "resolved", "dismissed"]),
  resolution: z.record(z.string(), z.unknown()).nullable().optional(),
  assignedTo: z.string().uuid().nullable().optional(),
});

interface IdentityReviewRouteOptions {
  readonly repository: IdentityReviewRepository;
}

export async function identityReviewRoutes(
  app: FastifyInstance,
  options: IdentityReviewRouteOptions,
): Promise<void> {
  app.get("/api/identity/reviews", async (request, reply) => {
    const parsed = listQuerySchema.safeParse(request.query);

    if (!parsed.success) {
      return reply.code(400).send({
        error: "Validation Error",
        details: parsed.error.flatten(),
      });
    }

    const principal = request.principal;

    if (!principal) {
      return reply.code(401).send({ error: "Unauthorized" });
    }

    const reviews = await options.repository.getPending(
      principal.tenantId,
      parsed.data.limit,
    );

    return { reviews };
  });

  app.patch("/api/identity/reviews/:id", async (request, reply) => {
    const params = reviewParamsSchema.safeParse(request.params);
    const body = updateReviewSchema.safeParse(request.body);

    if (!params.success || !body.success) {
      return reply.code(400).send({
        error: "Validation Error",
        details: {
          params: params.success ? undefined : params.error.flatten(),
          body: body.success ? undefined : body.error.flatten(),
        },
      });
    }

    const principal = request.principal;

    if (!principal) {
      return reply.code(401).send({ error: "Unauthorized" });
    }

    const review = await options.repository.updateStatus(
      principal.tenantId,
      params.data.id,
      body.data.status,
      body.data.resolution,
      body.data.assignedTo,
    );

    if (!review) {
      return reply.code(404).send({
        error: "Review not found",
      });
    }

    return { review };
  });
}
