
import dotenv from "dotenv";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { loadConfig } from "./config.js";
import { createDatabasePool } from "./db/pool.js";
import { BedrockMantleProvider } from "./providers/bedrock-mantle.js";
import { ProviderRegistry } from "./providers/registry.js";
import { ModelRouter } from "./routing/router.js";
import { RoutedInvoker } from "./routing/invoker.js";
import { createGatewayServer } from "./server.js";
import { UsageRepository } from "./usage/repository.js";
import { IdempotencyRepository } from "./idempotency/repository.js";

// Load .env from the repository root, regardless of the current directory.
dotenv.config({
  path: resolve(dirname(fileURLToPath(import.meta.url)), "../../../.env"),
});

const config = loadConfig();
const pool = createDatabasePool();

// Register configured providers.
const registry = new ProviderRegistry();

if (config.mantle) {
  registry.register(new BedrockMantleProvider(config.mantle));
}

// Map public model aliases to actual provider model identifiers.
const router = new ModelRouter(
  registry,
  config.mantle
    ? {
        "glm-flash": {
          providerName: "bedrock-mantle",
          model: config.mantle.defaultModel,
        },
      }
    : {},
);

const invoker = new RoutedInvoker(router);
const usageRepository = new UsageRepository(pool);
const idempotencyRepository = new IdempotencyRepository(pool);

const server = createGatewayServer(config.jwtAuth, {
  pool,
  invoker,
  usageRepository,
  idempotencyRepository,
});

server.listen(config.port, config.host, () => {
  console.log(`LLM Gateway listening on http://${config.host}:${config.port}`);
  console.log(`Environment: ${config.environment}`);

  console.log(
    `JWT authentication: ${config.jwtAuth ? "configured" : "not configured"}`,
  );

  console.log(
    `Bedrock Mantle: ${config.mantle ? "configured" : "not configured"}`,
  );

  console.log(`Available models: ${router.listModels().join(", ") || "none"}`);
  console.log("PostgreSQL connection pool: configured");
  console.log("Request idempotency: configured");
});

let shuttingDown = false;

function shutdown(signal: string): void {
  if (shuttingDown) return;
  shuttingDown = true;

  console.log(`Received ${signal}. Shutting down gateway.`);

  server.close(async (error) => {
    if (error) {
      console.error("Gateway shutdown failed:", error);
      process.exitCode = 1;
    }

    try {
      await pool.end();
      console.log("PostgreSQL connection pool closed.");
    } catch (poolError) {
      console.error("PostgreSQL pool shutdown failed:", poolError);
      process.exitCode = 1;
    }

    if (!error && process.exitCode !== 1) {
      console.log("Gateway stopped.");
    }
  });
}

process.once("SIGINT", () => shutdown("SIGINT"));
process.once("SIGTERM", () => shutdown("SIGTERM"));
