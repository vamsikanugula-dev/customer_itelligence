
import assert from "node:assert/strict";
import { test } from "node:test";
import OpenAI from "openai";

import { BedrockMantleProvider } from "../src/providers/bedrock-mantle.js";
import type { BedrockMantleConfig } from "../src/config.js";

const config: BedrockMantleConfig = {
  apiKey: "test-api-key",
  baseURL: "https://bedrock-mantle.us-east-1.api.aws/v1",
  defaultModel: "zai.glm-4.7-flash",
};

const request = {
  requestId: "request-001",
  model: "zai.glm-4.7-flash",
  messages: [
    { role: "user" as const, content: "Explain RAG in one sentence." },
  ],
  maxTokens: 100,
};

function createMockClient(response: unknown): OpenAI {
  return {
    chat: {
      completions: {
        create: async () => response,
      },
    },
  } as unknown as OpenAI;
}

test("normalizes a Mantle response and records actual token usage", async () => {
  const client = createMockClient({
    model: "zai.glm-4.7-flash",
    choices: [
      {
        message: { content: "RAG combines retrieval with generation." },
        finish_reason: "stop",
      },
    ],
    usage: {
      prompt_tokens: 12,
      completion_tokens: 9,
      total_tokens: 21,
    },
  });

  const provider = new BedrockMantleProvider(config, client);
  const result = await provider.invoke(request);

  assert.equal(result.requestId, "request-001");
  assert.equal(result.provider, "bedrock-mantle");
  assert.equal(result.content, "RAG combines retrieval with generation.");
  assert.deepEqual(result.usage, {
    inputTokens: 12,
    outputTokens: 9,
    source: "actual",
  });
  assert.equal(result.stopReason, "stop");
  assert.ok(result.latencyMs >= 0);
});

test("marks usage unavailable when Mantle does not return token counts", async () => {
  const client = createMockClient({
    model: "zai.glm-4.7-flash",
    choices: [
      {
        message: { content: "Hello." },
        finish_reason: "stop",
      },
    ],
    usage: null,
  });

  const provider = new BedrockMantleProvider(config, client);
  const result = await provider.invoke(request);

  assert.deepEqual(result.usage, {
    inputTokens: 0,
    outputTokens: 0,
    source: "not_applicable",
  });
});

test("rejects a response with no completion choices", async () => {
  const client = createMockClient({
    model: "zai.glm-4.7-flash",
    choices: [],
    usage: null,
  });

  const provider = new BedrockMantleProvider(config, client);

  await assert.rejects(
    provider.invoke(request),
    /no completion choices/,
  );
});

test("rejects a response without text content", async () => {
  const client = createMockClient({
    model: "zai.glm-4.7-flash",
    choices: [
      {
        message: { content: null },
        finish_reason: "tool_calls",
      },
    ],
    usage: null,
  });

  const provider = new BedrockMantleProvider(config, client);

  await assert.rejects(
    provider.invoke(request),
    /no text response/,
  );
});
