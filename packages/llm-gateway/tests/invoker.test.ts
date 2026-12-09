
import assert from "node:assert/strict";
import { test } from "node:test";

import type {
  LLMProvider,
  ModelInvocationRequest,
  ModelInvocationResponse,
  ProviderInvocationOptions,
} from "../src/providers/types.js";

import { RoutedInvoker } from "../src/routing/invoker.js";
import { ModelRouter } from "../src/routing/router.js";
import { ProviderRegistry } from "../src/providers/registry.js";

class TestProvider implements LLMProvider {
  readonly name = "test-provider";

  calls = 0;
  receivedModel: string | undefined;
  receivedSignal: AbortSignal | undefined;

  async invoke(
    request: ModelInvocationRequest,
    options?: ProviderInvocationOptions,
  ): Promise<ModelInvocationResponse> {
    this.calls += 1;
    this.receivedModel = request.model;
    this.receivedSignal = options?.signal;

    if (this.calls === 1) {
      throw Object.assign(new Error("Rate limited"), {
        status: 429,
      });
    }

    return {
      requestId: request.requestId,
      provider: this.name,
      model: request.model,
      content: "Success",
      usage: {
        inputTokens: 10,
        outputTokens: 5,
        source: "actual",
      },
      stopReason: "stop",
      latencyMs: 20,
    };
  }
}

function createRequest(): ModelInvocationRequest {
  return {
    requestId: "request-123",
    model: "glm-flash",
    messages: [{ role: "user", content: "Hello" }],
    maxTokens: 100,
  };
}

function createInvoker(provider: LLMProvider): RoutedInvoker {
  const registry = new ProviderRegistry();
  registry.register(provider);

  const router = new ModelRouter(registry, {
    "glm-flash": {
      providerName: provider.name,
      model: "zai.glm-4.7-flash",
    },
  });

  return new RoutedInvoker(router, {
    maxAttempts: 2,
    initialDelayMs: 0,
    maxDelayMs: 0,
    random: () => 0,
  });
}

test("routes model and retries a rate-limited provider request", async () => {
  const provider = new TestProvider();
  const invoker = createInvoker(provider);

  const response = await invoker.invoke(createRequest());

  assert.equal(provider.calls, 2);
  assert.equal(provider.receivedModel, "zai.glm-4.7-flash");
  assert.ok(provider.receivedSignal instanceof AbortSignal);

  assert.equal(response.requestId, "request-123");
  assert.equal(response.provider, "test-provider");
  assert.equal(response.model, "zai.glm-4.7-flash");
  assert.equal(response.content, "Success");
});

test("does not retry permanent provider errors", async () => {
  let calls = 0;

  const provider: LLMProvider = {
    name: "permanent-error-provider",

    async invoke(): Promise<ModelInvocationResponse> {
      calls += 1;

      throw Object.assign(new Error("Bad request"), {
        status: 400,
      });
    },
  };

  const invoker = createInvoker(provider);

  await assert.rejects(
    invoker.invoke(createRequest()),
    /Bad request/,
  );

  assert.equal(calls, 1);
});

test("rejects unknown model routes", async () => {
  const provider = new TestProvider();
  const invoker = createInvoker(provider);

  await assert.rejects(
    invoker.invoke({
      ...createRequest(),
      model: "unknown-model",
    }),
    /No provider route configured/,
  );

  assert.equal(provider.calls, 0);
});

test("propagates caller cancellation to the provider without retrying", async () => {
  const provider = new TestProvider();
  const invoker = createInvoker(provider);
  const controller = new AbortController();

  let markStarted!: () => void;
  const started = new Promise<void>((resolve) => {
    markStarted = resolve;
  });

  provider.invoke = async (
    _request: ModelInvocationRequest,
    options?: ProviderInvocationOptions,
  ): Promise<ModelInvocationResponse> => {
    provider.calls += 1;
    provider.receivedSignal = options?.signal;
    markStarted();

    return new Promise<ModelInvocationResponse>((_, reject) => {
      options?.signal?.addEventListener(
        "abort",
        () => {
          reject(
            Object.assign(new Error("Request aborted"), {
              name: "AbortError",
            }),
          );
        },
        { once: true },
      );
    });
  };

  const invocation = invoker.invoke(
    createRequest(),
    { signal: controller.signal },
  );

  await started;
  controller.abort();

  await assert.rejects(
    invocation,
    (error: unknown) =>
      error instanceof Error && error.name === "AbortError",
  );

  assert.equal(provider.calls, 1);
  assert.ok(provider.receivedSignal instanceof AbortSignal);
  assert.equal(provider.receivedSignal.aborted, true);
});
