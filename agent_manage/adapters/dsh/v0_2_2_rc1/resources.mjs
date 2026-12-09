// Only a file reference resolved from the authorized native message is accepted.
import fs from "node:fs";
import { createHash } from "node:crypto";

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
      contentType: "application/octet-stream",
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
