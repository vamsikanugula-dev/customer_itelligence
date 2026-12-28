
import { createDatabasePool } from "./db/pool.js";
import { loadConfig } from "./config.js";
import { createApiServer } from "./server.js";

async function main(): Promise<void> {
  const config = loadConfig();
  const pool = createDatabasePool();

  const app = createApiServer({
    jwtAuth: config.jwtAuth,
    pool,
  });

  try {
    await app.listen({
      host: config.host,
      port: config.port,
    });
  } catch (error) {
    app.log.error(error);
    await pool.end();
    process.exit(1);
  }

  const shutdown = async (): Promise<void> => {
    await app.close();
    await pool.end();
  };

  process.on("SIGINT", () => {
    void shutdown();
  });

  process.on("SIGTERM", () => {
    void shutdown();
  });
}

main().catch((error: unknown) => {
  console.error("Failed to start Customer Intelligence API:", error);
  process.exit(1);
});
