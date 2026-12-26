# Chat2 Host WebSocket Handoff

Use the existing authenticated `POST /api/frontend/agent/{agentIdentify}/chat/ticket`
and open the returned `wsUrl`. The first WebSocket frame is
`{"type":"auth","ticket":"<one-time-platform-ticket>"}`. Subsequent requests use
the `runtimeId` from `hello`; do not attach the ticket to every request.
Reconnect with a new ticket and do not resend writes automatically.

## Attachments

Small attachments can be sent inline on the existing WebSocket:

```json
{"type":"request","requestId":"transport-1","method":"runs.create","params":{
  "runtimeId":"instance","threadId":"thread_...","expectedCurrentSegmentId":"segment_...",
  "message":"Describe this screenshot","clientRequestId":"stable-send-id",
  "attachments":[{"type":"image","mimeType":"image/png","fileName":"screenshot.png","content":"<plain base64>"}]
}}
```

Inline limits are 23 MiB of combined Base64 and 24 MiB including JSON. Legacy
flows accept five inline items and up to 6 MiB per image. Legacy types are PNG,
JPEG, WebP, GIF, PDF and plain text. Use nonempty standard Base64 with no
data-URL prefix. Local paths and remote URLs cannot be used as attachments.

The local discovery addition is `capabilities.get {runtimeId}`. An authorized
instance grant returns the normal method catalog and an optional
`attachments:{mode:"inline",maxCount,maxBase64Bytes,maxImageBytes,maxRequestBytes,mimeTypes}`.
If an older deployment rejects discovery or omits the field, do not infer that
the large limit is enabled. Use deployment configuration or keep conservative
legacy limits. The gateway can be configured with a lower request limit.

### Files in a single WebSocket message

Enable native file delivery when `capabilities.get` returns
`attachmentInlineFiles.delivery: "native"`. An OpenClaw 2026.7.1, 2026.7.1-1 or
2026.7.1-2 runtime with the default file limit returns:

```json
{"attachmentInlineFiles":{"delivery":"native","supportsRelativePaths":false,"folderArchiveMimeType":"application/zip","maxFileBytes":5242880,"maxImageCount":10,"maxBase64Bytes":24117248,"maxRequestBytes":25165824,"mimeTypes":["application/pdf","text/plain","application/zip","application/octet-stream"]}}
```

Send every file in the same `runs.create.params.attachments` array. Use the
four-field native format, for example
`{"type":"file","mimeType":"text/plain","fileName":"notes.txt","content":"aGVsbG8="}`.
Use `type:"image"` and the image MIME for PNG, JPEG, WebP and GIF. Use
`type:"file"` and `application/octet-stream` for other files when a listed
file MIME does not apply. Send a folder as one ZIP containing its directory
tree. Pass an existing ZIP through unchanged and use `application/zip` for
both. `fileName` is a basename of at most 128 characters. For legacy
standalone files, Manager accepts `relativePath` equal to `fileName` and
strips it before calling OpenClaw. Nested paths must be inside the ZIP.

Read `maxFileBytes` for each file or archive and `attachments.maxImageBytes`
for each image. The default 5 MiB bound accounts for native sandbox staging.
The same limits use a lower value when `agents.defaults.mediaMaxMb` is lower.
At most `maxImageCount` images can be sent, including on text-only models.
Both capability objects omit the fixed total `maxCount`. Sum
`4 * ceil(sizeBytes / 3)` for every attachment and verify it fits
`maxBase64Bytes`. Verify the UTF-8 JSON request fits `maxRequestBytes`.
Send files with standard Base64 in one WebSocket message. Manager forwards
them in `chat.send.attachments`; OpenClaw handles inbound media for the run.

The trusted Host profile must enable `attachmentInlineFiles`. The Edge and
Host must pass the existing large WSS message budget through to Manager.
The attachment volume applies to the independent HTTPS flow below. Its limits
remain in effect when a request supplies `attachmentIds`.

### Private binary upload

On Manager 1.0.015 and later, enable the file picker path when the instance
Chat's `capabilities.get` result includes
`attachmentUploads:{"maxCount":50,"maxFileBytes":67108864,"maxTotalBytes":134217728,"supportsRelativePaths":true,"ttlSeconds":900}`.
Prepare each file immediately before sending the turn. Use a plain filename
or the browser folder selection's slash-delimited relative path.

