
import assert from "node:assert/strict";
import test from "node:test";

import {
  ProviderAlreadyRegisteredError,
  ProviderNotFoundError,
  ProviderRegistry,
} from "../src/providers/registry.js";

import { MockProvider } from "../src/providers/mock.js";

import type { LLMProvider } from "../src/providers/types.js";

const request = {
  requestId: "test-request-001",
  model: "test-model",
  messages: [
    { role: "system" as const, content: "Be helpful." },
    { role: "user" as const, content: "Explain RAG." },
  ],
  maxTokens: 100,
};

test("registers and retrieves a provider", () => {
  const registry = new ProviderRegistry();
  const provider = new MockProvider();

  registry.register(provider);

  assert.equal(registry.get("mock"), provider);
  assert.equal(registry.has("mock"), true);
});

test("rejects duplicate provider registration", () => {
  const registry = new ProviderRegistry();

  registry.register(new MockProvider());

  assert.throws(
    () => registry.register(new MockProvider()),
    ProviderAlreadyRegisteredError,
  );
});

test("throws when retrieving an unknown provider", () => {
  const registry = new ProviderRegistry();

  assert.throws(
    () => registry.get("unknown"),
    ProviderNotFoundError,
  );
});

test("lists registered provider names", () => {
  const registry = new ProviderRegistry();

  registry.register(new MockProvider());

  assert.deepEqual(registry.list(), ["mock"]);
});

test("mock provider returns the normalized response contract", async () => {
  const provider: LLMProvider = new MockProvider();

  const response = await provider.invoke(request);

  assert.equal(response.requestId, request.requestId);
  assert.equal(response.provider, "mock");
  assert.equal(response.model, request.model);
  assert.equal(response.content, "Mock response to: Explain RAG.");
  assert.deepEqual(response.usage, {
    inputTokens: 0,
    outputTokens: 0,
    source: "not_applicable",
  });
  assert.equal(response.stopReason, "mock");
  assert.equal(response.latencyMs, 0);
});
