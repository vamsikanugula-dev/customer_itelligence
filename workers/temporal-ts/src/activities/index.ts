import { workflowOutcomes } from "../metrics.js";

export async function recordWorkflowOutcome(
  outcome: "success" | "failure",
): Promise<void> {
  workflowOutcomes.labels({ outcome }).inc();

  console.log(`Workflow outcome recorded: ${outcome}`);
}
