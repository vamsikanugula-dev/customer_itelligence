import { createServer, type Server } from "node:http";
import type { Pool } from "pg";
import {
  AuthenticationError,
  verifyAccessToken,
  type JwtAuthConfig,
} from "./auth/jwt.js";

interface GatewayDependencies {
  readonly pool?: Pick<Pool, "query">;
}

function sendJson(
  response: import("node:http").ServerResponse,
  status: number,
  body: Record<string, string>,
  headers: Record<string, string> = {},
): void {
  response.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "X-Content-Type-Options": "nosniff",
    ...headers,
  });
  response.end(JSON.stringify(body));
}

export function createGatewayServer(
  authConfig: JwtAuthConfig | null = null,
  dependencies: GatewayDependencies = {},
): Server {
  return createServer(async (request, response) => {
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

      // The verified tenant identity comes exclusively from this principal.
      // Model invocation and usage recording are added in later stages.
      void principal;

      sendJson(response, 501, {
        error: "model_invocation_not_implemented",
      });
    } catch (error) {
      if (error instanceof AuthenticationError) {
        sendJson(response, 401, { error: "unauthorized" });
        return;
      }

      sendJson(response, 500, {
        error: "internal_server_error",
      });
    }
  });
}
