
import dotenv from "dotenv";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import type { JwtAuthConfig } from "./auth/jwt.js";

// Load .env from the repository root.
dotenv.config({
  path: resolve(dirname(fileURLToPath(import.meta.url)), "../../../.env"),
});

export interface ApiConfig {
  readonly host: string;
  readonly port: number;
  readonly jwtAuth: JwtAuthConfig;
}

function requiredEnv(name: string): string {
  const value = process.env[name]?.trim();

  if (!value) {
    throw new Error(`${name} is required.`);
  }

  return value;
}

function parsePort(value: string | undefined, fallback: number): number {
  if (!value?.trim()) {
    return fallback;
  }

  const port = Number(value);

  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error("API_PORT must be a valid TCP port.");
  }

  return port;
}

export function loadConfig(): ApiConfig {
  return Object.freeze({
    host: process.env.API_HOST?.trim() || "127.0.0.1",
    port: parsePort(process.env.API_PORT, 4020),
    jwtAuth: Object.freeze({
      secret: requiredEnv("GATEWAY_JWT_SECRET"),
      issuer: process.env.GATEWAY_JWT_ISSUER?.trim() || "customer-intelligence",
      audience: "customer-intelligence-api",
    }),
  });
}
