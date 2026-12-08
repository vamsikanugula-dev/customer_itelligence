export interface ModelPricing {
  readonly provider: string;
  readonly model: string;
  readonly currency: string;
  readonly inputPerMillion: string;
  readonly outputPerMillion: string;
  readonly source: string;
}

export const MODEL_PRICING: readonly ModelPricing[] = [
  {
    provider: "bedrock-mantle",
    model: "zai.glm-4.7-flash",
    currency: "USD",
    inputPerMillion: "0.07",
    outputPerMillion: "0.40",
    source: "AWS Bedrock standard on-demand pricing, us-east-1",
  },
];

export class ModelPricingNotFoundError extends Error {
  constructor(provider: string, model: string) {
    super(`No pricing configured for ${provider}/${model}.`);
    this.name = "ModelPricingNotFoundError";
  }
}

export function getModelPricing(
  provider: string,
  model: string,
): ModelPricing {
  const pricing = MODEL_PRICING.find(
    (entry) =>
      entry.provider === provider &&
      entry.model === model,
  );

  if (!pricing) {
    throw new ModelPricingNotFoundError(provider, model);
  }

  return pricing;
}
