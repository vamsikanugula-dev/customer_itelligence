
import type { LLMProvider } from "./types.js";

export class ProviderAlreadyRegisteredError extends Error {
  constructor(providerName: string) {
    super(`Provider "${providerName}" is already registered.`);
    this.name = "ProviderAlreadyRegisteredError";
  }
}

export class ProviderNotFoundError extends Error {
  constructor(providerName: string) {
    super(`Provider "${providerName}" is not registered.`);
    this.name = "ProviderNotFoundError";
  }
}

export class ProviderRegistry {
  private readonly providers = new Map<string, LLMProvider>();

  register(provider: LLMProvider): void {
    const name = provider.name.trim();

    if (!name) {
      throw new Error("Provider name cannot be empty.");
    }

    if (this.providers.has(name)) {
      throw new ProviderAlreadyRegisteredError(name);
    }

    this.providers.set(name, provider);
  }

  get(name: string): LLMProvider {
    const provider = this.providers.get(name);

    if (!provider) {
      throw new ProviderNotFoundError(name);
    }

    return provider;
  }

  has(name: string): boolean {
    return this.providers.has(name);
  }

  list(): readonly string[] {
    return [...this.providers.keys()];
  }
}
