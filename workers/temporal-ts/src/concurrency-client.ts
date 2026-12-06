
import { randomUUID } from "node:crypto";
import { Connection, Client } from "@temporalio/client";

async function main(): Promise<void> {
  const address = process.env.TEMPORAL_ADDRESS ?? "localhost:7233";
  const tenantId = process.env.TEST_TENANT_ID;

  if (!tenantId) {
    throw new Error("Set TEST_TENANT_ID.");
  }

  const connection = await Connection.connect({ address });

  try {
    const client = new Client({
      connection,
      namespace: "default",
    });

    const count = 7;

    console.log(`Starting ${count} workflows for tenant ${tenantId}`);

    const handles = await Promise.all(
      Array.from({ length: count }, async (_, index) => {
        const rawItemId = "6e775d78-1148-447f-a69b-c0e4f31413d3";
        const workflowId = `concurrency-test-${index + 1}-${randomUUID()}`;

        const handle = await client.workflow.start("processRawItem", {
          taskQueue: "ci-ts",
          workflowId,
          args: [rawItemId, tenantId],
        });

        console.log(`Started workflow ${index + 1}: ${workflowId}`);
        return handle;
      }),
    );

    console.log("All 7 workflows started. Waiting for completion...");

    const results = await Promise.all(
      handles.map((handle) => handle.result()),
    );

    console.log("All workflows completed:");
    console.log(results);
  } finally {
    await connection.close();
  }
}

main().catch((error: unknown) => {
  console.error("Concurrency test failed:", error);
  process.exit(1);
});
