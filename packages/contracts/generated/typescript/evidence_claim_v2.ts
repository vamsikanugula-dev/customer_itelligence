// AUTO-GENERATED from packages/contracts/schemas/evidence.claim.v2.json. Do not edit by hand.
import { z } from "zod";

export interface EvidenceClaimV2 {
  readonly claim_type: "goal" | "pain" | "workaround" | "impact" | "frequency" | "requested_solution" | "praise" | "churn_intent" | "competitor";
  readonly statement: string;
  readonly asserted_by: "customer" | "prospect" | "our_staff_about_customer" | "unknown";
  readonly polarity: "affirmed" | "negated";
  readonly modality: "happened" | "happens_repeatedly" | "hypothetical" | "reported_second_hand";
  readonly spans: readonly Record<string, unknown>[];
  readonly abstained: boolean;
  readonly impact_value?: number | null;
  readonly impact_unit?: string | null;
  readonly need_ref?: string | null;
}

export const EvidenceClaimV2Schema = z.object({
  claim_type: z.enum(["goal", "pain", "workaround", "impact", "frequency", "requested_solution", "praise", "churn_intent", "competitor"]),
  statement: z.string().min(1),
  asserted_by: z.enum(["customer", "prospect", "our_staff_about_customer", "unknown"]),
  polarity: z.enum(["affirmed", "negated"]),
  modality: z.enum(["happened", "happens_repeatedly", "hypothetical", "reported_second_hand"]),
  spans: z.array(z.object({ segment_id: z.string().min(1), quote: z.string() }).passthrough()).min(1),
  abstained: z.boolean(),
  impact_value: z.number().nullable().optional(),
  impact_unit: z.string().nullable().optional(),
  need_ref: z.string().nullable().optional(),
}).strict();
