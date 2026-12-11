const count = (value) => Number.isSafeInteger(value) && value >= 0;

export function recordedUsage(native) {
  if (!native || typeof native !== "object") return null;
  const input = native.inputTokens;
  const output = native.outputTokens;
  const cacheRead = native.cacheReadTokens;
  const explicitCacheWrite = native.cacheWriteTokens;
  const provenZeroCacheWrite =
    count(input) &&
    count(output) &&
    count(cacheRead) &&
    count(native.totalTokens) &&
    native.totalTokens === input + output + cacheRead;
  const usage = {
    ...(count(input) ? { input } : {}),
    ...(count(output) ? { output } : {}),
    ...(count(cacheRead) ? { cacheRead } : {}),
    ...(count(explicitCacheWrite)
      ? { cacheWrite: explicitCacheWrite }
      : provenZeroCacheWrite
        ? { cacheWrite: 0 }
        : {}),
  };
  return Object.keys(usage).length ? usage : null;
}
