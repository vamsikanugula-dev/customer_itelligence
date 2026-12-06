
import {
  proxyActivities,
  workflowInfo,
  sleep,
  CancellationScope,
} from "@temporalio/workflow";

import type {
  LoadedRawItem,
  UnderstoodRawItem,
  ResolvedRawItem,
  PersistedRawItem,
  TypeScriptActivities,
  PythonActivities,
  DeadLetterInput,
  FailureStage,
  TenantSlotInput,
} from "../contracts.js";


const outcomeActivities = proxyActivities<
  Pick<TypeScriptActivities, "recordWorkflowOutcome">
>({
  startToCloseTimeout: "30 seconds",
  scheduleToCloseTimeout: "2 minutes",
  retry: {
    initialInterval: "1 second",
    backoffCoefficient: 2,
    maximumInterval: "10 seconds",
    maximumAttempts: 5,
  },
});

const pythonActivities = proxyActivities<
  Pick<
    PythonActivities,
    | "loadRawItem"
    | "understandRawItem"
    | "resolveEntities"
    | "persistResult"
  >
>({
  taskQueue: "ci-python-activities",
  startToCloseTimeout: "2 minutes",
  scheduleToCloseTimeout: "12 minutes",
  retry: {
    initialInterval: "2 seconds",
    backoffCoefficient: 2,
    maximumInterval: "30 seconds",
    maximumAttempts: 5,
  },
});

const dlqActivities = proxyActivities<
  Pick<PythonActivities, "recordDeadLetter">
>({
  taskQueue: "ci-python-activities",
  startToCloseTimeout: "30 seconds",
  scheduleToCloseTimeout: "5 minutes",
  retry: {
    initialInterval: "2 seconds",
    backoffCoefficient: 2,
    maximumInterval: "20 seconds",
    maximumAttempts: 5,
  },
});

const concurrencyActivities = proxyActivities<
  Pick<
    PythonActivities,
    "acquireTenantSlot" | "renewTenantSlot" | "releaseTenantSlot"
  >
>({
  taskQueue: "ci-python-activities",
  startToCloseTimeout: "30 seconds",
  scheduleToCloseTimeout: "2 minutes",
  retry: {
    initialInterval: "1 second",
    backoffCoefficient: 2,
    maximumInterval: "10 seconds",
    maximumAttempts: 5,
  },
});

export async function processRawItem(
  rawItemId: string,
  tenantId: string,
): Promise<PersistedRawItem> {
  const info = workflowInfo();

  const slot: TenantSlotInput = {
    tenantId,
    workflowId: info.workflowId,
    workflowRunId: info.runId,
    maxConcurrency: 5,
    leaseSeconds: 90,
  };

  let acquired = false;

  try {
    // Wait until this tenant has an available slot.
    while (!acquired) {
      const result =
        await concurrencyActivities.acquireTenantSlot(slot);

      acquired = result.acquired === true;

      if (!acquired) {
        await sleep("5 seconds");
      }
    }

    let failureStage: FailureStage = "loadRawItem";

    const processingScope = new CancellationScope();
    const renewalScope = new CancellationScope();

    const processingPromise = processingScope.run(
      async (): Promise<PersistedRawItem> => {
        const loaded: LoadedRawItem =
          await pythonActivities.loadRawItem(rawItemId, tenantId);

        failureStage = "understandRawItem";

        const understood: UnderstoodRawItem =
          await pythonActivities.understandRawItem(loaded);

        failureStage = "resolveEntities";

        const resolved: ResolvedRawItem =
          await pythonActivities.resolveEntities(understood);

        failureStage = "persistResult";

        return await pythonActivities.persistResult(resolved);
      },
    );

    const renewalPromise = renewalScope.run(
      async (): Promise<void> => {
        while (true) {
          await sleep("30 seconds");

          const result =
            await concurrencyActivities.renewTenantSlot(slot);

          if (result.renewed !== true) {
            throw new Error("Tenant concurrency lease lost");
          }
        }
      },
    );

    try {
      const result = await Promise.race([
        processingPromise,
        renewalPromise.then(() => {
          throw new Error("Tenant lease renewal stopped unexpectedly");
        }),
      ]);

      // Telemetry is best-effort; it must not change business success.
      try {
        await outcomeActivities.recordWorkflowOutcome("success");
      } catch {
        // Ignore telemetry failure.
      }

      return result;
    } catch (error: unknown) {
      // Stop processing before allowing the slot to be released.
      processingScope.cancel();
      await processingPromise.catch(() => undefined);

      const failureType =
        error instanceof Error ? error.name : "UnknownError";

      const failureMessage = (
        error instanceof Error ? error.message : String(error)
      ).slice(0, 4000);

      const payload: DeadLetterInput = {
        tenantId,
        rawItemId,
        workflowId: info.workflowId,
        workflowRunId: info.runId,
        failureStage,
        failureType: failureType.slice(0, 255),
        failureMessage: failureMessage || "Unknown workflow failure",
      };

      await dlqActivities.recordDeadLetter(payload);

      // Telemetry must not hide the original workflow failure.
      try {
        await outcomeActivities.recordWorkflowOutcome("failure");
      } catch {
        // Ignore telemetry failure.
      }

      throw error;
    } finally {
      // Stop the renewal timer and wait for it to settle.
      renewalScope.cancel();
      await renewalPromise.catch(() => undefined);
    }
  } finally {
    // Release the lease even if the workflow is cancelled.
    if (acquired) {
      await CancellationScope.nonCancellable(async () => {
        await concurrencyActivities.releaseTenantSlot(slot);
      });
    }
  }
}
