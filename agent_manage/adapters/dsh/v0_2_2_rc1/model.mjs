// Fixed native pi-ai route, backed only by the current trusted stdin turn's key.
import path from "node:path";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";

export const name = "unitag-dsh-model";
export const inject = ["llm"];
let context, pi, configured, currentKey;

export async function apply(ctx, options) {
  context = ctx;
  const resolve = createRequire(
    path.join(options.dependencies, "package.json"),
  ).resolve;
  pi = await import(pathToFileURL(resolve("@deepseek-ai/dsh-llm-pi-ai")));
  const { CredentialProvider } = await import(
    pathToFileURL(resolve("@deepseek-ai/dsh-credentials"))
  );
  class StdinCredentials extends CredentialProvider {
    async resolve(ref) {
      return ref === "UNITAG_DSH_TURN_KEY" && currentKey
        ? { value: currentKey, source: "trusted-stdin-turn" }
        : undefined;
    }
    async describe(ref) {
      return {
        configured: ref === "UNITAG_DSH_TURN_KEY" && Boolean(currentKey),
        writable: false,
      };
    }
    async readRecord() {
      return undefined;
    }
    async describeRecord() {
      return { configured: false, writable: false };
    }
    async listRecords() {
      return [];
    }
    async set() {
      throw Error("Read-only ephemeral credentials");
    }
    async unset() {
      throw Error("Read-only ephemeral credentials");
    }
    async modifyRecord() {
      throw Error("Read-only ephemeral credentials");
    }
    async deleteRecord() {
      throw Error("Read-only ephemeral credentials");
    }
  }
  new StdinCredentials(ctx);
}

export function validateModel(value) {
  const allowed = [
    "baseUrl",
    "api",
    "id",
    "maxTokens",
    "contextWindow",
    "alternatives",
    "reasoningEfforts",
    "vision",
  ];
  if (
    !value ||
    typeof value !== "object" ||
    Array.isArray(value) ||
    Object.keys(value).some((key) => !allowed.includes(key))
  )
    throw Error("Invalid model policy");
  const endpoint = new URL(value.baseUrl);
  if (
    !["http:", "https:"].includes(endpoint.protocol) ||
    endpoint.username ||
    endpoint.password ||
    endpoint.search ||
    endpoint.hash ||
    !["openai-completions", "anthropic-messages"].includes(value.api) ||
    typeof value.id !== "string" ||
    !value.id ||
    value.id.length > 200 ||
    /[\x00-\x1f\x7f]/.test(value.id)
  )
    throw Error("Invalid model policy");
  const maxTokens = value.maxTokens ?? 512;
  if (
    !Number.isInteger(maxTokens) ||
    maxTokens < 1 ||
    maxTokens > 2048
  )
    throw Error("Invalid model budgets");
  const options = [
    {
      id: value.id,
      contextWindow: value.contextWindow,
      reasoningEfforts: value.reasoningEfforts,
      vision: value.vision,
    },
    ...(value.alternatives ?? []),
  ];
  if (
    options.length > 512 ||
    new Set(options.map((o) => o.id)).size !== options.length
  )
    throw Error("Invalid model catalog");
  const catalog = options.map((o) => {
    const contextWindow = o.contextWindow ?? 32768;
    if (!Number.isSafeInteger(contextWindow) || contextWindow < 1024 || contextWindow > 0x7fffffff)
      throw Error("Invalid model context window");
    if (typeof o.id !== "string" || !o.id.trim() || o.id.length > 200)
      throw Error("Invalid model id");
    const efforts = o.reasoningEfforts ?? false;
    if (
      efforts !== false &&
      (!efforts ||
        typeof efforts !== "object" ||
        Array.isArray(efforts) ||
        !Object.entries(efforts).every(
          ([k, v]) =>
            ["off", "minimal", "low", "medium", "high", "xhigh"].includes(k) &&
            (v === null || typeof v === "string"),
        ))
    )
      throw Error("Invalid efforts");
    return {
      id: o.id,
      contextWindow,
      maxTokens,
      reasoningEfforts: efforts,
      input: o.vision === true ? ["text", "image"] : ["text"],
    };
  });
  return {
    baseUrl: endpoint.href.replace(/\/$/, ""),
    api: value.api,
    id: value.id,
    maxTokens,
    contextWindow: catalog[0].contextWindow,
    catalog,
  };
}

export function configureModel(value) {
  const model = validateModel(value);
  if (configured) {
    if (JSON.stringify(model) !== JSON.stringify(configured))
      throw Error("Restart required to replace model policy");
    return configured;
  }
  pi.apply(
    context,
    pi.Config({
      providers: {
        "unitag-model": {
          api: model.api,
          baseURL: model.baseUrl,
          apiKeyEnv: "UNITAG_DSH_TURN_KEY",
          models: model.catalog,
          retryPolicy: { mode: "normal", maxRetries: 0 },
          streamIdleTimeoutMs: 20000,
        },
      },
    }),
  );
  configured = model;
  return model;
}

export const modelPolicy = () => configured;
export function setTurnKey(key) {
  currentKey = key;
}
export function agentOptions() {
  return {
    get provider() {
      return configured ? "unitag-model" : undefined;
    },
    get model() {
      return configured?.id;
    },
    get maxTokens() {
      return configured?.maxTokens;
    },
  };
}
