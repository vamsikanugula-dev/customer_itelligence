
import type { JwtAuthConfig } from "./auth/jwt.js";

export interface BedrockMantleConfig {
  readonly apiKey: string;
  readonly baseURL: string;
  readonly defaultModel: string;
}

export interface GatewayConfig {
  readonly host: string;
  readonly port: number;
  readonly environment: string;
  readonly jwtAuth: JwtAuthConfig | null;
  readonly mantle: BedrockMantleConfig | null;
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

function loadMantle(
  env: NodeJS.ProcessEnv,
): BedrockMantleConfig | null {
  const apiKey = env.BEDROCK_MANTLE_API_KEY?.trim();

  if (!apiKey) {
    if (
      env.BEDROCK_MANTLE_BASE_URL?.trim() ||
      env.BEDROCK_MANTLE_MODEL?.trim()
    ) {
      throw new Error(
        "BEDROCK_MANTLE_API_KEY is required when other Mantle settings are configured.",
      );
    }

    return null;
  }

  const baseURL =
    env.BEDROCK_MANTLE_BASE_URL?.trim() ||
    "https://bedrock-mantle.us-east-1.api.aws/v1";

  const parsedURL = new URL(baseURL);

  if (parsedURL.protocol !== "https:") {
    throw new Error("BEDROCK_MANTLE_BASE_URL must use HTTPS.");
  }

  const defaultModel =
    env.BEDROCK_MANTLE_MODEL?.trim() || "zai.glm-4.7-flash";

  if (!defaultModel) {
    throw new Error("BEDROCK_MANTLE_MODEL cannot be empty.");
  }

  return Object.freeze({
    apiKey,
    baseURL,
    defaultModel,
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
    mantle: loadMantle(env),
  });
}
