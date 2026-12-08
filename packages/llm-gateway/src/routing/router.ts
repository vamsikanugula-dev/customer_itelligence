
import type { LLMProvider } from "../providers/types.js";
import { ProviderRegistry } from "../providers/registry.js";

export interface ModelRoute {
  /** Name used to retrieve the provider from ProviderRegistry. */
  readonly providerName: string;

  /** Actual model identifier sent to the provider API. */
  readonly model: string;
}

export interface ResolvedModelRoute {
  readonly requestedModel: string;
  readonly provider: LLMProvider;
  readonly model: string;
}

export class ModelRouteNotFoundError extends Error {
  constructor(model: string) {
    super(`No provider route configured for model "${model}".`);
    this.name = "ModelRouteNotFoundError";
  }
}

export class ModelRouter {
  private readonly routes = new Map<string, ModelRoute>();

  constructor(
    private readonly registry: ProviderRegistry,
    routes: Readonly<Record<string, ModelRoute>>,
  ) {
    for (const [requestedModel, route] of Object.entries(routes)) {
      if (!requestedModel.trim()) {
        throw new Error("Requested model name cannot be empty.");
      }

      if (!route.providerName.trim()) {
        throw new Error(
          `Provider name cannot be empty for model "${requestedModel}".`,
        );
      }

      if (!route.model.trim()) {
        throw new Error(
          `Target model cannot be empty for model "${requestedModel}".`,
        );
      }

      this.routes.set(
        requestedModel,
        Object.freeze({
          providerName: route.providerName,
          model: route.model,
        }),
      );
    }
  }

  resolve(requestedModel: string): ResolvedModelRoute {
    if (!requestedModel.trim()) {
      throw new Error("Requested model name cannot be empty.");
    }

    const route = this.routes.get(requestedModel);

    if (!route) {
      throw new ModelRouteNotFoundError(requestedModel);
    }

    return {
      requestedModel,
      provider: this.registry.get(route.providerName),
      model: route.model,
    };
  }

  listModels(): readonly string[] {
    return [...this.routes.keys()];
  }
}
