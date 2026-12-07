import { loadConfig } from "./config.js";
import { createDatabasePool } from "./db/pool.js";
import { createGatewayServer } from "./server.js";

const config = loadConfig();
const pool = createDatabasePool();

const server = createGatewayServer(config.jwtAuth, { pool });

server.listen(config.port, config.host, () => {
  console.log(`LLM Gateway listening on http://${config.host}:${config.port}`);
  console.log(`Environment: ${config.environment}`);
  console.log(
    `JWT authentication: ${config.jwtAuth ? "configured" : "not configured"}`,
  );
  console.log("PostgreSQL connection pool: configured");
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
