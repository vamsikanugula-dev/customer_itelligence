
import path from "node:path";
import { createServer } from "node:http";
import { NativeConnection, Runtime, Worker } from "@temporalio/worker";

import {
  recordWorkflowOutcome,
} from "./activities/index.js";

import { registry } from "./metrics.js";

async function run(): Promise<void> {
  const address = process.env.TEMPORAL_ADDRESS ?? "localhost:7233";

  const temporalMetricsAddress =
    process.env.TEMPORAL_WORKER_METRICS_ADDRESS ?? "0.0.0.0:9464";

  const appMetricsPort = Number(
    process.env.APP_METRICS_PORT ?? "9465"
  );

  Runtime.install({
    telemetryOptions: {
      metrics: {
        prometheus: {
          bindAddress: temporalMetricsAddress,
        },
        globalTags: {
          worker: "ci-ts",
          task_queue: "ci-ts",
        },
      },
    },
  });

  const metricsServer = createServer(async (_req, res) => {
    try {
      const metrics = await registry.metrics();

      res.writeHead(200, {
        "Content-Type": registry.contentType,
      });

      res.end(metrics);
    } catch (error) {
      console.error("Metrics endpoint error:", error);
      res.writeHead(500);
      res.end("Unable to collect metrics");
    }
  });

  await new Promise<void>((resolve, reject) => {
    metricsServer.once("error", reject);
    metricsServer.listen(appMetricsPort, "0.0.0.0", () => {
      metricsServer.removeListener("error", reject);
      resolve();
    });
  });

  const connection = await NativeConnection.connect({ address });

  try {
    const worker = await Worker.create({
      connection,
      namespace: "default",
      taskQueue: "ci-ts",
      workflowsPath: path.resolve("dist/workflows/index.js"),
      activities: {
        recordWorkflowOutcome,
      },
    });

    console.log(`TypeScript worker listening on ${address}`);
    console.log("Task queue: ci-ts");
    console.log(`Temporal SDK metrics: http://${temporalMetricsAddress}/metrics`);
    console.log(`Application metrics: http://localhost:${appMetricsPort}/metrics`);

    await worker.run();
  } finally {
    await connection.close();

    await new Promise<void>((resolve, reject) => {
      metricsServer.close((error) => {
        if (error) reject(error);
        else resolve();
      });
    });
  }
}

run().catch((error: unknown) => {
  console.error("TypeScript worker failed:", error);
  process.exit(1);
});
