// Literal template prose must not become a DSH {{variable}} expression.
export const name = "unitag-dsh-persona";
export const inject = ["systemPrompt"];
export function apply(ctx, config) {
  ctx.effect(() =>
    ctx.systemPrompt.section({
      name: "deployment:persona-prefix",
      order: ctx.systemPrompt.getSectionOrder("DEPLOYMENT_PERSONA_PREFIX"),
      text: config.prefix,
      interpolate: false,
    }),
  );
  ctx.effect(() =>
    ctx.systemPrompt.section({
      name: "deployment:persona-suffix",
      order: ctx.systemPrompt.getSectionOrder("DEPLOYMENT_PERSONA_SUFFIX"),
      text: "",
      interpolate: false,
    }),
  );
  ctx.systemPrompt.suppressRuntimeContext();
}
