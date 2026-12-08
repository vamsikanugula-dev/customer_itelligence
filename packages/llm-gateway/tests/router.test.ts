
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  ModelRouteNotFoundError,
  ModelRouter,
} from "../src/routing/router.js";
import { ProviderRegistry } from "../src/providers/registry.js";
import type {
  LLMProvider,
  ModelInvocationRequest,
  ModelInvocationResponse,
} from "../src/providers/types.js";

class TestProvider implements LLMProvider {
  readonly name = "bedrock-mantle";

  async invoke(
    request: ModelInvocationRequest,
  ): Promise<ModelInvocationResponse> {
    return {
      requestId: request.requestId,
      provider: this.name,
      model: request.model,
      content: "Test response",
      usage: {
        inputTokens: 0,
        outputTokens: 0,
        source: "not_applicable",
      },
      stopReason: "stop",
      latencyMs: 0,
    };
  }
}

function createRouter(): ModelRouter {
  const registry = new ProviderRegistry();
  registry.register(new TestProvider());

  return new ModelRouter(registry, {
    "glm-flash": {
      providerName: "bedrock-mantle",
      model: "zai.glm-4.7-flash",
    },
  });
}

test("resolves a logical model name to its provider and actual model", () => {
  const router = createRouter();

  const result = router.resolve("glm-flash");

  assert.equal(result.requestedModel, "glm-flash");
  assert.equal(result.provider.name, "bedrock-mantle");
  assert.equal(result.model, "zai.glm-4.7-flash");
});

test("throws when a model has no configured route", () => {
  const router = createRouter();

  assert.throws(
    () => router.resolve("unknown-model"),
    ModelRouteNotFoundError,
  );
});

test("throws when the requested model is empty", () => {
  const router = createRouter();

  assert.throws(
    () => router.resolve(""),
    /Requested model name cannot be empty/,
  );
});

test("throws when a route references an unregistered provider", () => {
  const registry = new ProviderRegistry();

  const router = new ModelRouter(registry, {
    "glm-flash": {
      providerName: "bedrock-mantle",
      model: "zai.glm-4.7-flash",
    },
  });

  assert.throws(
    () => router.resolve("glm-flash"),
    /is not registered/,
  );
});

test("lists configured model names", () => {
  const router = createRouter();

  assert.deepEqual(router.listModels(), ["glm-flash"]);
});

test("rejects an empty provider name in route configuration", () => {
  const registry = new ProviderRegistry();

  assert.throws(
    () =>
      new ModelRouter(registry, {
        "glm-flash": {
          providerName: " ",
          model: "zai.glm-4.7-flash",
        },
      }),
    /Provider name cannot be empty/,
  );
});
