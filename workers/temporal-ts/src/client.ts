import { randomUUID } from "node:crypto";
import { Connection, Client } from "@temporalio/client";

async function main(): Promise<void> {
  const address = process.env.TEMPORAL_ADDRESS ?? "localhost:7233";
  const rawItemId = process.env.TEST_RAW_ITEM_ID;
  const tenantId = process.env.TEST_TENANT_ID;

  if (!rawItemId || !tenantId) {
    throw new Error(
      "Set TEST_RAW_ITEM_ID and TEST_TENANT_ID environment variables."
    );
  }

  const connection = await Connection.connect({ address });

  try {
    const client = new Client({
      connection,
      namespace: "default",
    });

    const workflowId = `process-raw-item-${rawItemId}-${randomUUID()}`;

    console.log(`Starting workflow: ${workflowId}`);
    console.log(`Raw item: ${rawItemId}`);
    console.log(`Tenant: ${tenantId}`);

    const handle = await client.workflow.start("processRawItem", {
      taskQueue: "ci-ts",
      workflowId,
      args: [rawItemId, tenantId],
    });

    console.log("Workflow started. Waiting for result...");

    const result = await handle.result();

    console.log("Workflow completed:");
    console.log(result);
  } finally {
    await connection.close();
  }
}

main().catch((error: unknown) => {
  console.error("Workflow client failed:", error);
  process.exit(1);
});
