// Content only: the model never supplies a path or native attachment identifier.
import path from "node:path";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";

export const name = "unitag-delivery";
export const inject = ["tools", "attachments"];
export async function apply(ctx, config) {
  const resolve = createRequire(
    path.join(config.dependencies, "package.json"),
  ).resolve;
  const { defineTool } = await import(
    pathToFileURL(resolve("@deepseek-ai/dsh-tools"))
  );
  ctx.tools.register(
    defineTool({
      name: "deliver_text_file",
      description:
        "Deliver a UTF-8 text, markdown, CSV or JSON file to this conversation. Does not run commands.",
      parameters: {
        name: { type: "string", required: true },
        text: { type: "string", required: true },
      },
      output: {
        schema: {
          type: "object",
          additionalProperties: false,
          properties: {
            attachment: {
              type: "object",
              required: true,
              additionalProperties: false,
              properties: {
                attachmentId: { type: "string", required: true },
                name: { type: "string", required: true },
                bytes: { type: "integer", required: true },
              },
            },
          },
        },
        render: (_args, value) => [
          { type: "file", attachment: value.attachment },
        ],
      },
      async execute({ name, text }, exec) {
        if (
          !exec.agent ||
          typeof name !== "string" ||
          !/^[-\p{L}\p{N}_ .]{1,110}\.(txt|md|csv|json)$/iu.test(name) ||
          typeof text !== "string" ||
          Buffer.byteLength(text) > 65536
        )
          throw Error(
            "Expected a plain filename and at most 64 KiB of UTF-8 text",
          );
        return {
          attachment: await ctx.attachments.saveFile({
            data: Buffer.from(text),
            name,
          }),
        };
      },
    }),
  );
}
