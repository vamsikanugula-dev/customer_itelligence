
export interface LoadedRawItem {
  rawItemId: string;
  tenantId: string;
  sourceType: string;
  contentHash: string;
  payloadRef: string;
  subjectKeyId?: string | null;
}

export interface UnderstoodRawItem extends LoadedRawItem {
  understanding: {
    summary: string;
  };
}

export interface ResolvedRawItem extends UnderstoodRawItem {
  resolvedEntities: string[];
}

export interface PersistedRawItem {
  rawItemId: string;
  status: "processed";
}

export type FailureStage =
  | "loadRawItem"
  | "understandRawItem"
  | "resolveEntities"
  | "persistResult";

export interface DeadLetterInput {
  tenantId: string;
  rawItemId: string;
  workflowId: string;
  workflowRunId: string;
  failureStage: FailureStage;
  failureType: string;
  failureMessage: string;
}

export interface DeadLetterResult {
  deadLetterId: string;
  created: boolean;
}

export interface TenantSlotInput {
  tenantId: string;
  workflowId: string;
  workflowRunId: string;
  maxConcurrency: number;
  leaseSeconds: number;
}

export interface TenantSlotResult {
  acquired?: boolean;
  renewed?: boolean;
  released?: boolean;
}

export interface TypeScriptActivities {
  recordWorkflowOutcome(
    outcome: "success" | "failure",
  ): Promise<void>;
}

export interface PythonActivities {
  loadRawItem(
    rawItemId: string,
    tenantId: string,
  ): Promise<LoadedRawItem>;

  understandRawItem(item: LoadedRawItem): Promise<UnderstoodRawItem>;

  resolveEntities(item: UnderstoodRawItem): Promise<ResolvedRawItem>;

  persistResult(item: ResolvedRawItem): Promise<PersistedRawItem>;

  recordDeadLetter(payload: DeadLetterInput): Promise<DeadLetterResult>;

  acquireTenantSlot(
    payload: TenantSlotInput,
  ): Promise<TenantSlotResult>;

  renewTenantSlot(
    payload: TenantSlotInput,
  ): Promise<TenantSlotResult>;

  releaseTenantSlot(
    payload: TenantSlotInput,
  ): Promise<TenantSlotResult>;
}
