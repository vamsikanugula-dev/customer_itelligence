import assert from "node:assert/strict";
import { test } from "node:test";

import {
  calculateUsageCost,
} from "../src/pricing/calculator.js";

import {
  getModelPricing,
  ModelPricingNotFoundError,
} from "../src/pricing/catalog.js";

const provider = "bedrock-mantle";
const model = "zai.glm-4.7-flash";

test("calculates input and output costs for GLM Flash", () => {
  const result = calculateUsageCost({
    provider,
    model,
    inputTokens: 100_000,
    outputTokens: 20_000,
  });

  assert.deepEqual(result, {
    inputCost: "0.007",
    outputCost: "0.008",
    currency: "USD",
  });
});

test("calculates small token counts without floating-point errors", () => {
  const result = calculateUsageCost({
    provider,
    model,
    inputTokens: 12,
    outputTokens: 9,
  });

  assert.deepEqual(result, {
    inputCost: "0.00000084",
    outputCost: "0.0000036",
    currency: "USD",
  });
});

test("zero tokens produce zero cost", () => {
  const result = calculateUsageCost({
    provider,
    model,
    inputTokens: 0,
    outputTokens: 0,
  });

  assert.deepEqual(result, {
    inputCost: "0",
    outputCost: "0",
    currency: "USD",
  });
});

test("rejects negative token counts", () => {
  assert.throws(
    () =>
      calculateUsageCost({
        provider,
        model,
        inputTokens: -1,
        outputTokens: 10,
      }),
    /Token counts must be non-negative safe integers/,
  );
});

test("rejects unsafe token counts", () => {
  assert.throws(
    () =>
      calculateUsageCost({
        provider,
        model,
        inputTokens: Number.MAX_SAFE_INTEGER + 1,
        outputTokens: 10,
      }),
    /Token counts must be non-negative safe integers/,
  );
});

test("unknown provider and model combinations fail closed", () => {
  assert.throws(
    () =>
      calculateUsageCost({
        provider: "unknown-provider",
        model: "unknown-model",
        inputTokens: 100,
        outputTokens: 100,
      }),
    ModelPricingNotFoundError,
  );
});

test("pricing catalog contains the configured model", () => {
  const pricing = getModelPricing(provider, model);

  assert.equal(pricing.inputPerMillion, "0.07");
  assert.equal(pricing.outputPerMillion, "0.40");
  assert.equal(pricing.currency, "USD");
});
