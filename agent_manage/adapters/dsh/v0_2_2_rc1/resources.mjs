// Only a file reference resolved from the authorized native message is accepted.
import fs from "node:fs";
import { createHash } from "node:crypto";
import path from "node:path";

export const MAX_DELIVERY_BYTES = 64 * 1024 * 1024;
const fileTypes = new Map(Object.entries({
  png:"image/png", jpg:"image/jpeg", jpeg:"image/jpeg", gif:"image/gif", webp:"image/webp",
  avif:"image/avif", mp4:"video/mp4", webm:"video/webm", mov:"video/quicktime",
  mp3:"audio/mpeg", wav:"audio/wav", m4a:"audio/mp4", ogg:"audio/ogg",
  txt:"text/plain", md:"text/markdown", csv:"text/csv", json:"application/json",
  html:"text/html", htm:"text/html", pdf:"application/pdf", zip:"application/zip",
}));

export function fileMime(ref) {
  if (ref.mediaType && ref.mediaType !== "application/octet-stream") return ref.mediaType;
  return fileTypes.get(path.extname(ref.name ?? "").slice(1).toLowerCase()) ?? "application/octet-stream";
}

export function toolFiles(event) {
  if (event?.type !== "tool/result") return [];
  return event.data.message.content.flatMap((b, index) =>
    ["image", "file"].includes(b.type) && b.attachment
      ? [{type: b.type === "image" ? "imageRef" : "fileRef", index,
          fileName: b.attachment.name, mimeType: fileMime(b.attachment), sizeBytes: b.attachment.bytes}]
      : []);
}

const deliveryTools = new Set(["workspace_deliver", "deliver_text_file", "image_generate"]);
export function deliveryRow(session, event, content = toolFiles(event)) {
  if (!session || !content.length) return;
  const message = event.data.message;
  if (!message?.toolCallId || message.isError !== false) return;
  // Results do not name their tool. Resolve only within this native turn, even across history pages.
  for (let i = event.seq - 1; i >= 0; --i) {
    const prev = session.eventAt(i);
    if (!prev || ["turn/start", "turn/end", "user/message"].includes(prev.type)) return;
    if (prev.type !== "tool/call" || prev.data.callId !== message.toolCallId) continue;
    if (!deliveryTools.has(prev.data.name)) return;
    return {seq: event.seq, timestamp: event.time, role: "assistant", statistics: null, delivery: true, content};
  }
}

const verified = new Map();
const refuse = () => {
  throw Object.assign(Error("Invalid native file"), { code: "NOT_FOUND" });
};
const identity = (s) => [s.dev, s.ino, s.size, s.mtimeNs, s.ctimeNs].join(":");
export async function nativeFileRange(store, ref, offset, length) {
  const digest = /^sha256:([a-f0-9]{64})$/.exec(ref.attachmentId)?.[1];
  if (
    !digest ||
    !Number.isSafeInteger(ref.bytes) ||
    offset < 0 ||
    offset >= Math.max(ref.bytes, 1)
  )
    refuse();
  const actual = await store.fileHostPath(ref);
  if (!actual) refuse();
  const fd = await fs.promises.open(
    actual,
    fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW,
  );
  try {
    const stat = await fd.stat({ bigint: true }),
      key = identity(stat);
    if (!stat.isFile() || Number(stat.size) !== ref.bytes) refuse();
    if (verified.get(digest) !== key) {
      const hash = createHash("sha256"),
        buf = Buffer.allocUnsafe(262144);
      for (let pos = 0; pos < ref.bytes;) {
        const { bytesRead } = await fd.read(
          buf,
          0,
          Math.min(buf.length, ref.bytes - pos),
          pos,
        );
        if (!bytesRead) refuse();
        hash.update(buf.subarray(0, bytesRead));
        pos += bytesRead;
      }
      if (
        hash.digest("hex") !== digest ||
        identity(await fd.stat({ bigint: true })) !== key
      )
        refuse();
      if (verified.size >= 256) verified.delete(verified.keys().next().value);
      verified.set(digest, key);
    }
    const slice = Buffer.allocUnsafe(Math.min(ref.bytes - offset, length));
    for (let n = 0; n < slice.length;) {
      const { bytesRead } = await fd.read(
        slice,
        n,
        slice.length - n,
        offset + n,
      );
      if (!bytesRead) refuse();
      n += bytesRead;
    }
    if (identity(await fd.stat({ bigint: true })) !== key) refuse();
    return {
      contentType: fileMime(ref),
      totalBytes: ref.bytes,
      offset,
      encoding: "base64",
      sha256: digest,
      data: slice.toString("base64"),
    };
  } finally {
    await fd.close();
  }
}
