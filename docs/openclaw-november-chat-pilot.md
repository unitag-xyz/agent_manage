# OpenClaw 2026.11.11 Chat pilot

The adapter covers the SQLite-era release lines in
[OpenClaw adapter compatibility](openclaw-compatibility.md). Newer stable
releases can select it as an unverified candidate until a later family is
registered. Older releases remain on the July family. Public Chat2 request,
response and event contracts do not change.

- Both tested versions negotiate wire protocol 4 with the same signed backend
  device identity and server challenge timestamp. Configuration parsing and
  native history remain version-specific.
- Read the November Agent map (`agents.entries`) as a normalized read-only
  roster. Multi-Agent configurations need explicit ownership and a system Agent
  in the native configuration. Do not write this normalized view back to disk.
- Read session rows through native RPC, not through either version's database
  files. Current-segment history covers the bounded tail and exact message
  lookup. Older pages, archives, attachments, statistics, model/effort writes,
  Codex operations and legacy local management are not enabled by this pilot.
- The SQLite-family history page budget is 384 KiB. The maximum requested
  message count is 32 before 2026.9.2 and 200 thereafter. These are page
  limits, not a promise that a full page will fit.
- `threads.list` pages the native roster internally (200 rows per request).
  An incomplete roster after 64 pages fails with `RESULT_TOO_LARGE`;
  repeated rows across pages or a non-advancing page fail explicitly.
  Native offset pagination does not provide a snapshot across concurrent edits.
- `runs.lookup` uses Manager's scoped receipts even if the native Gateway is
  offline. It reports the recorded outcome, not a fresh execution status.

## Trusted binding

For a static Host registration, the trusted provisioning side supplies
`hostBinding.configRevisionPin` alongside the normal version, generation,
endpoint and mount mapping. The pin contains `rawSha256` for the exact mounted
configuration bytes and `gatewayRevision` for the opaque `config.get.hash`
returned by the intended native Gateway. Capture both from the same
provisioned configuration; do not derive either from a browser request or
learn a new pin on reconnect. A changed configuration needs a new trusted
registration. The opaque revision is not the local file digest, and the
OpenClaw installation key must not be copied into Manager.

Production profile provisioning for the November layout is not included in this pilot.
For July containers on a shared Host see [per-container binding](v1-operations.md#shared-host-native-binding).
In particular,
do not use the local test's controlled static capture procedure as a substitute
for trusted provisioning of an already running customer instance.

## Local verification

On Linux or WSL with the server extra installed, set
`AGENT_MANAGE_TEST_OPENCLAW_BIN` to an installed July entry point (its version is
detected) and
`AGENT_MANAGE_TEST_OPENCLAW_NOVEMBER_BIN` to `2026.11.11`. Use a Node release
that satisfies both packages. To run other registered boundaries, point both
executables to those packages and set
`AGENT_MANAGE_TEST_OPENCLAW_NOVEMBER_VERSION` for the November one.
`AGENT_MANAGE_TEST_OPENCLAW_VERSION` overrides the detected July version. Run:

```sh
python -m unittest discover -s tests -p test_openclaw_november.py -v
```

The fixture uses one Manager, two real local Gateways, separate temporary
states and an HTTP model stub. It does not call a paid model, Edge or production
Host services.
