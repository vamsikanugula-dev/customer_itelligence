
import { randomUUID } from "node:crypto";
import { Connection, Client } from "@temporalio/client";

async function main(): Promise<void> {
  const address = process.env.TEMPORAL_ADDRESS ?? "localhost:7233";
  const tenantId = process.env.TEST_TENANT_ID;
  const count = Number(process.env.BACKFILL_COUNT ?? "1000");
  const maxInFlight = Number(process.env.BACKFILL_CONCURRENCY ?? "10");

  if (!tenantId) {
    throw new Error("Set TEST_TENANT_ID.");
  }

  if (
    !Number.isInteger(count) ||
    count <= 0 ||
    !Number.isInteger(maxInFlight) ||
    maxInFlight <= 0
  ) {
    throw new Error("Count and concurrency must be positive integers.");
  }

  const connection = await Connection.connect({ address });

  try {
    const client = new Client({
      connection,
      namespace: "default",
    });

    let nextIndex = 0;
    let completed = 0;
    let failed = 0;

    console.log(`Backfill items: ${count}`);
    console.log(`Maximum in-flight workflows: ${maxInFlight}`);

    async function runOne(index: number): Promise<void> {
      const rawItemId = process.env.TEST_RAW_ITEM_ID;

      if (!rawItemId) {
        throw new Error("Set TEST_RAW_ITEM_ID.");
      }

      const workflowId = `backfill-${index + 1}-${randomUUID()}`;

      const handle = await client.workflow.start("processRawItem", {
        taskQueue: "ci-ts",
        workflowId,
        args: [rawItemId, tenantId],
      });

      await handle.result();
      completed++;

      if (completed % 50 === 0 || completed === count) {
        console.log(`Completed: ${completed}/${count}`);
      }
    }

    async function worker(): Promise<void> {
      while (true) {
        const index = nextIndex++;

        if (index >= count) {
          return;
        }

        try {
          await runOne(index);
        } catch (error) {
          failed++;
          console.error(`Backfill item ${index + 1} failed:`, error);
        }
      }
    }

    await Promise.all(
      Array.from({ length: Math.min(maxInFlight, count) }, () => worker()),
    );

    console.log("\nBackfill finished.");
    console.log(`Completed: ${completed}`);
    console.log(`Failed: ${failed}`);
    console.log(`Total: ${count}`);
  } finally {
    await connection.close();
  }
}

main().catch((error: unknown) => {
  console.error("Backfill failed:", error);
  process.exit(1);
});
