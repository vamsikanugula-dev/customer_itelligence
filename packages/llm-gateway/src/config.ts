import type { JwtAuthConfig } from "./auth/jwt.js";

export interface GatewayConfig {
  readonly host: string;
  readonly port: number;
  readonly environment: string;
  readonly jwtAuth: JwtAuthConfig | null;
}

function parsePort(value: string | undefined): number {
  if (value === undefined || value.trim() === "") return 4010;
  const port = Number(value);

  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error("GATEWAY_PORT must be an integer between 1 and 65535.");
  }

  return port;
}

function loadJwtAuth(env: NodeJS.ProcessEnv): JwtAuthConfig | null {
  const secret = env.GATEWAY_JWT_SECRET?.trim();

  if (!secret) return null;

  if (new TextEncoder().encode(secret).length < 32) {
    throw new Error("GATEWAY_JWT_SECRET must contain at least 32 bytes.");
  }

  return Object.freeze({
    secret,
    issuer: env.GATEWAY_JWT_ISSUER?.trim() || "customer-intelligence",
    audience: env.GATEWAY_JWT_AUDIENCE?.trim() || "llm-gateway",
  });
}

export function loadConfig(
  env: NodeJS.ProcessEnv = process.env,
): GatewayConfig {
  const host = env.GATEWAY_HOST?.trim() || "127.0.0.1";
  const environment = env.NODE_ENV?.trim() || "development";

  return Object.freeze({
    host,
    port: parsePort(env.GATEWAY_PORT),
    environment,
    jwtAuth: loadJwtAuth(env),
  });
}