```json
{"type":"request","requestId":"prepare-1","method":"attachments.prepare","params":{
  "runtimeId":"instance","threadId":"thread_...","relativePath":"project/docs/notes.txt","sizeBytes":12
}}
```

The normal response's `result` is `{attachmentId,uploadToken,expiresAt}`.
`expiresAt` is Unix milliseconds. Resolve the public upload URL from `wsUrl`:
convert `wss:` to `https:`, strip query and fragment, and append
`/attachments/{attachmentId}` to the WSS pathname (trim a trailing slash).
Send a `PUT` with `Authorization: Bearer <uploadToken>`,
`Content-Type: application/octet-stream` and the file as the entire request
body. Use `credentials: "omit"` and `redirect: "error"`. Success is HTTP
`204 No Content` with no redirect. Files may be empty. The Manager checks the
declared length and received length. There is no multipart, chunk, resume or
download route.

Include the returned IDs in `runs.create.params.attachmentIds`. This can coexist
with the existing `attachments` field. Each field has its own limits. Binary
files retain directory structure; ZIP contents are passed through unchanged.
Paths must have at most 16 components, each at most 255 UTF-8 bytes, and at
most 1024 UTF-8 bytes in total. Empty components, dot segments, backslashes,
colons and non-printing characters are rejected. Files and directories cannot
share the same path within a turn.

User messages from `messages.list`, `messages.get` and `message.snapshot`
exclude the native upload instructions and expose optional
`attachments: [{"relativePath":"project/docs/notes.txt"}]`. This is display
metadata only. It contains no upload IDs, tokens, native filesystem paths or
download references. Reopening the thread reads the filenames from its stored
message. If the native history RPC clipped the manifest, names may require a
full message read. A share built from these projected user messages receives
the original text and relative names.

For a lost PUT response, retry the same file and token on the same authorized
connection. After a completed PUT, the same valid token returns 204 and keeps
the original bytes. An expired, revoked or restarted upload can be prepared
again. A staged ID can be submitted on a fresh connection for the same
principal, runtime generation, Agent and thread until it expires. Manager
restarts clear pending IDs. Query `runs.lookup` to resolve an uncertain send.
An exact retry using the same `clientRequestId` and identical parameters
returns the same durable Operation. An accepted Operation can subsequently
fail with `ATTACHMENT_UNAVAILABLE` if a reference was missing, expired or out
of scope. Once failure is confirmed, prepare new IDs and submit a new
`clientRequestId`. Do not send the upload token in `runs.create` or log it.

