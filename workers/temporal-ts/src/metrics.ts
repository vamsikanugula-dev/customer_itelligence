import {
  Registry,
  Counter,
  Histogram,
} from "@prometheus-io/client";

export const registry = new Registry();

export const activityQueueLatency = new Histogram({
  name: "ci_activity_schedule_to_start_seconds",
  help: "Time an activity attempt waits in the Temporal task queue before starting",
  labelNames: ["activity_type"] as const,
  buckets: [0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60],
  registers: [registry],
});

export const workflowOutcomes = new Counter({
  name: "ci_workflow_terminal_total",
  help: "Number of terminal workflow outcomes reported",
  labelNames: ["outcome"] as const,
  registers: [registry],
});

export const processedItems = new Counter({
  name: "ci_items_processed_total",
  help: "Number of items successfully processed",
  registers: [registry],
});
