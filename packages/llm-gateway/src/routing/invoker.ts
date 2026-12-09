import type {
  ModelInvocationRequest,
  ModelInvocationResponse,
  ProviderInvocationOptions,
} from "../providers/types.js";

import { ModelRouter } from "./router.js";
import { withRetry, type RetryOptions } from "./retry.js";

export class RoutedInvoker {
  constructor(
    private readonly router: ModelRouter,
    private readonly retryOptions: RetryOptions = {},
  ) {}

  async invoke(
    request: ModelInvocationRequest,
    options?: ProviderInvocationOptions,
  ): Promise<ModelInvocationResponse> {
    const route = this.router.resolve(request.model);

    const providerRequest: ModelInvocationRequest = {
      ...request,
      model: route.model,
    };

    return withRetry(
      (signal) =>
        route.provider.invoke(providerRequest, { signal }),
      this.retryOptions,
      options?.signal,
    );
  }
}
