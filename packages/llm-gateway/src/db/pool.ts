import { Pool, type PoolClient } from "pg";

export function createDatabasePool(
  connectionString: string | undefined = process.env.DATABASE_URL,
): Pool {
  if (!connectionString?.trim()) {
    throw new Error("DATABASE_URL is required for database access.");
  }

  return new Pool({
    connectionString,
    max: 10,
    idleTimeoutMillis: 30_000,
    connectionTimeoutMillis: 5_000,
    application_name: "customer-intelligence-llm-gateway",
  });
}

export async function withTenantTransaction<T>(
  pool: Pool,
  tenantId: string,
  operation: (client: PoolClient) => Promise<T>,
): Promise<T> {
  const client = await pool.connect();

  try {
    await client.query("BEGIN");

    await client.query(
      "SELECT set_config('app.tenant_id', $1, true)",
      [tenantId],
    );

    const result = await operation(client);

    await client.query("COMMIT");

    return result;
  } catch (error) {
    try {
      await client.query("ROLLBACK");
    } catch {
      // Preserve the original transaction error.
    }

    throw error;
  } finally {
    client.release();
  }
}
