
import { getModelPricing } from "./catalog.js";

const DECIMAL_PLACES = 12;
const SCALE = 10n ** BigInt(DECIMAL_PLACES);
const TOKENS_PER_MILLION = 1_000_000n;

export interface UsageCostInput {
  readonly provider: string;
  readonly model: string;
  readonly inputTokens: number;
  readonly outputTokens: number;
}

export interface UsageCost {
  readonly inputCost: string;
  readonly outputCost: string;
  readonly currency: string;
}

function parseDecimal(value: string): bigint {
  if (!/^\d+(\.\d{1,12})?$/.test(value)) {
    throw new Error("Pricing must be a non-negative decimal string.");
  }

  const parts = value.split(".");
  const whole = parts[0] ?? "0";
  const fraction = parts[1] ?? "";

  return (
    BigInt(whole) * SCALE +
    BigInt(fraction.padEnd(DECIMAL_PLACES, "0"))
  );
}

function formatDecimal(value: bigint): string {
  const whole = value / SCALE;

  const fraction = (value % SCALE)
    .toString()
    .padStart(DECIMAL_PLACES, "0");

  const trimmedFraction = fraction.replace(/0+$/, "");

  return trimmedFraction
    ? `${whole}.${trimmedFraction}`
    : whole.toString();
}

function calculateTokenCost(
  tokens: number,
  pricePerMillion: string,
): string {
  if (!Number.isSafeInteger(tokens) || tokens < 0) {
    throw new Error(
      "Token counts must be non-negative safe integers.",
    );
  }

  const price = parseDecimal(pricePerMillion);
  const numerator = BigInt(tokens) * price;

  // Round half-up to 12 decimal places.
  const rounded =
    (numerator + TOKENS_PER_MILLION / 2n) /
    TOKENS_PER_MILLION;

  return formatDecimal(rounded);
}

export function calculateUsageCost(
  input: UsageCostInput,
): UsageCost {
  const pricing = getModelPricing(
    input.provider,
    input.model,
  );

  return {
    inputCost: calculateTokenCost(
      input.inputTokens,
      pricing.inputPerMillion,
    ),
    outputCost: calculateTokenCost(
      input.outputTokens,
      pricing.outputPerMillion,
    ),
    currency: pricing.currency,
  };
}
