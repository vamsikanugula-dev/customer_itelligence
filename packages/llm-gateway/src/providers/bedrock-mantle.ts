
import OpenAI from "openai";
import type { ChatCompletion } from "openai/resources/chat/completions";

import type { BedrockMantleConfig } from "../config.js";

import {
  ProviderError,
  normalizeProviderError,
} from "./errors.js";

import type {
  LLMProvider,
  ModelInvocationRequest,
  ModelInvocationResponse,
  ProviderInvocationOptions,
} from "./types.js";

export class BedrockMantleProvider implements LLMProvider {
  readonly name = "bedrock-mantle";

  private readonly client: OpenAI;

  constructor(config: BedrockMantleConfig, client?: OpenAI) {
    this.client =
      client ??
      new OpenAI({
        apiKey: config.apiKey,
        baseURL: config.baseURL,
        timeout: 30_000,
        maxRetries: 0,
      });
  }

  async invoke(
    request: ModelInvocationRequest,
    options?: ProviderInvocationOptions,
  ): Promise<ModelInvocationResponse> {
    const startedAt = Date.now();

    let completion: ChatCompletion;

    try {
      completion = (await this.client.chat.completions.create(
        {
          model: request.model,
          messages: request.messages.map((message) => ({
            role: message.role,
            content: message.content,
          })),
          max_tokens: request.maxTokens,
          stream: false,
          ...(request.temperature !== undefined
            ? { temperature: request.temperature }
            : {}),
          ...(request.topP !== undefined
            ? { top_p: request.topP }
            : {}),
        },
        options?.signal ? { signal: options.signal } : undefined,
      )) as ChatCompletion;
    } catch (error) {
      throw normalizeProviderError(error);
    }

    const choice = completion.choices[0];

    if (!choice) {
      throw new ProviderError(
        "Bedrock Mantle returned no completion choices.",
        {
          category: "invalid_response",
          retryable: false,
        },
      );
    }

    if (typeof choice.message.content !== "string") {
      throw new ProviderError(
        "Bedrock Mantle returned no text response.",
        {
          category: "invalid_response",
          retryable: false,
        },
      );
    }

    const usage = completion.usage;

    return {
      requestId: request.requestId,
      provider: this.name,
      model: completion.model || request.model,
      content: choice.message.content,
      usage: {
        inputTokens: usage?.prompt_tokens ?? 0,
        outputTokens: usage?.completion_tokens ?? 0,
        source: usage ? "actual" : "not_applicable",
      },
      stopReason: choice.finish_reason,
      latencyMs: Math.max(0, Date.now() - startedAt),
    };
  }
}