The public route and CORS are Edge/Host responsibilities. Follow the
[Host setup contract](v1-shared-host.md#chat2-binary-upload-deployment) before
enabling the capability for an instance.

Keep `clientRequestId` stable for the same exact payload. The initial success
is an Operation acceptance, not proof that the message reached OpenClaw.
If the receipt was lost, re-sign the connection, then query
`runs.lookup {runtimeId,threadId,clientRequestId}`. Do not automatically replay
unknown outcomes. Cancel an accepted Run using its opaque `runId`, not an
attachment ID. Cancelling an unsent draft is local only.

## Recovery, history and model controls

- Sidebar/list/detail expose `runActivity:{source,activeRuns,activeRunId,lastRun}`.
  `activeRunId` is present only for exactly one Manager-observed run. If there
  are multiple, show the available opaque Run IDs and let the user pick one.
  Use `runs.get {runtimeId,runId}` to check the exact Run and
  `runs.cancel {runtimeId,runId,clientRequestId}` to stop it. The Manager checks
  the Run's thread and runtime scope. The local ownership guard also requires
  its originating Operation to belong to the requesting operator; it is not
  yet deployed. An empty list does not rule out external
  native activity; `observation:unknown` does not establish completion.
- A terminal observation may include `completedAt` and
  `resultBoundary:{segmentId,status,candidateAssistantMessageId?}`. A candidate
  is not a persisted receipt. Match an exact transcript identifier and
  segment; never deduplicate a turn by text or timestamp. Unread markers
  remain client state; the backend does not maintain unread counts.
- Use `segments.list` and `messages.list`; use that segment's older/newer
  cursor without substituting a cursor from another segment. At a boundary,
  switch segment and start a fresh page. For previews, use the sidebar title
  or a small, authorized history page. Browser navigation keeps opaque
  thread IDs; instance and thread authorization still apply on reopening.
- Read model choices and effective model using `threads.models.list`. Every engine
  returns `modelId` as `provider/model`; group by the part before the first `/` and
  send the value back unchanged. If the
  pinned model is gone, send `threads.models.update {runtimeId,threadId,modelId:null,clientRequestId}`,
  wait for the Operation and reread before sending. Do not send after
  `THREAD_BUSY` or an unknown update outcome.
- For a lost create receipt, use
  `operations.lookup {runtimeId,operationMethod:"threads.create",clientRequestId}`.
  Do not pass a thread ID before creation. After completion, use
  `items[0].result.threadId`. Rename uses the same lookup with
  `operationMethod:"threads.update"` and the known `threadId`.

## Media and generation failures

`messages.list.result.items[]` and `messages.get.result.message` always include
`statistics` on the new history adapter. A null value means this message has
no recorded statistics; an omitted key means an older deployment. The field
is independent of text/thinking projection and full-message references and
works on current and archived segments. Keep separate messages keyed by
segment and message ID.

```json
{"provider":"provider","model":"model","responseId":"resp_1","durationMs":250,"usage":{"input":10,"output":3,"cacheRead":0,"cacheWrite":0,"cost":{"total":0}}}
```

IDs, labels, duration, cost and counters are optional when not recorded.
Assistant statistics may include `billingSource: "codex"` when the original
OpenClaw assistant message records the ChatGPT/Codex Responses transport
(`openai-chatgpt-responses` or `openai-codex-responses`) with an OpenAI provider.
Keep these calls in call and token totals, but omit them from API cost estimates
and shared API costs. Missing source metadata stays unknown; neither model names
nor the current login are used to classify historical calls.
Zero is a recorded value. Input already excludes cached tokens. Tool result
statistics use `{toolCallId,mediaGeneration:{kind,outputCount,provider?,model?,durationSeconds?,taskId?}}`.
These fields do not contain tool arguments, internal paths or resource URLs.
Do not use `sessions.usage.logs` to backfill a present null. The old bounded
logs fallback can still be used on deployments where the key is absent.

`sessions.usage.logs` returns recorded transcript counters keyed by message ID.
For structured native image/video/music or TTS tool results it can also include
`toolCallId` and `mediaGeneration:{kind,outputCount,provider?,model?,durationSeconds?,taskId?}`.
An opaque `runId` is present only when an exact native ID maps to the same
thread and segment. Missing output metrics, provider cost or run
links must remain unknown. Do not infer them from task timestamps.

Read history resources through `resources.get` with the opaque `resourceId`,
`offset` and `length` up to 128 KiB. Check the same SHA-256 across chunks.
There is no public media URL or thumbnail/original relationship guaranteed by
this contract. A local thumbnail may be rendered after authorized image reads.

The pinned OpenClaw emits unstructured failure text; the browser receives
redacted `RUN_FAILED`. It is not safe to use that code to decide that Codex
needs a new login. Existing manual login and logout are unchanged.

## Verification and rollout status

- Production `twhyc628`: an intentionally malformed 400 KiB attachment request
  passed the web bridge and was rejected before dispatch. No production
  message, refresh, cancel or delete was executed.
- Native OpenClaw 2026.7.1 in the local Host image: real WebSocket send of a
  roughly 769 KiB PNG and a 1x1 PNG together reached a loopback model fixture
  as two images, generated a final response and returned the reply in native
  history. This did not exercise browser upload or history media replay.
- Production also returned the thread activity shape, segments, model restore
  capability, a successful no-thread create-operation lookup, and five
  attached Agent refresh targets on a newly issued platform ticket.
- The inline attachment limit is already deployed on Contabo and server-000.
  The new capability discovery, audio output summary and strict cancel
  ownership check are local changes only. No public endpoints or old Chat
  routes were changed.
