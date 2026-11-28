# OpenClaw adapter compatibility

Select the adapter before opening the native socket. The input is the exact
package version (for example, `2026.7.1-2`, not its Git tag, image tag, or
a normalized date). On a Host, the trusted registration supplies the candidate
version; the Gateway's hello must confirm that exact version.

## Manager routing

The source of truth is
[`resolve_compatibility(version)`](../agent_manage/adapters/openclaw/version.py).
It returns the adapter folder, the implementation selected for each capability,
and whether that exact version has passed the local native-chat fixture.

| Native version | Adapter under `adapters/openclaw/` | Config and history | Independent capabilities |
| --- | --- | --- | --- |
| `2026.7.1`–`2026.7.32`, including numeric packaging revisions | `v2026_7/` | July JSON config; raw digest; local index and transcript reader | July Codex SDK rule; standard Host hot reload only on exact `2026.7.1` |
| `2026.7.33` up to (excluding) `2026.8.1` | `v2026_7/` | Same July layout with trusted opaque revision pin | July Codex SDK rule; no Host hot reload |
| `2026.8.1` up to (excluding) `2026.9.2` | `v2026_11/` | Canonical JSON5 `agents.entries`; opaque pin; bounded Gateway text tail (`maxChars`) and anchored message lookup | No legacy transcript reader, archives, attachments, Codex SDK or Host hot reload in this pilot |
| `2026.9.2` up to (excluding) `2026.10.5` | `v2026_11/` | Same, with native history byte budget (`maxBytes`) | Same pilot scope |
| `2026.10.5` onward until the next registered family | `v2026_11/` | Same, with direct single-message lookup that takes the exact segment ID | Same pilot scope |
| Versions before `2026.7.1`, named previews and unreadable versions | No chat adapter | No fallback for these inputs | Existing July CLI history/Codex selection remains independent |

The two adapters are siblings: the OpenClaw runtime owns the shared wire-4
Gateway client, run state and event forwarding. Each family owns its config
normalization, session index, history and version-specific behavior.

Stable versions select the newest registered lower boundary by numeric
`(year, month, patch)`. Numeric packaging revisions stay in the same family
but the handshake still checks the exact version string. For example,
`2027.1.1` currently selects `v2026_11/` as an unverified candidate. Adding a
future boundary at `2027.2.1` changes only that version and later ones, and
does not copy old capabilities into the new family. November-family bindings accept canonical
`agents.entries`, not an unmigrated legacy roster. Native chat validation does
not imply production provisioning or management support.

## Upstream breakpoints (not Manager admission rules)

| Verified upstream tag | Change relevant to the adapter |
| --- | --- |
| [`2026.7.33` config RPC](https://github.com/openclaw/openclaw/blob/v2026.7.33/src/gateway/server-methods/config.ts), [`2026.7.35` session store](https://github.com/openclaw/openclaw/blob/v2026.7.35/docs/concepts/session.md) | July maintenance releases backport opaque revision tokens without adopting the new SQLite session store. |
| [`2026.8.1-beta.2`](https://github.com/openclaw/openclaw/blob/v2026.8.1-beta.2/src/gateway/server/ws-connection/control-ui-build-admission.ts) | Bundled same-origin Control UI starts enforcing a matching build ID. This is not a wire-version bump or a change to backend client IDs. |
| [`2026.8.1-beta.3`](https://github.com/openclaw/openclaw/blob/v2026.8.1-beta.3/src/gateway/config-get-response.ts) | The checked tag projects `config.get.hash` as an opaque revision rather than exposing the raw file digest. |
| [`2026.8.1`](https://github.com/openclaw/openclaw/blob/v2026.8.1/docs/concepts/session.md) | Stable documentation puts runtime sessions and transcripts in SQLite by default; `sessions.json` becomes a legacy migration source. |
| [`2026.9.9`](https://github.com/openclaw/openclaw/blob/v2026.9.9/src/config/types.agents.ts), [`2026.10.1`](https://github.com/openclaw/openclaw/blob/v2026.10.1/src/config/types.agents.ts) | The September line still declares both `entries` and legacy `list`. The October mainline no longer declares `list`, starting at the checked `2026.10.1-beta.1`. [Upstream removal](https://github.com/openclaw/openclaw/commit/48d366fbe5b5) is from the authored config, not a claim that legacy migration was removed. |
| [`2026.8.1` reload policy](https://github.com/openclaw/openclaw/blob/v2026.8.1/docs/gateway/configuration.md#reload-modes) | The old `hot` and `restart` modes are retired; do not infer compatibility for the July Host reload command. |
| [`2026.9.1` history schema](https://github.com/openclaw/openclaw/blob/v2026.9.1/packages/gateway-protocol/src/schema/logs-chat.ts), [`2026.9.2` history schema](https://github.com/openclaw/openclaw/blob/v2026.9.2/packages/gateway-protocol/src/schema/logs-chat.ts) | `chat.history` adds the native `maxBytes` parameter. |
| [`2026.10.4` message schema](https://github.com/openclaw/openclaw/blob/v2026.10.4/packages/gateway-protocol/src/schema/logs-chat.ts), [`2026.10.5` message schema](https://github.com/openclaw/openclaw/blob/v2026.10.5/packages/gateway-protocol/src/schema/logs-chat.ts) | `chat.message.get` can now bind lookup to the exact `sessionId`. Earlier adapters use an anchored history lookup and verify both the exact returned segment and message. |

Test both sides of new boundaries against real Gateways. Do not mark a
fallback candidate as native-tested just because its adapter is known.
If only one capability changes, change its rule or implementation rather than
forking an entire folder. Never downgrade the adapter and retry a native write
after a timeout or rejection. See the [November verification fixture](openclaw-november-chat-pilot.md).
