import type {
  LLMProvider,
  ModelInvocationRequest,
  ModelInvocationResponse,
} from "./types.js";

export class MockProvider implements LLMProvider {
  readonly name = "mock";

  async invoke(
    request: ModelInvocationRequest,
  ): Promise<ModelInvocationResponse> {
    const lastUserMessage = [...request.messages]
      .reverse()
      .find((message) => message.role === "user");

    const content = lastUserMessage
      ? `Mock response to: ${lastUserMessage.content}`
      : "Mock response: no user message provided.";

    return {
      requestId: request.requestId,
      provider: this.name,
      model: request.model,
      content,
      usage: {
        inputTokens: 0,
        outputTokens: 0,
        source: "not_applicable",
      },
      stopReason: "mock",
      latencyMs: 0,
    };
  }
}
