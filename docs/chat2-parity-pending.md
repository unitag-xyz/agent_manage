# Chat2 Parity: Remaining Integration Design

## Large attachments

The tested OpenClaw build limits a native WebSocket message to 25 MiB.
A single 20 MiB attachment needs about 26.7 MiB in base64, before the RPC
envelope. Browser-side chunking does not remove that upstream limit.
Native `chat.send` accepts inline images as Base64. Manager delivers generic
files on a private runtime volume and gives OpenClaw the native read paths.
Opt-in [single-message WSS files](chat2-host-frontend-handoff.md#files-in-a-single-websocket-message)
share the existing byte budgets of 23 MiB combined Base64 and 24 MiB per Chat2
request. Legacy flows retain their attachment count. The independent
[private HTTPS upload](chat2-host-frontend-handoff.md#private-binary-upload)
uses thread-scoped IDs and accommodates larger files. Both flows share
`clientRequestId` Operation deduplication. Resumable upload is outside the
current contract.

The OpenResponses endpoint is not an equivalent replacement: it assigns a new
response ID internally and can abort its agent command when the HTTP client
disconnects. It does not preserve the current Chat2 deduplication and reconnect
contract.

## Attached Agent management

VPSManagement includes bounded hints for installed, platform-provisioned
attached Agents on the private instance grant. Manager intersects them with
the current container's Agent IDs at sidebar read time. Unmatched or
ambiguous groups do not get a refresh target. The browser passes the returned
`platformAgentIdentify` to the existing authorized refresh operation, which
must still authorize the requester and validate the installation. This is not
a new Chat action; ordinary Chat grants cannot invoke native management.

## Usage and message completion

Use exact IDs recorded in the authorized transcript or in a trusted operation
receipt. A terminal stream event may identify a candidate message and the
expected segment but cannot establish persistence; keep the result unverified
until the matching transcript record is found. Provider-specific and media
usage must not be inferred from timestamps, provider names, or token totals.
When the transcript contains the built-in image or video generation tool's
structured result, expose its output count, provider, model, optional duration
and task ID, linked by the exact tool call. No cost is inferred from this data.
The pinned native chat error event carries unstructured `errorMessage`;
AgentManager emits generic `RUN_FAILED` without forwarding that diagnostic.
Codex-specific automatic recovery requires a typed upstream failure reason.
