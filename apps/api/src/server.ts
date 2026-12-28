
import Fastify, {
  type FastifyError,
  type FastifyInstance,
  type FastifyReply,
  type FastifyRequest,
} from "fastify";

import {
  AuthenticationError,
  verifyAccessToken,
  type AuthenticatedPrincipal,
  type JwtAuthConfig,
} from "./auth/jwt.js";
import { createDatabasePool } from "./db/pool.js";
import { IdentityReviewRepository } from "./db/identity-review-repository.js";
import { identityReviewRoutes } from "./routes/identity-reviews.js";

export interface ServerDependencies {
  readonly jwtAuth: JwtAuthConfig;
  readonly pool: ReturnType<typeof createDatabasePool>;
}

declare module "fastify" {
  interface FastifyRequest {
    principal: AuthenticatedPrincipal | null;
  }
}

export function createApiServer(
  dependencies: ServerDependencies,
): FastifyInstance {
  const app = Fastify({
    logger: true,
    bodyLimit: 1_048_576,
  });

  app.decorateRequest("principal", null);

  app.setErrorHandler((error: FastifyError, request, reply) => {
    if (
      error.code === "23503" ||
      error.code === "23502" ||
      error.code === "23514" ||
      error.code === "22P02"
    ) {
      request.log.warn({ err: error }, "Database rejected request data");
      return reply.code(400).send({
        error: "Bad Request",
        message:
          "The request refers to missing data or data that is not valid.",
      });
    }

    if (error.code === "23505") {
      request.log.warn({ err: error }, "Request conflicted with existing data");
      return reply.code(409).send({
        error: "Conflict",
        message: "The request conflicts with existing data.",
      });
    }

    if (error.statusCode && error.statusCode >= 400 && error.statusCode < 500) {
      return reply.code(error.statusCode).send({ error: "Bad Request" });
    }

    request.log.error({ err: error }, "Unhandled request error");
    return reply.code(500).send({ error: "Internal Server Error" });
  });

  app.addHook(
    "onRequest",
    async (request: FastifyRequest, reply: FastifyReply) => {
      const path = request.url.split("?", 1)[0];

      if (path === "/health" || path === "/ready") {
        return;
      }

      const authorization = request.headers.authorization;

      if (!authorization?.startsWith("Bearer ")) {
        return reply.code(401).send({
          error: "Unauthorized",
          message: "Bearer token is required.",
        });
      }

      const token = authorization.slice(7).trim();

      try {
        request.principal = await verifyAccessToken(
          token,
          dependencies.jwtAuth,
        );
      } catch (error) {
        if (error instanceof AuthenticationError) {
          return reply.code(401).send({
            error: "Unauthorized",
            message: "Invalid authentication credentials.",
          });
        }

        request.log.error(error);

        return reply.code(500).send({
          error: "Internal Server Error",
        });
      }
    },
  );

  app.get("/health", async () => ({
    status: "ok",
    service: "customer-intelligence-api",
  }));

  app.get("/ready", async (_request, reply) => {
    try {
      await dependencies.pool.query("SELECT 1");

      return {
        status: "ready",
        database: "connected",
      };
    } catch (error) {
      app.log.error(error);

      return reply.code(503).send({
        status: "not_ready",
        database: "unavailable",
      });
    }
  });

  const reviewRepository = new IdentityReviewRepository(
    dependencies.pool,
  );

  void app.register(identityReviewRoutes, {
    repository: reviewRepository,
  });

  return app;
}
