
export type MessageRole = "system" | "user" | "assistant";

export interface ChatMessage {
  readonly role: MessageRole;
  readonly content: string;
}

export type ProviderUsageSource =
  | "actual"
  | "estimated"
  | "not_applicable";

export interface ModelInvocationRequest {
  /** Gateway-generated idempotency key. */
  readonly requestId: string;

  /** Provider-specific model identifier. */
  readonly model: string;

  readonly messages: readonly ChatMessage[];

  /** Maximum number of tokens the model may generate. */
  readonly maxTokens: number;

  readonly temperature?: number;
  readonly topP?: number;
}

export interface ModelUsage {
  readonly inputTokens: number;
  readonly outputTokens: number;
  readonly source: ProviderUsageSource;
}

export interface ModelInvocationResponse {
  readonly requestId: string;
  readonly provider: string;
  readonly model: string;
  readonly content: string;
  readonly usage: ModelUsage;
  readonly stopReason: string | null;
  readonly latencyMs: number;
}

/** Optional controls passed to a provider invocation. */
export interface ProviderInvocationOptions {
  readonly signal?: AbortSignal;
}

/**
 * Every LLM provider adapter must implement this interface.
 * The gateway depends on this contract, not on provider SDKs.
 */
export interface LLMProvider {
  readonly name: string;

  invoke(
    request: ModelInvocationRequest,
    options?: ProviderInvocationOptions,
  ): Promise<ModelInvocationResponse>;
}
